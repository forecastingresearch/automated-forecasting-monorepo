"""SQLite WAL job queue, per-model progress tracking, idempotency, and monthly spend ledger."""
from __future__ import annotations

from collections.abc import Iterable
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
import uuid

from .schema import aggregate_job_results, write_job_artifacts

_DB_CREATE_LOCK = threading.Lock()


def _ensure_private_db_file(path: Path) -> None:
    """Create a brand-new SQLite file with mode 0o600 without opening an existing DB.

    On POSIX/Linux, closing any file descriptor referencing an existing SQLite
    database inode immediately releases all fcntl advisory locks held by every
    thread in the same process (SQLite "How To Corrupt An SQLite Database File"
    §2.2.1). Only create via O_CREAT | O_EXCL when the file does not exist yet.
    """
    with _DB_CREATE_LOCK:
        if path.exists():
            return
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return
        os.close(fd)

APPROVAL_TTL_SEC = 900  # 15 minutes
DEFAULT_AUTO_APPROVE_USD = 50.0
PENDING_APPROVAL_STATUS = "pending_approval"


def compute_runtime_cost_cap(
    estimated_cost_usd: float,
    *,
    multiplier: float | None,
    auto_approve_usd: float | None = None,
) -> tuple[float | None, float]:
    """Return `(runtime_cap_usd, cap_basis_usd)` for runtime spend enforcement.

    Floors the cap basis at the caller's `auto_approve_usd` (defaulting to
    `DEFAULT_AUTO_APPROVE_USD = 50.0` when caller policy is unavailable) so
    normal sub-$50 jobs are not canceled prematurely while runaway spend above
    `max(estimated_cost_usd, auto_approve_usd) * multiplier` is still stopped.
    """
    if multiplier is None or float(multiplier) <= 0:
        return None, 0.0
    floor = DEFAULT_AUTO_APPROVE_USD if auto_approve_usd is None else max(0.0, float(auto_approve_usd))
    est = max(0.0, float(estimated_cost_usd or 0.0))
    basis = max(est, floor)
    if basis <= 0:
        return None, 0.0
    return round(basis * float(multiplier), 6), basis


def format_runtime_cost_cap_error(
    actual_usd: float,
    cap_usd: float,
    *,
    multiplier: float,
    estimated_cost_usd: float,
    cap_basis_usd: float,
) -> str:
    est = max(0.0, float(estimated_cost_usd or 0.0))
    if cap_basis_usd > est + 1e-9:
        return (
            f"Runtime cost cap exceeded (${actual_usd:.2f} > ${cap_usd:.2f} cap; "
            f"{multiplier:g}x ${cap_basis_usd:.2f} auto-approve floor, estimate ${est:.2f})"
        )
    return (
        f"Runtime cost cap exceeded (${actual_usd:.2f} > ${cap_usd:.2f} cap; "
        f"{multiplier:g}x estimate ${est:.2f})"
    )
TERMINAL_STATUSES = frozenset({"succeeded", "partial", "failed", "canceled", "expired"})
ACTIVE_STATUSES = frozenset({"queued", "running"})
ALL_JOB_STATUSES = TERMINAL_STATUSES | ACTIVE_STATUSES | frozenset({PENDING_APPROVAL_STATUS})
ALL_MODEL_STATUSES = frozenset({"pending", "running", "succeeded", "failed", "canceled"})

_JOBS_TABLE_COLUMNS_V1 = (
    "job_id, caller_id, caller_name, project, title, mode, idempotency_key, "
    "spec_json, panel_json, status, estimated_cost_usd, actual_cost_usd, "
    "created_at, month_utc, started_at, finished_at, worker_pid, job_pgid, "
    "cancel_requested, retry_count, max_retries, error, archived_uri"
)

_JOBS_TABLE_DEF_SQL = """
    job_id TEXT PRIMARY KEY,
    caller_id TEXT NOT NULL,
    caller_name TEXT NOT NULL,
    project TEXT NOT NULL,
    title TEXT NOT NULL,
    mode TEXT NOT NULL,
    idempotency_key TEXT,
    spec_json TEXT NOT NULL,
    panel_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending_approval', 'queued', 'running', 'succeeded', 'partial', 'failed', 'canceled', 'expired')),
    estimated_cost_usd REAL NOT NULL,
    actual_cost_usd REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL,
    month_utc TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    worker_pid INTEGER,
    job_pgid INTEGER,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 2,
    error TEXT,
    archived_uri TEXT,
    approval_expires_at TEXT,
    UNIQUE (caller_id, idempotency_key)
"""

_JOB_APPROVALS_TABLE_DEF_SQL = """
    job_id TEXT PRIMARY KEY REFERENCES jobs(job_id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    caller_id TEXT NOT NULL,
    approver_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    decided_at REAL,
    decision TEXT CHECK (decision IN ('approved', 'canceled', 'expired')),
    decided_by TEXT
"""

_SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS jobs (
{_JOBS_TABLE_DEF_SQL}
);

CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs (status, created_at, job_id);
CREATE INDEX IF NOT EXISTS idx_jobs_caller_created ON jobs (caller_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_caller_month ON jobs (caller_id, month_utc);

CREATE TABLE IF NOT EXISTS job_models (
    job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    model_key TEXT NOT NULL,
    epoch_name TEXT NOT NULL,
    lab TEXT NOT NULL,
    pi_model TEXT NOT NULL,
    eci REAL,
    weight REAL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'succeeded', 'failed', 'canceled')),
    attempts INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    finished_at TEXT,
    elapsed_sec REAL NOT NULL DEFAULT 0.0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    research_cost_usd REAL NOT NULL DEFAULT 0.0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    PRIMARY KEY (job_id, model_key)
);

CREATE TABLE IF NOT EXISTS usage_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at TEXT NOT NULL,
    month_utc TEXT NOT NULL,
    caller_id TEXT NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    model_key TEXT NOT NULL,
    source TEXT NOT NULL,
    cost_usd REAL NOT NULL,
    UNIQUE (job_id, model_key, source)
);

CREATE INDEX IF NOT EXISTS idx_usage_caller_month ON usage_ledger (caller_id, month_utc);

CREATE TABLE IF NOT EXISTS job_approvals (
{_JOB_APPROVALS_TABLE_DEF_SQL}
);

CREATE INDEX IF NOT EXISTS idx_job_approvals_expires ON job_approvals (expires_at);

