"""SQLite WAL job queue, per-model progress tracking, idempotency, and monthly spend ledger."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import uuid

from .schema import aggregate_job_results, write_job_artifacts

TERMINAL_STATUSES = frozenset({"succeeded", "partial", "failed", "canceled"})
ACTIVE_STATUSES = frozenset({"queued", "running"})
ALL_JOB_STATUSES = TERMINAL_STATUSES | ACTIVE_STATUSES
ALL_MODEL_STATUSES = frozenset({"pending", "running", "succeeded", "failed", "canceled"})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    caller_id TEXT NOT NULL,
    caller_name TEXT NOT NULL,
    project TEXT NOT NULL,
    title TEXT NOT NULL,
    mode TEXT NOT NULL,
    idempotency_key TEXT,
    spec_json TEXT NOT NULL,
    panel_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'partial', 'failed', 'canceled')),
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
    UNIQUE (caller_id, idempotency_key)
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
"""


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

    def __init__(self, db_path: str | Path):
        self.path = Path(db_path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        conn = sqlite3.connect(self.path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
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
        month = month or utc_month()
        with self._ro() as conn:
            return self._committed_monthly_spend_in_tx(conn, caller_id, month)

    def usage_summary(self, caller_id: str, month: str | None = None) -> dict:
        """Return caller's monthly spend, active job counts, and per-project cost breakdown."""
        month = month or utc_month()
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

    def create_job(
        self,
        *,
        caller_id: str,
        caller_name: str,
        spec: dict,
        panel_info: dict,
        estimated_cost_usd: float,
        monthly_budget_usd: float,
        now: datetime | None = None,
    ) -> tuple[dict, bool]:
        """Atomically insert a queued job (deduplicating idempotency_key and enforcing monthly budget).

        Returns (job_dict, deduplicated_bool).
        """
        now = now or utc_now()
        created = utc_stamp(now)
        month = utc_month(now)
        idem = spec.get("idempotency_key")

        with self._tx() as conn:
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

            current_spend = self._committed_monthly_spend_in_tx(conn, caller_id, month)
            if current_spend + float(estimated_cost_usd) > float(monthly_budget_usd) + 1e-9:
                raise BudgetExceededError(
                    f"Monthly budget exceeded ({current_spend:.2f} + {estimated_cost_usd:.2f} > {monthly_budget_usd:.2f} USD)",
                    month_spend_usd=current_spend,
                    estimated_cost_usd=float(estimated_cost_usd),
                    monthly_budget_usd=float(monthly_budget_usd),
                )

            job_id = new_job_id(now)
            max_retries = int(spec["execution"].get("max_retries", 2))
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, caller_id, caller_name, project, title, mode, idempotency_key,
                    spec_json, panel_json, status, estimated_cost_usd, actual_cost_usd,
                    created_at, month_utc, max_retries
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, 0.0, ?, ?, ?)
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
                    float(estimated_cost_usd),
                    created,
                    month,
                    max_retries,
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
            return job, False

    def get_job(self, job_id: str, *, caller_id: str | None = None) -> dict | None:
        with self._ro() as conn:
            if caller_id is not None:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE job_id = ? AND caller_id = ?",
                    (job_id, caller_id),
                ).fetchone()
            else:
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            job = _unpack_job(row)
            job["models"] = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM job_models WHERE job_id = ? ORDER BY weight DESC, model_key",
                    (job_id,),
                ).fetchall()
            ]
            return job

    def get_job_by_idempotency_key(self, caller_id: str, idempotency_key: str) -> dict | None:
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
        caller_id: str,
        project: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        query = "SELECT * FROM jobs WHERE caller_id = ?"
        params: list = [caller_id]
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
        with self._ro() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status").fetchall()
            counts = {r["status"]: int(r["cnt"]) for r in rows}
            return {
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
        at = utc_stamp(now)
        with self._tx() as conn:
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
                    cost_usd = ?, research_cost_usd = ?,
                    input_tokens = ?, output_tokens = ?, error = ?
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
            self._upsert_usage_ledger_in_tx(
                conn,
                job_id=job_id,
                caller_id=job_row["caller_id"],
                month_utc=job_row["month_utc"],
                model_key=model_key,
                cost_usd=cost_usd,
                research_cost_usd=research_cost_usd,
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
            res = conn.execute(
                """
                UPDATE jobs
                SET status = ?, finished_at = ?, error = ?,
                    archived_uri = COALESCE(?, archived_uri),
                    worker_pid = NULL, job_pgid = NULL
                WHERE job_id = ? AND status IN ('queued', 'running')
                """,
                (status, at, error, archived_uri, job_id),
            )
            return bool(res.rowcount)

    def set_archived_uri(self, job_id: str, uri: str) -> None:
        with self._tx() as conn:
            conn.execute("UPDATE jobs SET archived_uri = ? WHERE job_id = ?", (uri, job_id))

    def request_cancel(self, job_id: str, *, caller_id: str, now: datetime | None = None) -> tuple[dict | None, str]:
        """Owner-scoped cancel request.

        Returns (job_dict_or_None, action):
          - (None, 'not_found') if missing or owned by another caller
          - (job, 'canceled') if queued job was canceled immediately
          - (job, 'canceling') if running job was marked cancel_requested
          - (job, 'already_terminal') if already in a terminal state
        """
        at = utc_stamp(now)
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ? AND caller_id = ?",
                (job_id, caller_id),
            ).fetchone()
            if row is None:
                return None, "not_found"
            status = row["status"]
            if status in TERMINAL_STATUSES:
                return _unpack_job(row), "already_terminal"
            if status == "queued":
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
                updated = _unpack_job(conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone())
                return updated, "canceled"
            # status == 'running'
            conn.execute("UPDATE jobs SET cancel_requested = 1 WHERE job_id = ?", (job_id,))
            updated = _unpack_job(conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone())
            return updated, "canceling"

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
                            if ckpt.get("status") == "succeeded":
                                mstatus = "succeeded"
                                c_usd = round(float(ckpt.get("cost_usd") or 0.0), 6)
                                r_usd = round(float(ckpt.get("research_cost_usd") or 0.0), 6)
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
                                        int((ckpt.get("usage") or {}).get("input_tokens") or 0),
                                        int((ckpt.get("usage") or {}).get("output_tokens") or 0),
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
                        except (OSError, ValueError):
                            pass
                    if mstatus == "succeeded":
                        succeeded_count += 1

                self._refresh_job_actual_cost_in_tx(conn, job_id)

                if row["cancel_requested"]:
                    conn.execute(
                        """
                        UPDATE jobs
                        SET status = 'canceled', finished_at = ?, worker_pid = NULL, job_pgid = NULL,
                            error = COALESCE(error, 'Canceled while running')
                        WHERE job_id = ?
                        """,
                        (at, job_id),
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
                    final_status = "partial" if succeeded_count > 0 else "failed"
                    conn.execute(
                        """
                        UPDATE jobs
                        SET status = ?, finished_at = ?, worker_pid = NULL, job_pgid = NULL,
                            error = 'Exceeded max_retries after worker interruption'
                        WHERE job_id = ?
                        """,
                        (final_status, at, job_id),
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