CREATE TABLE IF NOT EXISTS approval_csrf (
    session_hash TEXT PRIMARY KEY,
    csrf_hash TEXT NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    caller_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_approval_csrf_expires ON approval_csrf (expires_at);
"""


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _resolve_owner_caller_ids(
    *,
    caller_id: str | None = None,
    caller_ids: Iterable[str] | None = None,
) -> tuple[str, ...]:
    if caller_ids is not None:
        return tuple(sorted({c for c in caller_ids if isinstance(c, str) and c}))
    if isinstance(caller_id, str) and caller_id:
        return (caller_id,)
    return ()


def _caller_ids_sql(owner_ids: tuple[str, ...]) -> tuple[str, list[str]]:
    if len(owner_ids) == 1:
        return "caller_id = ?", [owner_ids[0]]
    placeholders = ", ".join("?" for _ in owner_ids)
    return f"caller_id IN ({placeholders})", list(owner_ids)


class BudgetExceededError(Exception):
    """Raised when a job would exceed the caller's monthly USD budget."""

    def __init__(self, message: str, *, month_spend_usd: float, estimated_cost_usd: float, monthly_budget_usd: float):
        super().__init__(message)
        self.month_spend_usd = month_spend_usd
        self.estimated_cost_usd = estimated_cost_usd
        self.monthly_budget_usd = monthly_budget_usd


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_stamp(dt: datetime | None = None) -> str:
    dt = dt or utc_now()
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def utc_month(dt: datetime | None = None) -> str:
    dt = dt or utc_now()
    return dt.astimezone(timezone.utc).strftime("%Y-%m")


def new_job_id(now: datetime | None = None) -> str:
    now = now or utc_now()
    return f"job_{now.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:10]}"


def pid_is_alive(pid: int | None) -> bool:
    """Return True if a process or process group PID still exists."""
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _load_reconciled_receipt(
    models_dir: Path,
    model_key: str,
    *,
    member: dict | None,
    model_row: dict | None,
) -> dict:
    """Reconstruct a per-model receipt from an on-disk checkpoint and/or SQLite job_models row."""
    ckpt: dict | None = None
    ckpt_path = models_dir / f"{model_key}.json"
    if ckpt_path.is_file():
        try:
            loaded = json.loads(ckpt_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                ckpt = loaded
        except (OSError, ValueError):
            ckpt = None

    row_status = model_row["status"] if model_row else None
    if ckpt is not None and (row_status == "succeeded" or (row_status is None and ckpt.get("status") == "succeeded")):
        rec = dict(ckpt)
        rec.setdefault("model_key", model_key)
        rec["status"] = "succeeded"
        return rec

    cost_usd = float((model_row or {}).get("cost_usd") or (ckpt or {}).get("cost_usd") or 0.0)
    research_cost_usd = float((model_row or {}).get("research_cost_usd") or (ckpt or {}).get("research_cost_usd") or 0.0)
    in_tok = int((model_row or {}).get("input_tokens") or ((ckpt or {}).get("usage") or {}).get("input_tokens") or 0)
    out_tok = int((model_row or {}).get("output_tokens") or ((ckpt or {}).get("usage") or {}).get("output_tokens") or 0)
    return {
        "model_key": model_key,
        "label": (member or {}).get("label") or (ckpt or {}).get("label") or model_key,
        "epoch_name": (model_row or {}).get("epoch_name") or (member or {}).get("epoch_name") or (ckpt or {}).get("epoch_name"),
        "lab": (model_row or {}).get("lab") or (member or {}).get("lab") or (ckpt or {}).get("lab"),
        "pi_model": (model_row or {}).get("pi_model") or (member or {}).get("pi_model") or (ckpt or {}).get("pi_model"),
        "eci": (model_row or {}).get("eci") if model_row and model_row.get("eci") is not None else (member or {}).get("eci"),
        "weight": (model_row or {}).get("weight") if model_row and model_row.get("weight") is not None else (member or {}).get("weight"),
        "status": row_status or (ckpt or {}).get("status") or "failed",
        "elapsed_sec": float((model_row or {}).get("elapsed_sec") or (ckpt or {}).get("elapsed_sec") or 0.0),
        "cost_usd": round(cost_usd, 6),
        "research_cost_usd": round(research_cost_usd, 6),
        "usage": {
            "turns": int(((ckpt or {}).get("usage") or {}).get("turns") or 0),
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cost_usd": round(cost_usd, 6),
            "research_cost_usd": round(research_cost_usd, 6),
        },
        "cells": {},
        "answer": (ckpt or {}).get("answer") or {},
        "evidence": (ckpt or {}).get("evidence") or [],
        "trace_files": (ckpt or {}).get("trace_files") or [],
        "error": (model_row or {}).get("error") or (ckpt or {}).get("error"),
    }


def _finalize_reconciled_job_artifacts(job_dir: Path, job: dict, model_rows: list[dict]) -> None:
    """Aggregate checkpoints and write result.json + standard artifacts for a reconciled terminal job."""
    spec = job["spec"]
    panel_info = job["panel"]
    models_dir = job_dir / "models"
    by_model_key = {m["model_key"]: m for m in model_rows}
    members = panel_info.get("members") or []

    ordered_receipts: list[dict] = []
    seen_keys: set[str] = set()
    for member in members:
        mk = member["key"]
        seen_keys.add(mk)
        ordered_receipts.append(
            _load_reconciled_receipt(models_dir, mk, member=member, model_row=by_model_key.get(mk))
        )
    for mr in model_rows:
        if mr["model_key"] not in seen_keys:
            ordered_receipts.append(
                _load_reconciled_receipt(models_dir, mr["model_key"], member=None, model_row=mr)
            )

    result = aggregate_job_results(spec, panel_info, ordered_receipts)
    result["job_id"] = job["job_id"]
    result["status"] = job["status"]
    result["error"] = job.get("error")

    all_evidence = [
        {"model_key": r["model_key"], **ev}
        for r in ordered_receipts
        for ev in (r.get("evidence") or [])
    ]
    trace_files = [Path(tp) for r in ordered_receipts for tp in (r.get("trace_files") or []) if tp]
    write_job_artifacts(job_dir, result, all_evidence, trace_files)


def _unpack_job(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    d["spec"] = json.loads(d.pop("spec_json"))
    d["panel"] = json.loads(d.pop("panel_json"))
    d["cancel_requested"] = bool(d["cancel_requested"])
    return d


class JobStore:
    """SQLite WAL-backed job queue and usage ledger."""

    def __init__(self, db_path: str | Path, *, now_fn=None):
        self.path = Path(db_path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._now_fn = now_fn
        self._init_db()

    def _now_dt(self, now: datetime | None = None) -> datetime:
        if now is not None:
            return now.astimezone(timezone.utc)
        if self._now_fn is not None:
            return datetime.fromtimestamp(float(self._now_fn()), tz=timezone.utc)
        return utc_now()

    def _now_epoch(self, now: datetime | None = None) -> float:
        if now is not None:
            return now.astimezone(timezone.utc).timestamp()
        if self._now_fn is not None:
            return float(self._now_fn())
        return time.time()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @staticmethod
    def _jobs_ddl_is_current(ddl: str | None) -> bool:
        ddl = ddl or ""
        return "pending_approval" in ddl and "approval_expires_at" in ddl

    def _migrate_jobs_table_if_needed(self, conn: sqlite3.Connection) -> None:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"
        ).fetchone()
        if row is None:
            return
        if self._jobs_ddl_is_current(row["sql"]):
            return
        # Standard SQLite 12-step table rebuild to update CHECK constraint & add approval_expires_at.
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                # Re-check under the write lock: fri-forecastd, the worker and job subprocesses all
                # open JobStore at startup, so another process may have migrated since the check above.
                # Rebuilding a second time would silently drop approval_expires_at on live rows.
                locked = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"
                ).fetchone()
                if locked is None or self._jobs_ddl_is_current(locked["sql"]):
                    conn.execute("COMMIT")
                    return
                conn.execute(f"CREATE TABLE jobs_new ({_JOBS_TABLE_DEF_SQL})")
                conn.execute(
                    f"INSERT INTO jobs_new ({_JOBS_TABLE_COLUMNS_V1}, approval_expires_at) "
                    f"SELECT {_JOBS_TABLE_COLUMNS_V1}, NULL FROM jobs"
                )
                conn.execute("DROP TABLE jobs")
                conn.execute("ALTER TABLE jobs_new RENAME TO jobs")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs (status, created_at, job_id)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_caller_created ON jobs (caller_id, created_at DESC)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_caller_month ON jobs (caller_id, month_utc)")
                fk_errs = conn.execute("PRAGMA foreign_key_check").fetchall()
                if fk_errs:
                    raise RuntimeError(f"Foreign key check failed during jobs migration: {len(fk_errs)} error(s)")
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.execute("PRAGMA foreign_keys=ON")

    @staticmethod
    def _job_approvals_columns(conn: sqlite3.Connection) -> set[str] | None:
        rows = conn.execute("PRAGMA table_info(job_approvals)").fetchall()
        if not rows:
            return None
        return {str(r["name"]) for r in rows}

    @staticmethod
    def _job_approvals_is_current(cols: set[str]) -> bool:
        return "approver_id" in cols and "approval_token" not in cols

    def _migrate_job_approvals_table_if_needed(self, conn: sqlite3.Connection) -> None:
        """Defensive migration for pre-1c0c456 job_approvals tables (adds approver_id, drops plaintext approval_token)."""
        cols = self._job_approvals_columns(conn)
        if cols is None or self._job_approvals_is_current(cols):
            return
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            conn.execute("PRAGMA secure_delete=ON")
            conn.execute("BEGIN IMMEDIATE")
            try:
                locked_cols = self._job_approvals_columns(conn)
                if locked_cols is None or self._job_approvals_is_current(locked_cols):
                    conn.execute("COMMIT")
                    return
                if "approval_token" in locked_cols:
                    conn.execute("UPDATE job_approvals SET approval_token = NULL")
                approver_expr = (
                    "COALESCE(NULLIF(TRIM(approver_id), ''), caller_id)"
                    if "approver_id" in locked_cols
                    else "caller_id"
                )
                conn.execute(f"CREATE TABLE job_approvals_new ({_JOB_APPROVALS_TABLE_DEF_SQL})")
                conn.execute(
                    "INSERT INTO job_approvals_new "
                    "(job_id, token_hash, caller_id, approver_id, created_at, expires_at, decided_at, decision, decided_by) "
                    f"SELECT job_id, token_hash, caller_id, {approver_expr}, created_at, expires_at, decided_at, decision, decided_by "
                    "FROM job_approvals"
                )
                conn.execute("DROP TABLE job_approvals")
                conn.execute("ALTER TABLE job_approvals_new RENAME TO job_approvals")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_job_approvals_expires ON job_approvals (expires_at)")
                fk_errs = conn.execute("PRAGMA foreign_key_check").fetchall()
                if fk_errs:
                    raise RuntimeError(f"Foreign key check failed during job_approvals migration: {len(fk_errs)} error(s)")
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.execute("PRAGMA foreign_keys=ON")

    def _init_db(self) -> None:
        _ensure_private_db_file(self.path)
        conn = self._connect()
        try:
            self._migrate_jobs_table_if_needed(conn)
            self._migrate_job_approvals_table_if_needed(conn)
            conn.executescript(_SCHEMA_SQL)
        finally:
            conn.close()

    @contextmanager
    def _tx(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except Exception:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        finally:
            conn.close()

    @contextmanager
    def _ro(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _committed_monthly_spend_in_tx(conn: sqlite3.Connection, caller_id: str, month: str) -> float:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(
                CASE
                    WHEN status IN ('queued', 'running') THEN MAX(actual_cost_usd, estimated_cost_usd)
                    ELSE actual_cost_usd
                END
            ), 0.0) AS total
            FROM jobs
            WHERE caller_id = ? AND month_utc = ?
            """,
            (caller_id, month),
        ).fetchone()
        return round(float(row["total"] if row else 0.0), 6)

    def monthly_spend(self, caller_id: str, month: str | None = None) -> float:
        month = month or utc_month(self._now_dt())
        with self._ro() as conn:
            return self._committed_monthly_spend_in_tx(conn, caller_id, month)

    def usage_summary(self, caller_id: str, month: str | None = None) -> dict:
        """Return caller's monthly spend, active job counts, and per-project cost breakdown."""
        month = month or utc_month(self._now_dt())
        with self._ro() as conn:
            totals = conn.execute(
                """
                SELECT
                    COUNT(*) AS jobs_this_month,
                    COALESCE(SUM(actual_cost_usd), 0.0) AS actual_spend_usd,
                    COALESCE(SUM(
                        CASE
                            WHEN status IN ('queued', 'running') THEN MAX(actual_cost_usd, estimated_cost_usd)
                            ELSE actual_cost_usd
                        END
                    ), 0.0) AS committed_spend_usd
                FROM jobs
                WHERE caller_id = ? AND month_utc = ?
                """,
                (caller_id, month),
            ).fetchone()

            active_rows = conn.execute(
                """
                SELECT status, COUNT(*) AS cnt
                FROM jobs
                WHERE caller_id = ? AND status IN ('queued', 'running')
                GROUP BY status
                """,
                (caller_id,),
            ).fetchall()
            active_counts = {r["status"]: int(r["cnt"]) for r in active_rows}
            queued_jobs = active_counts.get("queued", 0)
            running_jobs = active_counts.get("running", 0)

            proj_rows = conn.execute(
                """
                SELECT
                    project,
                    COUNT(*) AS jobs,
                    SUM(CASE WHEN status IN ('queued', 'running') THEN 1 ELSE 0 END) AS active_jobs,
                    COALESCE(SUM(actual_cost_usd), 0.0) AS actual_cost_usd,
                    COALESCE(SUM(
                        CASE
                            WHEN status IN ('queued', 'running') THEN MAX(actual_cost_usd, estimated_cost_usd)
                            ELSE actual_cost_usd
                        END
                    ), 0.0) AS committed_cost_usd
                FROM jobs
                WHERE caller_id = ? AND month_utc = ?
                GROUP BY project
                ORDER BY committed_cost_usd DESC, project ASC
                """,
                (caller_id, month),
            ).fetchall()

        actual = round(float(totals["actual_spend_usd"] if totals else 0.0), 6)
        committed = round(float(totals["committed_spend_usd"] if totals else 0.0), 6)
        reserved = round(max(0.0, committed - actual), 6)
        return {
            "month": month,
            "committed_spend_usd": committed,
            "actual_spend_usd": actual,
            "in_flight_reserved_usd": reserved,
            "active_jobs": queued_jobs + running_jobs,
            "queued_jobs": queued_jobs,
            "running_jobs": running_jobs,
            "jobs_this_month": int(totals["jobs_this_month"] if totals else 0),
            "by_project": [
                {
                    "project": r["project"],
                    "jobs": int(r["jobs"]),
                    "active_jobs": int(r["active_jobs"] or 0),
                    "actual_cost_usd": round(float(r["actual_cost_usd"]), 6),
                    "committed_cost_usd": round(float(r["committed_cost_usd"]), 6),
                }
                for r in proj_rows
            ],
        }

    def _expire_pending_approvals_in_tx(self, conn: sqlite3.Connection, now_dt: datetime) -> list[str]:
        now_epoch = now_dt.timestamp()
        at = utc_stamp(now_dt)
        rows = conn.execute(
            """
            SELECT a.job_id
            FROM job_approvals a
            JOIN jobs j ON j.job_id = a.job_id
            WHERE j.status = 'pending_approval' AND a.expires_at <= ?
            """,
            (now_epoch,),
        ).fetchall()
        expired_ids = [r["job_id"] for r in rows]
        for jid in expired_ids:
            conn.execute(
                """
                UPDATE jobs
                SET status = 'expired', finished_at = ?, error = 'Spend approval expired after 15 minutes'
                WHERE job_id = ? AND status = 'pending_approval'
                """,
                (at, jid),
            )
            conn.execute(
                """
                UPDATE job_models
                SET status = 'canceled', finished_at = ?
                WHERE job_id = ? AND status = 'pending'
                """,
                (at, jid),
            )
            conn.execute(
                """
                UPDATE job_approvals
                SET decision = 'expired', decided_at = ?
                WHERE job_id = ? AND decision IS NULL
                """,
                (now_epoch, jid),
            )
            conn.execute("DELETE FROM approval_csrf WHERE job_id = ?", (jid,))
        conn.execute("DELETE FROM approval_csrf WHERE expires_at <= ?", (now_epoch,))
        return expired_ids

    def expire_pending_approvals(self, *, now: datetime | None = None) -> list[str]:
        """Expire any unapproved pending_approval jobs past their 15-minute deadline."""
        now_dt = self._now_dt(now)
        with self._tx() as conn:
            return self._expire_pending_approvals_in_tx(conn, now_dt)

    def _maybe_expire_pending_approvals(self, now: datetime | None = None) -> None:
        now_dt = self._now_dt(now)
        now_epoch = now_dt.timestamp()
        with self._ro() as conn:
            overdue = conn.execute(
                """
                SELECT 1
                FROM job_approvals a
                JOIN jobs j ON j.job_id = a.job_id
                WHERE j.status = 'pending_approval' AND a.expires_at <= ?
                LIMIT 1
                """,
                (now_epoch,),
            ).fetchone()
        if overdue is not None:
            self.expire_pending_approvals(now=now_dt)

    def create_job(
        self,
        *,
        caller_id: str,
        caller_name: str,
        spec: dict,
        panel_info: dict,
        estimated_cost_usd: float,
        monthly_budget_usd: float | None,
        initial_status: str = "queued",
        approval_ttl_sec: int = APPROVAL_TTL_SEC,
        approver_id: str | None = None,
        now: datetime | None = None,
    ) -> tuple[dict, bool]:
        """Atomically insert a queued or pending_approval job (deduplicating idempotency_key and enforcing monthly budget).

        Returns (job_dict, deduplicated_bool). For newly created `pending_approval` jobs,
        the plaintext `approval_token` is returned once in-memory and never stored at rest
        (only its SHA-256 `token_hash` is persisted).
        """
        if initial_status not in ("queued", PENDING_APPROVAL_STATUS):
            raise ValueError(f"invalid initial_status {initial_status!r}")
        now_dt = self._now_dt(now)
        now_epoch = now_dt.timestamp()
        created = utc_stamp(now_dt)
        month = utc_month(now_dt)
        idem = spec.get("idempotency_key")

        with self._tx() as conn:
            self._expire_pending_approvals_in_tx(conn, now_dt)
            if idem is not None:
                existing = conn.execute(
                    "SELECT * FROM jobs WHERE caller_id = ? AND idempotency_key = ?",
                    (caller_id, idem),
                ).fetchone()
                if existing is not None:
                    job = _unpack_job(existing)
                    job["models"] = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM job_models WHERE job_id = ? ORDER BY weight DESC, model_key",
                            (job["job_id"],),
                        ).fetchall()
                    ]
                    return job, True

            if monthly_budget_usd is not None:
                current_spend = self._committed_monthly_spend_in_tx(conn, caller_id, month)
                if current_spend + float(estimated_cost_usd) > float(monthly_budget_usd) + 1e-9:
                    raise BudgetExceededError(
                        f"Monthly budget exceeded ({current_spend:.2f} + {estimated_cost_usd:.2f} > {monthly_budget_usd:.2f} USD)",
                        month_spend_usd=current_spend,
                        estimated_cost_usd=float(estimated_cost_usd),
                        monthly_budget_usd=float(monthly_budget_usd),
                    )

            job_id = new_job_id(now_dt)
            max_retries = int(spec["execution"].get("max_retries", 2))
            approval_token: str | None = None
            approval_expires_iso: str | None = None
            approval_expires_epoch: float | None = None
            effective_approver = (approver_id or caller_id).strip()
            if initial_status == PENDING_APPROVAL_STATUS:
                ttl = max(60, int(approval_ttl_sec))
                approval_token = secrets.token_urlsafe(32)
                approval_expires_epoch = now_epoch + ttl
                approval_expires_iso = utc_stamp(datetime.fromtimestamp(approval_expires_epoch, tz=timezone.utc))

            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, caller_id, caller_name, project, title, mode, idempotency_key,
                    spec_json, panel_json, status, estimated_cost_usd, actual_cost_usd,
                    created_at, month_utc, max_retries, approval_expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    caller_id,
                    caller_name,
                    spec["project"],
                    spec["title"],
                    spec["mode"],
                    idem,
                    json.dumps(spec),
                    json.dumps(panel_info),
                    initial_status,
                    float(estimated_cost_usd),
                    created,
                    month,
                    max_retries,
                    approval_expires_iso,
                ),
            )
            if approval_token is not None and approval_expires_epoch is not None:
                conn.execute(
                    """
                    INSERT INTO job_approvals (
                        job_id, token_hash, caller_id, approver_id, created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        _sha256_hex(approval_token),
                        caller_id,
                        effective_approver,
                        now_epoch,
                        approval_expires_epoch,
                    ),
                )
            for m in panel_info.get("members") or []:
                conn.execute(
                    """
                    INSERT INTO job_models (
                        job_id, model_key, epoch_name, lab, pi_model, eci, weight, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
                    """,
                    (
                        job_id,
                        m["key"],
                        m["epoch_name"],
                        m.get("lab") or "",
                        m["pi_model"],
                        m.get("eci"),
                        m.get("weight"),
                    ),
                )
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            job = _unpack_job(row)
            job["models"] = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM job_models WHERE job_id = ? ORDER BY weight DESC, model_key",
                    (job_id,),
                ).fetchall()
            ]
            if approval_token is not None:
                job["approval_token"] = approval_token
                job["approval_expires_epoch"] = approval_expires_epoch
            return job, False

    def get_approval_by_token(self, token: str, *, now: datetime | None = None) -> tuple[dict | None, dict | None]:
        """Look up (approval_row, job_dict) by raw approval token after expiring overdue approvals."""
        if not token or not isinstance(token, str):
            return None, None
        self._maybe_expire_pending_approvals(now=now)
        tok_hash = _sha256_hex(token)
        with self._ro() as conn:
            arow = conn.execute(
                "SELECT * FROM job_approvals WHERE token_hash = ?",
                (tok_hash,),
            ).fetchone()
            if arow is None:
                return None, None
            approval = dict(arow)
            jrow = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (approval["job_id"],)).fetchone()
            if jrow is None:
                return approval, None
            job = _unpack_job(jrow)
            job["models"] = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM job_models WHERE job_id = ? ORDER BY weight DESC, model_key",
                    (job["job_id"],),
                ).fetchall()
            ]
            return approval, job

    def create_approval_csrf(
        self,
        *,
        job_id: str,
        caller_id: str,
        expires_at: float,
        now: datetime | None = None,
    ) -> tuple[str, str]:
        """Mint a server-stored (cookie_session_token, form_csrf_token) bound to job_id + caller_id."""
        now_dt = self._now_dt(now)
        now_epoch = now_dt.timestamp()
        session_token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(32)
        csrf_exp = min(float(expires_at), now_epoch + APPROVAL_TTL_SEC)
        with self._tx() as conn:
            conn.execute("DELETE FROM approval_csrf WHERE expires_at <= ?", (now_epoch,))
            conn.execute(
                """
                INSERT INTO approval_csrf (session_hash, csrf_hash, job_id, caller_id, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    _sha256_hex(session_token),
                    _sha256_hex(csrf_token),
                    job_id,
                    caller_id,
                    now_epoch,
                    csrf_exp,
                ),
            )
        return session_token, csrf_token

    def consume_approval_csrf(
        self,
        *,
        session_token: str | None,
        csrf_token: str | None,
        job_id: str,
        caller_id: str,
        now: datetime | None = None,
    ) -> bool:
        """Atomically consume and validate a single-use CSRF pair bound to job_id + caller_id."""
        if not session_token or not csrf_token:
            return False
        now_epoch = self._now_epoch(now)
        sess_hash = _sha256_hex(session_token)
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM approval_csrf WHERE session_hash = ?",
                (sess_hash,),
            ).fetchone()
            if row is not None:
                conn.execute("DELETE FROM approval_csrf WHERE session_hash = ?", (sess_hash,))
            conn.execute("DELETE FROM approval_csrf WHERE expires_at <= ?", (now_epoch,))
        if row is None:
            return False
        if float(row["expires_at"]) <= now_epoch:
            return False
        if row["job_id"] != job_id:
            return False
        if not hmac.compare_digest(str(row["caller_id"]), caller_id):
            return False
        return hmac.compare_digest(str(row["csrf_hash"]), _sha256_hex(csrf_token))

    def decide_approval(
        self,
        *,
        token: str,
        caller_id: str,
        decision: str,
        monthly_budget_usd: float | None,
        now: datetime | None = None,
    ) -> tuple[str, dict | None, dict | None]:
        """Atomically approve or cancel a pending_approval job for its authenticated submitter.

        Returns (outcome, approval_dict, job_dict) where outcome is one of:
          - 'approved': transitioned pending_approval -> queued
          - 'canceled': transitioned pending_approval -> canceled
          - 'not_found': token unknown
          - 'forbidden': authenticated caller_id does not match submitter
          - 'expired': approval TTL elapsed
          - 'already_decided': job is no longer pending_approval
        Raises BudgetExceededError if approving would exceed monthly_budget_usd.
        """
        if decision not in ("approve", "cancel"):
            raise ValueError(f"invalid approval decision {decision!r}")
        now_dt = self._now_dt(now)
        now_epoch = now_dt.timestamp()
        at = utc_stamp(now_dt)
        tok_hash = _sha256_hex(token)

        with self._tx() as conn:
            self._expire_pending_approvals_in_tx(conn, now_dt)
            arow = conn.execute(
                "SELECT * FROM job_approvals WHERE token_hash = ?",
                (tok_hash,),
            ).fetchone()
            if arow is None:
                return "not_found", None, None
            if not hmac.compare_digest(str(arow["approver_id"]), caller_id):
                return "forbidden", dict(arow), None

            job_id = arow["job_id"]
            jrow = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if jrow is None:
                return "not_found", dict(arow), None
            job = _unpack_job(jrow)

            if job["status"] == "expired" or arow["decision"] == "expired" or float(arow["expires_at"]) <= now_epoch:
                return "expired", dict(arow), job
            if job["status"] != PENDING_APPROVAL_STATUS or arow["decision"] is not None:
                return "already_decided", dict(arow), job

            if decision == "cancel":
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'canceled', cancel_requested = 1, finished_at = ?, error = 'Canceled during spend approval'
                    WHERE job_id = ? AND status = 'pending_approval'
                    """,
                    (at, job_id),
                )
                conn.execute(
                    "UPDATE job_models SET status = 'canceled', finished_at = ? WHERE job_id = ? AND status = 'pending'",
                    (at, job_id),
                )
                conn.execute(
                    """
                    UPDATE job_approvals
                    SET decision = 'canceled', decided_at = ?, decided_by = ?
                    WHERE job_id = ?
                    """,
                    (now_epoch, caller_id, job_id),
                )
                conn.execute("DELETE FROM approval_csrf WHERE job_id = ?", (job_id,))
                upd_a = dict(conn.execute("SELECT * FROM job_approvals WHERE job_id = ?", (job_id,)).fetchone())
                upd_j = _unpack_job(conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone())
                return "canceled", upd_a, upd_j

            # decision == "approve": atomically re-check monthly budget before queueing.
            # Charge the job to the submitting owner's monthly budget in the approval month
            # (spend happens now), not the submit month, so cross-month approvals cannot bypass
            # the new month's cap and service-token jobs charge the service token's budget.
            approve_month = utc_month(now_dt)
            if monthly_budget_usd is not None:
                owner_id = str(job["caller_id"])
                current_spend = self._committed_monthly_spend_in_tx(conn, owner_id, approve_month)
                est_usd = float(job["estimated_cost_usd"])
                if current_spend + est_usd > float(monthly_budget_usd) + 1e-9:
                    raise BudgetExceededError(
                        f"Monthly budget exceeded ({current_spend:.2f} + {est_usd:.2f} > {monthly_budget_usd:.2f} USD)",
                        month_spend_usd=current_spend,
                        estimated_cost_usd=est_usd,
                        monthly_budget_usd=float(monthly_budget_usd),
                    )
            conn.execute(
                "UPDATE jobs SET status = 'queued', month_utc = ? WHERE job_id = ? AND status = 'pending_approval'",
                (approve_month, job_id),
            )
            conn.execute(
                """
                UPDATE job_approvals
                SET decision = 'approved', decided_at = ?, decided_by = ?
                WHERE job_id = ?
                """,
                (now_epoch, caller_id, job_id),
            )
            conn.execute("DELETE FROM approval_csrf WHERE job_id = ?", (job_id,))
            upd_a = dict(conn.execute("SELECT * FROM job_approvals WHERE job_id = ?", (job_id,)).fetchone())
            upd_j = _unpack_job(conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone())
            return "approved", upd_a, upd_j

    def owned_job_status(
        self,
        job_id: str,
        *,
        caller_id: str | None = None,
        caller_ids: Iterable[str] | None = None,
    ) -> str | None:
        """Authorize downloads independently of model receipts."""
        owner_ids = _resolve_owner_caller_ids(caller_id=caller_id, caller_ids=caller_ids)
        if not owner_ids:
            return None
        clause, params = _caller_ids_sql(owner_ids)
        self._maybe_expire_pending_approvals()
        with self._ro() as conn:
            row = conn.execute(
                f"SELECT status FROM jobs WHERE job_id = ? AND {clause}",
                [job_id, *params],
            ).fetchone()
            return row["status"] if row else None

    def get_owned_job_detail(
        self,
        job_id: str,
        *,
        caller_id: str | None = None,
        caller_ids: Iterable[str] | None = None,
    ) -> dict | None:
        """Keep a bad model receipt from hiding the owner's job status."""
        return self._read_job(job_id, caller_id=caller_id, caller_ids=caller_ids, for_display=True)

    def get_job(
        self,
        job_id: str,
        *,
        caller_id: str | None = None,
        caller_ids: Iterable[str] | None = None,
    ) -> dict | None:
        return self._read_job(job_id, caller_id=caller_id, caller_ids=caller_ids, for_display=False)

    def _read_job(
        self,
        job_id: str,
        *,
        caller_id: str | None,
        caller_ids: Iterable[str] | None = None,
        for_display: bool,
    ) -> dict | None:
        self._maybe_expire_pending_approvals()
        with self._ro() as conn:
            if for_display or caller_id is not None or caller_ids is not None:
                owner_ids = _resolve_owner_caller_ids(caller_id=caller_id, caller_ids=caller_ids)
                if not owner_ids:
                    return None
                clause, params = _caller_ids_sql(owner_ids)
                row = conn.execute(
                    f"SELECT * FROM jobs WHERE job_id = ? AND {clause}",
                    [job_id, *params],
                ).fetchone()
            else:
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            job = _unpack_job(row)

            def display_text(raw: bytes) -> str | None:
                try:
                    return raw.decode("utf-8")
                except UnicodeDecodeError:
                    job["model_read_error"] = "invalid_text"
                    return None

            if for_display:
                conn.text_factory = display_text
            try:
                rows = conn.execute(
                    "SELECT * FROM job_models WHERE job_id = ? ORDER BY weight DESC, model_key",
                    (job_id,),
                ).fetchall()
            except sqlite3.DatabaseError:
                if not for_display:
                    raise
                job["models"] = []
                job["model_read_error"] = "database"
                return job
            job["models"] = [dict(row) for row in rows]
            if for_display:
                for model in job["models"]:
                    for field, value in model.items():
                        if isinstance(value, bytes):
                            model[field] = None
                            job["model_read_error"] = "invalid_text"
                members = (job.get("panel") or {}).get("members") or []
                if len(job["models"]) != len(members):
                    job.setdefault("model_read_error", "count_mismatch")
            return job

    def get_job_by_idempotency_key(self, caller_id: str, idempotency_key: str) -> dict | None:
        self._maybe_expire_pending_approvals()
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE caller_id = ? AND idempotency_key = ?",
                (caller_id, idempotency_key),
            ).fetchone()
            if row is None:
                return None
            job = _unpack_job(row)
            job["models"] = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM job_models WHERE job_id = ? ORDER BY weight DESC, model_key",
                    (job["job_id"],),
                ).fetchall()
            ]
            return job

    def list_jobs(
        self,
        *,
        caller_id: str | None = None,
        caller_ids: Iterable[str] | None = None,
        project: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        owner_ids = _resolve_owner_caller_ids(caller_id=caller_id, caller_ids=caller_ids)
        if not owner_ids:
            return []
        clause, params = _caller_ids_sql(owner_ids)
        self._maybe_expire_pending_approvals()
        query = f"SELECT * FROM jobs WHERE {clause}"
        if project:
            query += " AND project = ?"
            params.append(project)
        if status:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY created_at DESC, job_id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 200)))
        with self._ro() as conn:
            rows = conn.execute(query, params).fetchall()
            return [_unpack_job(r) for r in rows]

    def queue_position(self, job_id: str) -> int | None:
        with self._ro() as conn:
            target = conn.execute(
                "SELECT status, created_at FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if target is None or target["status"] != "queued":
                return None
            row = conn.execute(
                """
                SELECT COUNT(*) AS pos
                FROM jobs
                WHERE status = 'queued'
                  AND (created_at < ? OR (created_at = ? AND job_id <= ?))
                """,
                (target["created_at"], target["created_at"], job_id),
            ).fetchone()
            return int(row["pos"]) if row else None

    def queue_counts(self) -> dict:
        self._maybe_expire_pending_approvals()
        with self._ro() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status").fetchall()
            counts = {r["status"]: int(r["cnt"]) for r in rows}
            return {
                "pending_approval": counts.get(PENDING_APPROVAL_STATUS, 0),
                "queued": counts.get("queued", 0),
                "running": counts.get("running", 0),
                "total": sum(counts.values()),
            }

    def claim_next_job(
        self,
        *,
        global_max_concurrent: int,
        caller_max_concurrent_fn,
        worker_pid: int,
        now: datetime | None = None,
    ) -> dict | None:
        """Atomically claim the earliest eligible queued job respecting global and per-caller concurrency."""
        now_dt = self._now_dt(now)
        at = utc_stamp(now_dt)
        with self._tx() as conn:
            self._expire_pending_approvals_in_tx(conn, now_dt)
            running_rows = conn.execute("SELECT caller_id FROM jobs WHERE status = 'running'").fetchall()
            if len(running_rows) >= global_max_concurrent:
                return None
            running_by_caller: dict[str, int] = {}
            for r in running_rows:
                cid = r["caller_id"]
                running_by_caller[cid] = running_by_caller.get(cid, 0) + 1

            candidates = conn.execute(
                "SELECT job_id, caller_id FROM jobs WHERE status = 'queued' ORDER BY created_at ASC, job_id ASC"
            ).fetchall()
            chosen_id = None
            for cand in candidates:
                cid = cand["caller_id"]
                limit = max(1, int(caller_max_concurrent_fn(cid)))
                if running_by_caller.get(cid, 0) < limit:
                    chosen_id = cand["job_id"]
                    break
            if chosen_id is None:
                return None

            conn.execute(
                """
                UPDATE jobs
                SET status = 'running',
                    started_at = COALESCE(started_at, ?),
                    worker_pid = ?,
                    job_pgid = NULL
                WHERE job_id = ? AND status = 'queued'
                """,
                (at, int(worker_pid), chosen_id),
            )
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (chosen_id,)).fetchone()
            job = _unpack_job(row)
            job["models"] = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM job_models WHERE job_id = ? ORDER BY weight DESC, model_key",
                    (chosen_id,),
                ).fetchall()
            ]
            return job

    def set_job_pgid(self, job_id: str, job_pgid: int) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE jobs SET job_pgid = ? WHERE job_id = ? AND status = 'running'",
                (int(job_pgid), job_id),
            )

    def mark_model_running(self, job_id: str, model_key: str, now: datetime | None = None) -> None:
        at = utc_stamp(now)
        with self._tx() as conn:
            conn.execute(
                """
                UPDATE job_models
                SET status = 'running', attempts = attempts + 1, started_at = ?, finished_at = NULL, error = NULL
                WHERE job_id = ? AND model_key = ?
                """,
                (at, job_id, model_key),
            )

    @staticmethod
    def _upsert_usage_ledger_in_tx(
        conn: sqlite3.Connection,
        *,
        job_id: str,
        caller_id: str,
        month_utc: str,
        model_key: str,
        cost_usd: float,
        research_cost_usd: float,
        at: str,
    ) -> None:
        for source, amount in (("model", float(cost_usd)), ("research", float(research_cost_usd))):
            if amount > 0:
                conn.execute(
                    """
                    INSERT INTO usage_ledger (recorded_at, month_utc, caller_id, job_id, model_key, source, cost_usd)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(job_id, model_key, source) DO UPDATE SET
                        recorded_at = excluded.recorded_at,
                        cost_usd = excluded.cost_usd
                    """,
                    (at, month_utc, caller_id, job_id, model_key, source, round(amount, 6)),
                )

    @staticmethod
    def _refresh_job_actual_cost_in_tx(conn: sqlite3.Connection, job_id: str) -> float:
        total_row = conn.execute(
            "SELECT COALESCE(SUM(cost_usd + research_cost_usd), 0.0) AS tot FROM job_models WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        total = round(float(total_row["tot"]), 6)
        conn.execute("UPDATE jobs SET actual_cost_usd = ? WHERE job_id = ?", (total, job_id))
        return total

    def add_model_spend(
        self,
        job_id: str,
        model_key: str,
        *,
        cost_usd: float = 0.0,
        research_cost_usd: float = 0.0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        now: datetime | None = None,
    ) -> float:
        """Durably increment per-model spend and usage ledger immediately after a harness call returns."""
        c_delta = max(0.0, float(cost_usd))
        r_delta = max(0.0, float(research_cost_usd))
        in_delta = max(0, int(input_tokens))
        out_delta = max(0, int(output_tokens))
        now = now or utc_now()
        at = utc_stamp(now)
        with self._tx() as conn:
            job_row = conn.execute("SELECT caller_id, month_utc FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if job_row is None:
                return 0.0
            conn.execute(
                """
                UPDATE job_models
                SET cost_usd = ROUND(cost_usd + ?, 6),
                    research_cost_usd = ROUND(research_cost_usd + ?, 6),
                    input_tokens = input_tokens + ?,
                    output_tokens = output_tokens + ?
                WHERE job_id = ? AND model_key = ?
                """,
                (round(c_delta, 6), round(r_delta, 6), in_delta, out_delta, job_id, model_key),
            )
            mrow = conn.execute(
                "SELECT cost_usd, research_cost_usd FROM job_models WHERE job_id = ? AND model_key = ?",
                (job_id, model_key),
            ).fetchone()
            if mrow is not None:
                self._upsert_usage_ledger_in_tx(
                    conn,
                    job_id=job_id,
                    caller_id=job_row["caller_id"],
                    month_utc=job_row["month_utc"],
                    model_key=model_key,
                    cost_usd=float(mrow["cost_usd"] or 0.0),
                    research_cost_usd=float(mrow["research_cost_usd"] or 0.0),
                    at=at,
                )
            return self._refresh_job_actual_cost_in_tx(conn, job_id)

    def record_model_result(
        self,
        job_id: str,
        model_key: str,
        *,
        status: str,
        elapsed_sec: float = 0.0,
        cost_usd: float = 0.0,
        research_cost_usd: float = 0.0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        error: str | None = None,
        now: datetime | None = None,
    ) -> None:
        if status not in ALL_MODEL_STATUSES:
            raise ValueError(f"invalid model status {status!r}")
        now = now or utc_now()
        at = utc_stamp(now)
        with self._tx() as conn:
            job_row = conn.execute("SELECT caller_id, month_utc FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if job_row is None:
                return
            conn.execute(
                """
                UPDATE job_models
                SET status = ?, finished_at = ?, elapsed_sec = ?,
                    cost_usd = MAX(cost_usd, ?),
                    research_cost_usd = MAX(research_cost_usd, ?),
                    input_tokens = MAX(input_tokens, ?),
                    output_tokens = MAX(output_tokens, ?),
                    error = ?
                WHERE job_id = ? AND model_key = ?
                """,
                (
                    status,
                    at,
                    round(float(elapsed_sec), 3),
                    round(float(cost_usd), 6),
                    round(float(research_cost_usd), 6),
                    int(input_tokens),
                    int(output_tokens),
                    error,
                    job_id,
                    model_key,
                ),
            )
            mrow = conn.execute(
                "SELECT cost_usd, research_cost_usd FROM job_models WHERE job_id = ? AND model_key = ?",
                (job_id, model_key),
            ).fetchone()
            eff_cost = float(mrow["cost_usd"] or 0.0) if mrow is not None else float(cost_usd)
            eff_research = float(mrow["research_cost_usd"] or 0.0) if mrow is not None else float(research_cost_usd)
            self._upsert_usage_ledger_in_tx(
                conn,
                job_id=job_id,
                caller_id=job_row["caller_id"],
                month_utc=job_row["month_utc"],
                model_key=model_key,
                cost_usd=eff_cost,
                research_cost_usd=eff_research,
                at=at,
            )
            self._refresh_job_actual_cost_in_tx(conn, job_id)

    def finish_job(
        self,
        job_id: str,
        status: str,
        *,
        error: str | None = None,
        archived_uri: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"invalid terminal status {status!r}")
        at = utc_stamp(now)
        with self._tx() as conn:
            cancel_clause = ", cancel_requested = 0" if status == "succeeded" else ""
            res = conn.execute(
                f"""
                UPDATE jobs
                SET status = ?, finished_at = ?, error = ?,
                    archived_uri = COALESCE(?, archived_uri),
                    worker_pid = NULL, job_pgid = NULL{cancel_clause}
                WHERE job_id = ? AND status IN ('queued', 'running')
                """,
                (status, at, error, archived_uri, job_id),
            )
            return bool(res.rowcount)

    def set_archived_uri(self, job_id: str, uri: str) -> None:
        with self._tx() as conn:
            conn.execute("UPDATE jobs SET archived_uri = ? WHERE job_id = ?", (uri, job_id))

    def request_cancel(
        self,
        job_id: str,
        *,
        caller_id: str,
        owner_caller_ids: Iterable[str] | None = None,
        now: datetime | None = None,
    ) -> tuple[dict | None, str]:
        """Owner-scoped cancel request.

        Returns (job_dict_or_None, action):
          - (None, 'not_found') if missing or owned by another caller
          - (job, 'canceled') if pending_approval or queued job was canceled immediately
          - (job, 'canceling') if running job was marked cancel_requested
          - (job, 'already_terminal') if already in a terminal state
        """
        owner_ids = _resolve_owner_caller_ids(caller_id=caller_id, caller_ids=owner_caller_ids)
        if not owner_ids:
            return None, "not_found"
        clause, params = _caller_ids_sql(owner_ids)
        now_dt = self._now_dt(now)
        now_epoch = now_dt.timestamp()
        at = utc_stamp(now_dt)
        with self._tx() as conn:
            self._expire_pending_approvals_in_tx(conn, now_dt)
            row = conn.execute(
                f"SELECT * FROM jobs WHERE job_id = ? AND {clause}",
                [job_id, *params],
            ).fetchone()
            if row is None:
                return None, "not_found"
            status = row["status"]
            if status in TERMINAL_STATUSES:
                return _unpack_job(row), "already_terminal"
            if status in (PENDING_APPROVAL_STATUS, "queued"):
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'canceled', cancel_requested = 1, finished_at = ?, error = 'Canceled by caller'
                    WHERE job_id = ?
                    """,
                    (at, job_id),
                )
                conn.execute(
                    "UPDATE job_models SET status = 'canceled', finished_at = ? WHERE job_id = ? AND status = 'pending'",
                    (at, job_id),
                )
                if status == PENDING_APPROVAL_STATUS:
                    conn.execute(
                        """
                        UPDATE job_approvals
                        SET decision = 'canceled', decided_at = ?, decided_by = ?
                        WHERE job_id = ? AND decision IS NULL
                        """,
                        (now_epoch, caller_id, job_id),
                    )
                    conn.execute("DELETE FROM approval_csrf WHERE job_id = ?", (job_id,))
                updated = _unpack_job(conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone())
                return updated, "canceled"
            # status == 'running'
            conn.execute("UPDATE jobs SET cancel_requested = 1 WHERE job_id = ?", (job_id,))
            updated = _unpack_job(conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone())
            return updated, "canceling"

    def mark_cancel_requested(self, job_id: str, *, reason: str | None = None) -> None:
        """Internal worker hook to cancel an in-flight job (e.g. runtime cost cap exceeded)."""
        with self._tx() as conn:
            if reason:
                conn.execute(
                    "UPDATE jobs SET cancel_requested = 1, error = COALESCE(error, ?) WHERE job_id = ? AND status = 'running'",
                    (reason, job_id),
                )
            else:
                conn.execute(
                    "UPDATE jobs SET cancel_requested = 1 WHERE job_id = ? AND status = 'running'",
                    (job_id,),
                )

    def is_cancel_requested(self, job_id: str) -> bool:
        with self._ro() as conn:
            row = conn.execute("SELECT cancel_requested, status FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return bool(row and (row["cancel_requested"] or row["status"] == "canceled"))

    def reconcile_dead_running_jobs(
        self,
        *,
        jobs_dir: str | Path,
        pid_alive_fn=pid_is_alive,
        active_job_ids: set[str] | None = None,
        current_worker_pid: int | None = None,
        runtime_cost_cap_multiplier: float | None = None,
        caller_auto_approve_fn=None,
        now: datetime | None = None,
    ) -> list[dict]:
        """Crash recovery: reconcile running jobs whose process is dead.

        - Preserves completed `<jobs_dir>/<job_id>/models/<model_key>.json` checkpoints,
          syncing `job_models`, `usage_ledger`, and `jobs.actual_cost_usd`.
        - Re-queues jobs with retry_count < max_retries so ONLY unfinished models resume.
        - Marks jobs that exceeded max_retries (or were canceled while running) as
          `partial` / `failed` / `canceled` and writes canonical `result.json` + artifacts.
        - Detects jobs with `job_pgid IS NULL` whose spawn failed on the current supervisor
          (when `active_job_ids` and `current_worker_pid` are supplied).
        """
        at = utc_stamp(now)
        jobs_root = Path(jobs_dir)
        actions: list[dict] = []
        terminal_to_finalize: list[tuple[dict, list[dict]]] = []
        with self._tx() as conn:
            running = conn.execute("SELECT * FROM jobs WHERE status = 'running'").fetchall()
            for row in running:
                job_id = row["job_id"]
                job_pgid = row["job_pgid"]
                worker_pid = row["worker_pid"]
                if job_pgid:
                    if pid_alive_fn(job_pgid):
                        continue
                else:
                    if (
                        current_worker_pid is not None
                        and worker_pid == current_worker_pid
                        and active_job_ids is not None
                    ):
                        if job_id in active_job_ids:
                            continue
                    elif pid_alive_fn(worker_pid):
                        continue

                # Sync any on-disk succeeded model checkpoints into SQLite + usage_ledger first.
                models_dir = jobs_root / job_id / "models"
                model_rows = conn.execute(
                    "SELECT * FROM job_models WHERE job_id = ? ORDER BY weight DESC, model_key", (job_id,)
                ).fetchall()
                succeeded_count = 0
                for mr in model_rows:
                    mk = mr["model_key"]
                    mstatus = mr["status"]
                    ckpt_path = models_dir / f"{mk}.json"
                    if mstatus != "succeeded" and ckpt_path.is_file():
                        try:
                            ckpt = json.loads(ckpt_path.read_text(encoding="utf-8"))
                            existing_c = float(mr["cost_usd"] or 0.0)
                            existing_r = float(mr["research_cost_usd"] or 0.0)
                            c_usd = round(max(existing_c, float(ckpt.get("cost_usd") or 0.0)), 6)
                            r_usd = round(max(existing_r, float(ckpt.get("research_cost_usd") or 0.0)), 6)
                            in_tok = max(int(mr["input_tokens"] or 0), int((ckpt.get("usage") or {}).get("input_tokens") or 0))
                            out_tok = max(int(mr["output_tokens"] or 0), int((ckpt.get("usage") or {}).get("output_tokens") or 0))
                            if ckpt.get("status") == "succeeded":
                                mstatus = "succeeded"
                                conn.execute(
                                    """
                                    UPDATE job_models
                                    SET status = 'succeeded',
                                        finished_at = COALESCE(finished_at, ?),
                                        elapsed_sec = ?,
                                        cost_usd = ?,
                                        research_cost_usd = ?,
                                        input_tokens = ?,
                                        output_tokens = ?,
                                        error = NULL
                                    WHERE job_id = ? AND model_key = ?
                                    """,
                                    (
                                        at,
                                        round(float(ckpt.get("elapsed_sec") or 0.0), 3),
                                        c_usd,
                                        r_usd,
                                        in_tok,
                                        out_tok,
                                        job_id,
                                        mk,
                                    ),
                                )
                                self._upsert_usage_ledger_in_tx(
                                    conn,
                                    job_id=job_id,
                                    caller_id=row["caller_id"],
                                    month_utc=row["month_utc"],
                                    model_key=mk,
                                    cost_usd=c_usd,
                                    research_cost_usd=r_usd,
                                    at=at,
                                )
                            elif c_usd > existing_c + 1e-9 or r_usd > existing_r + 1e-9:
                                conn.execute(
                                    """
                                    UPDATE job_models
                                    SET cost_usd = ?,
                                        research_cost_usd = ?,
                                        input_tokens = ?,
                                        output_tokens = ?
                                    WHERE job_id = ? AND model_key = ?
                                    """,
                                    (c_usd, r_usd, in_tok, out_tok, job_id, mk),
                                )
                                self._upsert_usage_ledger_in_tx(
                                    conn,
                                    job_id=job_id,
                                    caller_id=row["caller_id"],
                                    month_utc=row["month_utc"],
                                    model_key=mk,
                                    cost_usd=c_usd,
                                    research_cost_usd=r_usd,
                                    at=at,
                                )
                        except (OSError, ValueError):
                            pass
                    if mstatus == "succeeded":
                        succeeded_count += 1

                reconciled_cost = self._refresh_job_actual_cost_in_tx(conn, job_id)
                unfinished_models = len(model_rows) - succeeded_count
                cap_exceeded_err: str | None = None
                if unfinished_models > 0:
                    auto_approve_usd: float | None = None
                    if caller_auto_approve_fn is not None:
                        try:
                            auto_approve_usd = caller_auto_approve_fn(row["caller_id"])
                        except Exception:
                            auto_approve_usd = None
                    cap_usd, cap_basis = compute_runtime_cost_cap(
                        float(row["estimated_cost_usd"]),
                        multiplier=runtime_cost_cap_multiplier,
                        auto_approve_usd=auto_approve_usd,
                    )
                    if cap_usd is not None and reconciled_cost > cap_usd + 1e-9:
                        cap_exceeded_err = format_runtime_cost_cap_error(
                            reconciled_cost,
                            cap_usd,
                            multiplier=float(runtime_cost_cap_multiplier),
                            estimated_cost_usd=float(row["estimated_cost_usd"]),
                            cap_basis_usd=cap_basis,
                        )

                if row["cancel_requested"] or cap_exceeded_err is not None:
                    cancel_err = cap_exceeded_err or row["error"] or "Canceled while running"
                    conn.execute(
                        """
                        UPDATE jobs
                        SET status = 'canceled', cancel_requested = 1, finished_at = ?, worker_pid = NULL, job_pgid = NULL,
                            error = ?
                        WHERE job_id = ?
                        """,
                        (at, cancel_err, job_id),
                    )
                    conn.execute(
                        "UPDATE job_models SET status = 'canceled', finished_at = ? WHERE job_id = ? AND status != 'succeeded'",
                        (at, job_id),
                    )
                    final_job = _unpack_job(conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone())
                    final_models = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM job_models WHERE job_id = ? ORDER BY weight DESC, model_key", (job_id,)
                        ).fetchall()
                    ]
                    terminal_to_finalize.append((final_job, final_models))
                    actions.append({"job_id": job_id, "action": "canceled", "succeeded_models": succeeded_count})
                elif int(row["retry_count"]) < int(row["max_retries"]):
                    conn.execute(
                        """
                        UPDATE jobs
                        SET status = 'queued', retry_count = retry_count + 1,
                            worker_pid = NULL, job_pgid = NULL
                        WHERE job_id = ?
                        """,
                        (job_id,),
                    )
                    conn.execute(
                        "UPDATE job_models SET status = 'pending', started_at = NULL WHERE job_id = ? AND status = 'running'",
                        (job_id,),
                    )
                    actions.append({
                        "job_id": job_id,
                        "action": "requeued",
                        "retry_count": int(row["retry_count"]) + 1,
                        "succeeded_models": succeeded_count,
                    })
                else:
                    all_models_succeeded = len(model_rows) > 0 and unfinished_models == 0
                    final_status = "succeeded" if all_models_succeeded else ("partial" if succeeded_count > 0 else "failed")
                    final_err = None if all_models_succeeded else "Exceeded max_retries after worker interruption"
                    conn.execute(
                        """
                        UPDATE jobs
                        SET status = ?, finished_at = ?, worker_pid = NULL, job_pgid = NULL,
                            error = ?
                        WHERE job_id = ?
                        """,
                        (final_status, at, final_err, job_id),
                    )
                    conn.execute(
                        """
                        UPDATE job_models
                        SET status = 'failed', finished_at = ?, error = COALESCE(error, 'Worker interrupted')
                        WHERE job_id = ? AND status IN ('pending', 'running')
                        """,
                        (at, job_id),
                    )
                    final_job = _unpack_job(conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone())
                    final_models = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM job_models WHERE job_id = ? ORDER BY weight DESC, model_key", (job_id,)
                        ).fetchall()
                    ]
                    terminal_to_finalize.append((final_job, final_models))
                    actions.append({
                        "job_id": job_id,
                        "action": final_status,
                        "succeeded_models": succeeded_count,
                    })

        for final_job, final_models in terminal_to_finalize:
            _finalize_reconciled_job_artifacts(jobs_root / final_job["job_id"], final_job, final_models)
        return actions

    def historical_cost_per_call(self) -> float | None:
        """Median/mean cost per completed model call when at least 4 samples exist."""
        with self._ro() as conn:
            rows = conn.execute(
                """
                SELECT cost_usd FROM job_models
                WHERE status = 'succeeded' AND cost_usd > 0
                ORDER BY finished_at DESC LIMIT 40
                """
            ).fetchall()
            if len(rows) < 4:
                return None
            return round(sum(float(r["cost_usd"]) for r in rows) / len(rows), 4)
