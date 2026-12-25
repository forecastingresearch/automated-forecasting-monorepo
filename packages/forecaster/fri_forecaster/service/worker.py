"""`fri-forecast-worker`: async execution lane for ad-hoc forecast jobs.

Design invariants:
- NEVER touches or holds `worker-forecast.lock` (completely separate lane from
  scheduled AIRO / RSI / EEAI dashboard runs).
- Mirrors `packages/ops/production.py:Runtime.environment()`: strips inherited
  `*_API_KEY` and consumer login vars, loads keys solely via `FORECASTER_ENV_FILE`,
  shares `FORECASTER_ECI_DIR` safely.
- Runs up to `max_concurrent_jobs` (default 2) jobs simultaneously while
  respecting per-caller `max_concurrent_jobs` from `/etc/fri-forecaster/callers.json`.
- Process-group isolation (`start_new_session=True`) per running job so
  cancellation sends `SIGTERM` cleanly to the job's process group while
  preserving completed model checkpoints.
- Per-model checkpointing (`<jobs_dir>/<job_id>/models/<model_key>.json`) and
  startup crash recovery (reconciles dead-PID `running` jobs, resumes only
  unfinished models bounded by `max_retries=2`).
- Supports release-switch `os.execv` between jobs (matching `production.py`) and
  optional GCS archival (`gcloud storage rsync`) when `results_bucket` is set.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

from fri_forecaster import baseline, harness, keys, prior_history, quorum_browser, tools, workspace

from .auth import AuthError, CallerRegistry
from .panel_resolver import is_safe_model_segment
from .schema import (
    aggregate_job_results,
    compile_job_call,
    decode_workspace_files,
    normalize_question_cells,
    normalize_quorum_answer,
    write_job_artifacts,
    write_json_atomic,
)
from .server import DEFAULT_AIRO_CONFIG, DEFAULT_CALLERS_PATH, DEFAULT_JOBS_DIR, ForecastApp, load_service_config
from .store import (
    DEFAULT_AUTO_APPROVE_USD,
    JobStore,
    compute_runtime_cost_cap,
    format_runtime_cost_cap_error,
    pid_is_alive,
)

DEFAULT_MAX_CONCURRENT_JOBS = 2
DEFAULT_POLL_INTERVAL_SEC = 1.0
DEFAULT_RUNTIME_COST_CAP_MULTIPLIER = 1.5
FORECASTER_REL = Path("packages/forecaster")
DISALLOWED_ENV_FILE_KEYS = frozenset({"OPENROUTER_API_KEY", "OPENAI_AUTH_TOKEN", *harness.LOGIN_TOKENS})
AMBIENT_SECRET_EXACT_KEYS = frozenset({"OPENAI_AUTH_TOKEN", *harness.LOGIN_TOKENS})


def _quorum_attempt_dirs(call_workdir: Path) -> list[Path]:
    """Return `attempt-*` subdirectories under `call_workdir` (plus `call_workdir` fallback).

    `harness.run_with_retries` executes each attempt inside `call_workdir/attempt-N/`
    and points `$FORECASTER_OUT` there, so Quorum browser daemons, screenshots,
    answer ledgers, and dry-run logs live under `attempt-*` rather than directly in
    `call_workdir`. Including `call_workdir` as a fallback also covers direct calls.
    """
    dirs: list[Path] = []
    if call_workdir.is_dir():
        attempt_dirs = sorted(
            (p for p in call_workdir.iterdir() if p.is_dir() and p.name.startswith("attempt-")),
            key=lambda p: p.name,
        )
        dirs.extend(attempt_dirs)
        dirs.append(call_workdir)
    return dirs


def _collect_quorum_metrics(quorum_dirs: list[Path]) -> tuple[int, int, int]:
    """Count `(screenshots, recorded_answers, dry_run_blocked_requests)` across Quorum attempt dirs."""
    screenshots = 0
    recorded_answers = 0
    blocked_requests = 0
    for qdir in quorum_dirs:
        shots_dir = qdir / "quorum_screenshots"
        if shots_dir.is_dir():
            screenshots += sum(1 for p in shots_dir.glob("*.png") if p.is_file())
        ans_file = qdir / "quorum_answers.json"
        if ans_file.is_file():
            try:
                loaded_ans = json.loads(ans_file.read_text(encoding="utf-8"))
                if isinstance(loaded_ans, list):
                    recorded_answers += len(loaded_ans)
            except (OSError, ValueError):
                pass
        blk_file = qdir / "quorum_dry_run_blocked.jsonl"
        if blk_file.is_file():
            try:
                blocked_requests += sum(
                    1 for ln in blk_file.read_text(encoding="utf-8").splitlines() if ln.strip()
                )
            except OSError:
                pass
    return screenshots, recorded_answers, blocked_requests


def _strip_ambient_secrets(env: dict[str, str]) -> dict[str, str]:
    """Remove inherited `*_API_KEY` and consumer CLI login/OAuth tokens from an env dict copy."""
    cleaned = dict(env)
    for key in list(cleaned):
        if key.endswith("_API_KEY") or key in AMBIENT_SECRET_EXACT_KEYS:
            cleaned.pop(key, None)
    return cleaned


def _sanitize_process_environ() -> None:
    """Strip inherited `*_API_KEY` and consumer CLI login/OAuth tokens from os.environ in place."""
    for key in list(os.environ):
        if key.endswith("_API_KEY") or key in AMBIENT_SECRET_EXACT_KEYS:
            os.environ.pop(key, None)


def build_isolated_env(
    *,
    airo_config: str | Path | None = None,
    env_file: str | Path | None = None,
    eci_dir: str | Path | None = None,
    research_backend: str = "exa",
    block_url_patterns: list[str] | None = None,
    block_domains: list[str] | None = None,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build an isolated subprocess environment mirroring `packages/ops/production.py:Runtime.environment()`.

    Strips ALL inherited `*_API_KEY` and consumer CLI auth token vars so runs
    read keys strictly from `FORECASTER_ENV_FILE` (never inherited shell keys or
    coding-provider OAuth logins).
    """
    env = _strip_ambient_secrets(os.environ if base_env is None else base_env)

    resolved_env_file = Path(env_file).expanduser().resolve() if env_file else None
    resolved_eci_dir = Path(eci_dir).expanduser().resolve() if eci_dir else None

    if airo_config and Path(airo_config).is_file():
        cfg = json.loads(Path(airo_config).read_text(encoding="utf-8"))
        root = Path(cfg["root"]).expanduser().resolve()
        home = root / "home"
        current_code = (root / "current").resolve() / "code" if (root / "current").exists() else None
        env["HOME"] = str(home)
        if cfg.get("path"):
            venv_bin = str(current_code / ".venv" / "bin") if current_code else ""
            env["PATH"] = f"{venv_bin}:{cfg['path']}" if venv_bin else str(cfg["path"])
        if current_code and (current_code / FORECASTER_REL / "node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js").exists():
            env["FORECASTER_PI"] = str(
                current_code / FORECASTER_REL / "node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js"
            )
        env["PI_CODING_AGENT_DIR"] = str(home / "pi-agent")
        env["TMPDIR"] = str(root / "tmp")
        if resolved_env_file is None:
            resolved_env_file = home / ".config" / "fri-forecaster" / "env"
        if resolved_eci_dir is None:
            resolved_eci_dir = root / "state" / "data"
        env["FORECASTER_PANEL_LOCK"] = str(root / "state" / "panel.lock")
        env.setdefault("FRI_ALERTS_FILE", str(home / ".config" / "fri-forecaster" / "alerts.json"))
    else:
        env.setdefault("PI_CODING_AGENT_DIR", os.path.join(tempfile.gettempdir(), "fri-forecast-worker-agent"))

    if resolved_env_file is not None:
        env["FORECASTER_ENV_FILE"] = str(resolved_env_file)
    if resolved_eci_dir is not None:
        env["FORECASTER_ECI_DIR"] = str(resolved_eci_dir)

    env.update(
        TZ="UTC",
        NODE_USE_ENV_PROXY="1",
        NO_PROXY="localhost,127.0.0.1,::1",
        no_proxy="localhost,127.0.0.1,::1",
        FORECASTER_SEARCH=research_backend,
    )

    if block_url_patterns:
        env[tools.BLOCK_ENV] = "\n".join(block_url_patterns)
    else:
        env.pop(tools.BLOCK_ENV, None)

    if block_domains:
        env[tools.BLOCK_DOMAINS_ENV] = " ".join(block_domains)
    else:
        env.pop(tools.BLOCK_DOMAINS_ENV, None)

    # Populate ONLY direct keys defined in FORECASTER_ENV_FILE for pi + research tools
    # (never OPENROUTER_API_KEY or consumer OAuth/login tokens).
    if resolved_env_file is not None:
        parsed = keys.parse_env(resolved_env_file)
        for k, v in parsed.items():
            if v and k not in DISALLOWED_ENV_FILE_KEYS:
                env[k] = v

    return harness.IsolatedEnv(env)


def _extract_research_cost(evidence: list[dict]) -> float:
    total = 0.0
    for ev in evidence or []:
        res = ev.get("result")
        if not isinstance(res, dict):
            continue
        c = res.get("cost_usd")
        if c is None and isinstance(res.get("costDollars"), dict):
            c = res["costDollars"].get("total")
        if isinstance(c, (int, float)) and not isinstance(c, bool):
            total += float(c)
    return round(total, 6)


def _archive_to_gcs(job_dir: Path, job_id: str, results_bucket: str) -> str | None:
    bucket = results_bucket.strip().removeprefix("gs://").rstrip("/")
    if not bucket:
        return None
    dest = f"gs://{bucket}/jobs/{job_id}"
    gcloud = shutil.which("gcloud")
    if not gcloud:
        sys.stderr.write(f"[fri-forecast-worker] gcloud not found; skipping GCS archive to {dest}\n")
        return None
    proc = subprocess.run(
        [gcloud, "storage", "rsync", "-r", str(job_dir), dest],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    if proc.returncode != 0:
        sys.stderr.write(f"[fri-forecast-worker] GCS archive failed ({proc.returncode}): {proc.stderr.strip()}\n")
        return None
    return dest


_write_job_artifacts = write_job_artifacts


def execute_job(
    job_id: str,
    *,
    store: JobStore,
    jobs_dir: str | Path,
    airo_config: str | Path | None = None,
    env_file: str | Path | None = None,
    eci_dir: str | Path | None = None,
    results_bucket: str | None = None,
    baseline_runner=None,
    cancel_event: threading.Event | None = None,
    runtime_cost_cap_multiplier: float | None = DEFAULT_RUNTIME_COST_CAP_MULTIPLIER,
    auto_approve_usd: float | None = None,
    callers: CallerRegistry | None = None,
) -> str:
    """Execute a single claimed job in-process (typically inside a dedicated job subprocess).

    - Resumes from completed `<job_dir>/models/<model_key>.json` checkpoints.
    - Runs unfinished panel models in parallel.
    - Enforces a runtime cost cap (`max(estimated_cost_usd, auto_approve_usd) * runtime_cost_cap_multiplier`)
      and cancels remaining work if running actual spend exceeds it while calls remain.
    - Handles cancellation cleanly while preserving completed checkpoints.
    - Writes canonical result.json, result.csv, evidence.json, events.jsonl, usage.json, bundle.zip.
    Returns final job status.
    """
    job_dir = Path(jobs_dir).expanduser().resolve() / job_id
    job = store.get_job(job_id)
    if job is None:
        raise RuntimeError(f"Job {job_id} not found in store")

    spec = job["spec"]
    panel_info = job["panel"]
    members = panel_info.get("members") or []
    models_dir = job_dir / "models"
    attempts_dir = job_dir / "attempts"
    models_dir.mkdir(parents=True, exist_ok=True)
    attempts_dir.mkdir(parents=True, exist_ok=True)

    run_fn = baseline_runner or baseline.run
    cancel = cancel_event or threading.Event()

    resolved_auto_approve_usd = DEFAULT_AUTO_APPROVE_USD
    if auto_approve_usd is not None:
        resolved_auto_approve_usd = float(auto_approve_usd)
    elif callers is not None:
        try:
            policy = callers.policy_for_caller_id(job["caller_id"])
            if policy is not None:
                resolved_auto_approve_usd = float(policy.auto_approve_usd)
        except (AuthError, OSError, ValueError):
            resolved_auto_approve_usd = DEFAULT_AUTO_APPROVE_USD

    est_cost_usd = float(job.get("estimated_cost_usd") or 0.0)
    runtime_cap_usd, cap_basis_usd = compute_runtime_cost_cap(
        est_cost_usd,
        multiplier=runtime_cost_cap_multiplier,
        auto_approve_usd=resolved_auto_approve_usd,
    )

    env = build_isolated_env(
        airo_config=airo_config,
        env_file=env_file,
        eci_dir=eci_dir,
        research_backend=spec["research"]["backend"],
        block_url_patterns=spec["research"].get("block_url_patterns"),
        block_domains=spec["research"].get("block_domains"),
    )

    raw_timeout = spec["execution"].get("per_call_timeout_sec")
    per_call_timeout = int(raw_timeout) if raw_timeout is not None else None
    raw_max_turns = (spec.get("execution") or {}).get("max_turns")
    max_turns = int(raw_max_turns) if (raw_max_turns is not None and int(raw_max_turns) > 0) else 0
    batch_mode = spec["execution"]["batch_mode"]
    calls_per_model = (
        max(1, len(spec["questions"]))
        if spec["mode"] == "questions" and batch_mode == "per_question"
        else 1
    )
    total_planned_calls = max(1, len(members) * calls_per_model)
    est_per_call = (est_cost_usd / total_planned_calls) if est_cost_usd > 0 else 0.0

    # Load already-succeeded checkpoints and all persisted DB spend before spawning unfinished
    # models so initial running_cost, prior spend, and remaining_calls are exact from t=0.
    prior_model_rows = {m["model_key"]: m for m in (job.get("models") or [])}
    receipts_by_key: dict[str, dict] = {}
    pending_members: list[dict] = []
    initial_completed_call_cost = 0.0
    initial_completed_call_count = 0
    for member in members:
        mk = member["key"]
        if not is_safe_model_segment(mk):
            pending_members.append(member)
            continue
        ckpt_path = models_dir / f"{mk}.json"
        loaded_ckpt: dict | None = None
        if ckpt_path.is_file():
            try:
                existing = json.loads(ckpt_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict) and existing.get("status") == "succeeded":
                    ckpt_llm = float(existing.get("cost_usd") or 0.0)
                    ckpt_res = float(existing.get("research_cost_usd") or 0.0)
                    store.record_model_result(
                        job_id,
                        mk,
                        status="succeeded",
                        elapsed_sec=float(existing.get("elapsed_sec") or 0.0),
                        cost_usd=ckpt_llm,
                        research_cost_usd=ckpt_res,
                        input_tokens=int((existing.get("usage") or {}).get("input_tokens") or 0),
                        output_tokens=int((existing.get("usage") or {}).get("output_tokens") or 0),
                    )
                    prior_row = prior_model_rows.get(mk) or {}
                    prior_total = float(prior_row.get("cost_usd") or 0.0) + float(prior_row.get("research_cost_usd") or 0.0)
                    initial_completed_call_cost = round(
                        initial_completed_call_cost + max(ckpt_llm + ckpt_res, prior_total),
                        6,
                    )
                    initial_completed_call_count += calls_per_model
                    loaded_ckpt = existing
            except (OSError, ValueError):
                pass
        if loaded_ckpt is not None:
            receipts_by_key[mk] = loaded_ckpt
        else:
            pending_members.append(member)

    refreshed_job = store.get_job(job_id) or job
    prior_model_rows = {m["model_key"]: m for m in (refreshed_job.get("models") or [])}
    initial_persisted_cost = round(
        sum(
            float(m.get("cost_usd") or 0.0) + float(m.get("research_cost_usd") or 0.0)
            for m in prior_model_rows.values()
        ),
        6,
    )

    cost_cond = threading.Condition()
    running_cost = [0.0]
    completed_call_cost = [initial_completed_call_cost]
    completed_call_count = [initial_completed_call_count]
    in_flight_calls = [0]
    remaining_calls = [sum(calls_per_model for m in pending_members if is_safe_model_segment(m["key"]))]
    cap_exceeded_msg: list[str | None] = [None]
    cap_cancel_triggered = [False]

    def _reserve_unit_locked() -> float:
        unit = est_per_call
        if completed_call_count[0] > 0:
            avg_cost = completed_call_cost[0] / completed_call_count[0]
            if avg_cost > unit:
                unit = avg_cost
        return unit

    def _release_skipped_calls(count: int) -> None:
        if count <= 0:
            return
        with cost_cond:
            remaining_calls[0] = max(0, remaining_calls[0] - count)
            cost_cond.notify_all()

    def _acquire_call_slot() -> str | None:
        """Reserve budget capacity before launching a harness call to bound parallel overshoot."""
        while True:
            if store.is_cancel_requested(job_id):
                cancel.set()
            newly_exceeded: str | None = None
            with cost_cond:
                if cap_exceeded_msg[0] is not None:
                    return cap_exceeded_msg[0]
                if cancel.is_set():
                    return "Canceled during execution"
                if (
                    runtime_cap_usd is not None
                    and running_cost[0] > runtime_cap_usd + 1e-9
                    and remaining_calls[0] > 0
                ):
                    cap_exceeded_msg[0] = format_runtime_cost_cap_error(
                        running_cost[0],
                        runtime_cap_usd,
                        multiplier=float(runtime_cost_cap_multiplier),
                        estimated_cost_usd=est_cost_usd,
                        cap_basis_usd=cap_basis_usd,
                    )
                    cap_cancel_triggered[0] = True
                    newly_exceeded = cap_exceeded_msg[0]
                    cost_cond.notify_all()
                else:
                    if runtime_cap_usd is None:
                        in_flight_calls[0] += 1
                        return None
                    unit = _reserve_unit_locked()
                    if in_flight_calls[0] == 0 or (
                        running_cost[0] + (in_flight_calls[0] + 1) * unit <= runtime_cap_usd + 1e-9
                    ):
                        in_flight_calls[0] += 1
                        return None
                    cost_cond.wait(timeout=0.25)
            if newly_exceeded is not None:
                cancel.set()
                store.mark_cancel_requested(job_id, reason=newly_exceeded)
                return newly_exceeded

    def _record_call_cost(
        delta_usd: float,
        *,
        finished_calls: int = 0,
        release_in_flight: bool = False,
        count_as_completed: bool = False,
    ) -> str | None:
        newly_exceeded: str | None = None
        with cost_cond:
            if release_in_flight:
                in_flight_calls[0] = max(0, in_flight_calls[0] - 1)
            if finished_calls > 0:
                remaining_calls[0] = max(0, remaining_calls[0] - finished_calls)
            if delta_usd > 0:
                running_cost[0] = round(running_cost[0] + float(delta_usd), 6)
            if count_as_completed:
                completed_call_count[0] += 1
                if delta_usd > 0:
                    completed_call_cost[0] = round(completed_call_cost[0] + float(delta_usd), 6)
            if (
                runtime_cap_usd is not None
                and running_cost[0] > runtime_cap_usd + 1e-9
                and remaining_calls[0] > 0
            ):
                if cap_exceeded_msg[0] is None:
                    cap_exceeded_msg[0] = format_runtime_cost_cap_error(
                        running_cost[0],
                        runtime_cap_usd,
                        multiplier=float(runtime_cost_cap_multiplier),
                        estimated_cost_usd=est_cost_usd,
                        cap_basis_usd=cap_basis_usd,
                    )
                    cap_cancel_triggered[0] = True
                    newly_exceeded = cap_exceeded_msg[0]
            result_err = cap_exceeded_msg[0]
            cost_cond.notify_all()
        if newly_exceeded is not None:
            cancel.set()
            store.mark_cancel_requested(job_id, reason=newly_exceeded)
        return result_err

    if initial_persisted_cost > 0:
        _record_call_cost(initial_persisted_cost, finished_calls=0)

    def _run_one_model(member: dict) -> dict:
        mk = member["key"]
        if not is_safe_model_segment(mk):
            raise ValueError(f"Unsafe model_key {mk!r}")
        ckpt_path = models_dir / f"{mk}.json"
        prior_row = prior_model_rows.get(mk) or {}
        prior_llm_cost = float(prior_row.get("cost_usd") or 0.0)
        prior_research_cost = float(prior_row.get("research_cost_usd") or 0.0)
        prior_in_tok = int(prior_row.get("input_tokens") or 0)
        prior_out_tok = int(prior_row.get("output_tokens") or 0)

        if cancel.is_set() or store.is_cancel_requested(job_id):
            _release_skipped_calls(calls_per_model)
            cancel_err = cap_exceeded_msg[0] or "Canceled before start"
            receipt = {
                "model_key": mk,
                "label": member.get("label", mk),
                "epoch_name": member["epoch_name"],
                "lab": member.get("lab"),
                "pi_model": member["pi_model"],
                "eci": member.get("eci"),
                "weight": member.get("weight"),
                "status": "canceled",
                "elapsed_sec": 0.0,
                "cost_usd": round(prior_llm_cost, 6),
                "research_cost_usd": round(prior_research_cost, 6),
                "usage": {
                    "input_tokens": prior_in_tok,
                    "output_tokens": prior_out_tok,
                    "cost_usd": round(prior_llm_cost, 6),
                    "research_cost_usd": round(prior_research_cost, 6),
                },
                "cells": {},
                "answer": {},
                "evidence": [],
                "trace_files": [],
                "error": cancel_err,
            }
            store.record_model_result(
                job_id,
                mk,
                status="canceled",
                cost_usd=prior_llm_cost,
                research_cost_usd=prior_research_cost,
                input_tokens=prior_in_tok,
                output_tokens=prior_out_tok,
                error=cancel_err,
            )
            return receipt

        t0 = time.monotonic()
        marked_running = False
        model_attempts = attempts_dir / mk
        model_attempts.mkdir(parents=True, exist_ok=True)
        cwd_dir = Path(tempfile.gettempdir()) / "fri-forecast-w"
        cwd_dir.mkdir(parents=True, exist_ok=True)

        if spec["mode"] == "questions" and batch_mode == "per_question":
            call_specs = [compile_job_call(spec, question_subset=[q]) for q in spec["questions"]]
        else:
            call_specs = [compile_job_call(spec)]

        merged_cells: dict = {}
        merged_evidence: list[dict] = []
        merged_answer: dict = {}
        trace_paths: list[str] = []
        attempt_llm_cost = 0.0
        attempt_research_cost = 0.0
        attempt_in_tok = 0
        total_cached_tok = 0
        attempt_out_tok = 0
        total_turns = 0
        total_compactions = 0
        total_compaction_failures = 0
        total_refusals = 0
        workspace_artifacts: list[str] = []
        validation_ok: bool | None = None
        validation_problems: list[str] = []
        quorum_dry_run_blocked_requests = 0
        quorum_screenshots_count = 0
        quorum_recorded_answers_count = 0
        error_msg: str | None = None

        ws_real: str | None = None
        ws_cfg: dict | None = None
        ws_ro_list: list[str] = []
        history_bundle = None
        seeded_files: set[str] = set()
        if spec["mode"] == "workspace":
            ws_cfg = spec.get("workspace") or {}
            ws_files = decode_workspace_files(ws_cfg)
            ws_ro_list = list(ws_cfg.get("readonly") or ())
            if ws_cfg.get("prior_history") is not None:
                history_bundle = prior_history.materialize_config(
                    ws_cfg["prior_history"],
                    target_model=member,
                )
                if history_bundle.history_dir is not None:
                    prior_history.check_no_path_collisions(ws_files, history_bundle.history_dir)
                    for rel_p, content_text in history_bundle.files.items():
                        ws_files[rel_p] = content_text.encode("utf-8")
                    for ro_item in history_bundle.readonly:
                        if ro_item not in ws_ro_list:
                            ws_ro_list.append(ro_item)
            seeded_files = set(ws_files.keys())
            ws_dir = job_dir / "workspaces" / mk
            ws_real = workspace.prepare_workspace(
                ws_dir,
                files=ws_files,
                readonly=ws_ro_list,
                ensure_dirs=ws_cfg.get("ensure_dirs") or (),
                preserve_existing=True,
            )

        completed_all_calls = False
        canceled_mid_run = False
        unaccounted_calls = len(call_specs)
        try:
            for idx, cspec in enumerate(call_specs):
                slot_err = _acquire_call_slot()
                if slot_err is not None:
                    canceled_mid_run = True
                    error_msg = slot_err
                    break
                if not marked_running:
                    store.mark_model_running(job_id, mk)
                    marked_running = True
                call_workdir = model_attempts / (f"q-{idx}" if len(call_specs) > 1 else "call")
                call_workdir.mkdir(parents=True, exist_ok=True)
                extra_kwargs: dict = {}
                if spec["mode"] == "workspace" and ws_real is not None and ws_cfg is not None:
                    ro_list = list(ws_ro_list)
                    py_timeout = float(ws_cfg.get("python_timeout_sec") or workspace.DEFAULT_PYTHON_TIMEOUT)
                    extra_kwargs["extra_tools"] = workspace.workspace_tools(
                        ws_real,
                        readonly=ro_list,
                        allow_python=bool(ws_cfg.get("allow_python", True)),
                        python_timeout=py_timeout,
                        sandbox_backend="bwrap",
                    )
                    if ws_cfg.get("validate_script"):
                        extra_kwargs["submit_validator"] = {
                            "module": "fri_forecaster.workspace",
                            "function": "validate_workspace_script",
                            "kwargs": {
                                "workspace_dir": ws_real,
                                "script": ws_cfg["validate_script"],
                                "args": list(ws_cfg.get("validate_args") or ()),
                                "readonly": ro_list,
                                "timeout_seconds": py_timeout,
                                "sandbox_backend": "bwrap",
                            },
                        }
                elif spec["mode"] == "quorum":
                    q_cfg = spec.get("quorum") or {}
                    q_prefix = str(q_cfg.get("participant_prefix") or "fri-forecaster")
                    q_participant = f"{q_prefix}-{mk}-{job_id[-8:]}"
                    extra_kwargs["extra_tools"] = quorum_browser.quorum_browser_tools(
                        q_cfg["url"],
                        dry_run=bool(q_cfg.get("dry_run", True)),
                        participant_id=q_participant,
                        include_screenshots=bool(q_cfg.get("include_screenshots", True)),
                        block_domains=spec["research"].get("block_domains") or (),
                        block_url_patterns=spec["research"].get("block_url_patterns") or (),
                    )
                call_prompt = (
                    prior_history.apply_prompt_instruction(cspec["prompt"], history_bundle)
                    if history_bundle is not None
                    else cspec["prompt"]
                )
                call_llm_cost = 0.0
                call_research_cost = 0.0
                call_failed = False
                call_finished = False
                finished_now = 0
                remaining_in_model = len(call_specs) - 1 - idx
                cap_err: str | None = None
                try:
                    res = run_fn(
                        member["model"],
                        call_prompt,
                        workdir=str(call_workdir),
                        cell_schema=cspec["cell_schema"],
                        key_fields=cspec["key_fields"],
                        allowed_keys=cspec["allowed_keys"],
                        submit_forecast=cspec["submit_forecast"],
                        submit_cells=cspec.get("submit_cells"),
                        env=env,
                        timeout=per_call_timeout,
                        cwd=str(cwd_dir),
                        retries=0,
                        max_turns=max_turns,
                        flat_context=cspec.get("flat_context"),
                        **extra_kwargs,
                    )
                    usage = res.get("usage") or {}
                    evidence = res.get("evidence") or []
                    merged_cells.update(res.get("cells") or {})
                    merged_evidence.extend(evidence)
                    if res.get("answer"):
                        if len(call_specs) == 1:
                            merged_answer = res["answer"]
                        else:
                            merged_answer[f"call_{idx}"] = res["answer"]
                    if res.get("trace"):
                        trace_paths.append(str(res["trace"]))
                    call_llm_cost = float(usage.get("cost_usd") or 0.0)
                    call_research_cost = _extract_research_cost(evidence)
                    call_in_tok = int(usage.get("input_tokens") or 0)
                    call_out_tok = int(usage.get("output_tokens") or 0)
                    attempt_llm_cost += call_llm_cost
                    attempt_research_cost += call_research_cost
                    attempt_in_tok += call_in_tok
                    total_cached_tok += int(usage.get("cached_tokens") or 0)
                    attempt_out_tok += call_out_tok
                    total_turns += int(usage.get("turns") or 0)
                    total_compactions += int(usage.get("compactions") or 0)
                    total_compaction_failures += int(usage.get("compaction_failures") or 0)
                    total_refusals += int(usage.get("refusals") or 0)
                    # Persist spend durably to SQLite immediately after each harness call returns,
                    # before launching any next call or writing the model receipt.
                    if call_llm_cost > 0 or call_research_cost > 0 or call_in_tok > 0 or call_out_tok > 0:
                        store.add_model_spend(
                            job_id,
                            mk,
                            cost_usd=call_llm_cost,
                            research_cost_usd=call_research_cost,
                            input_tokens=call_in_tok,
                            output_tokens=call_out_tok,
                        )
                    if res.get("fatal") or usage.get("api_error") or (res.get("rc") not in (0, None)):
                        has_output = (
                            bool(res.get("answer"))
                            if spec["mode"] in ("workspace", "quorum")
                            else bool(res.get("cells") or {})
                        )
                        if not has_output:
                            call_failed = True
                            base_err = str(res.get("fatal") or usage.get("api_error") or f"exit rc={res.get('rc')}")
                            ref = harness.refusal_summary(usage, model=member["model"])
                            error_msg = f"{ref}; {base_err}" if ref else base_err
                    finished_now = 1 + (remaining_in_model if call_failed else 0)
                    unaccounted_calls = max(0, unaccounted_calls - finished_now)
                    call_finished = True
                finally:
                    if spec["mode"] == "quorum":
                        quorum_dirs = _quorum_attempt_dirs(call_workdir)
                        for qdir in quorum_dirs:
                            try:
                                quorum_browser.shutdown_browser(qdir)
                            except Exception:
                                pass
                        # Collect Quorum audit metrics across attempt-* directories (and call_workdir fallback).
                        q_shots, q_ans, q_blk = _collect_quorum_metrics(quorum_dirs)
                        quorum_screenshots_count += q_shots
                        quorum_recorded_answers_count += q_ans
                        quorum_dry_run_blocked_requests += q_blk
                    cap_err = _record_call_cost(
                        call_llm_cost + call_research_cost,
                        finished_calls=finished_now,
                        release_in_flight=True,
                        count_as_completed=call_finished,
                    )
                if call_failed:
                    break
                if cap_err is not None and remaining_in_model > 0:
                    canceled_mid_run = True
                    error_msg = cap_err
                    break
            else:
                completed_all_calls = True
        except Exception as exc:
            error_msg = f"{type(exc).__name__}: {exc}"
        finally:
            if unaccounted_calls > 0:
                _release_skipped_calls(unaccounted_calls)

        if spec["mode"] == "workspace" and ws_real is not None and ws_cfg is not None:
            ws_root = Path(ws_real)
            if ws_root.is_dir():
                for p in sorted(ws_root.rglob("*")):
                    if p.is_symlink() or not p.is_file() or p.name.startswith(".tmp-ws-"):
                        continue
                    rel = p.relative_to(ws_root).as_posix()
                    if rel not in seeded_files:
                        workspace_artifacts.append(rel)
            if ws_cfg.get("validate_script") and error_msg is None:
                try:
                    validation_problems = workspace.validate_workspace_script(
                        merged_answer,
                        workspace_dir=ws_real,
                        script=ws_cfg["validate_script"],
                        args=list(ws_cfg.get("validate_args") or ()),
                        readonly=list(ws_ro_list),
                        timeout_seconds=float(ws_cfg.get("python_timeout_sec") or workspace.DEFAULT_PYTHON_TIMEOUT),
                        sandbox_backend="bwrap",
                    )
                    validation_ok = len(validation_problems) == 0
                except Exception as exc:
                    validation_ok = False
                    validation_problems = [f"{type(exc).__name__}: {exc}"]

        if spec["mode"] == "questions":
            merged_cells = normalize_question_cells(spec, merged_cells)
        elif spec["mode"] == "quorum":
            merged_answer = normalize_quorum_answer(merged_answer)

        expected_cells = any(bool(cs.get("allowed_keys")) for cs in call_specs)
        elapsed = round(time.monotonic() - t0, 3)
        if canceled_mid_run:
            status = "canceled"
            error_msg = error_msg or cap_exceeded_msg[0] or "Canceled by caller"
        elif completed_all_calls and error_msg is None:
            if expected_cells and not merged_cells:
                if cancel.is_set() or store.is_cancel_requested(job_id):
                    status = "canceled"
                    error_msg = cap_exceeded_msg[0] or "Canceled by caller"
                else:
                    status = "failed"
                    error_msg = "Model finished without delivering any forecast cells"
            else:
                status = "succeeded"
        elif cancel.is_set() or store.is_cancel_requested(job_id):
            status = "canceled"
            error_msg = error_msg or cap_exceeded_msg[0] or "Canceled by caller"
        elif error_msg is not None:
            status = "failed"
        elif expected_cells and not merged_cells:
            status = "failed"
            error_msg = "Model finished without delivering any forecast cells"
        else:
            status = "succeeded"

        total_llm_cost = round(prior_llm_cost + attempt_llm_cost, 6)
        total_research_cost = round(prior_research_cost + attempt_research_cost, 6)
        total_in_tok = prior_in_tok + attempt_in_tok
        total_out_tok = prior_out_tok + attempt_out_tok

        receipt = {
            "model_key": mk,
            "label": member.get("label", mk),
            "epoch_name": member["epoch_name"],
            "lab": member.get("lab"),
            "pi_model": member["pi_model"],
            "eci": member.get("eci"),
            "weight": member.get("weight"),
            "status": status,
            "elapsed_sec": elapsed,
            "cost_usd": total_llm_cost,
            "research_cost_usd": total_research_cost,
            "usage": {
                "turns": total_turns,
                "input_tokens": total_in_tok,
                "cached_tokens": total_cached_tok,
                "output_tokens": total_out_tok,
                "compactions": total_compactions,
                "compaction_failures": total_compaction_failures,
                "refusals": total_refusals,
                "cost_usd": total_llm_cost,
                "research_cost_usd": total_research_cost,
            },
            "cells": merged_cells,
            "answer": merged_answer,
            **(
                {
                    "workspace_artifacts": workspace_artifacts,
                    "validation_ok": validation_ok,
                    "validation_problems": validation_problems[:50],
                    **({"prior_history": history_bundle.metadata} if history_bundle is not None else {}),
                }
                if spec["mode"] == "workspace"
                else (
                    {
                        "quorum_dry_run": bool((spec.get("quorum") or {}).get("dry_run", True)),
                        "quorum_dry_run_blocked_requests": quorum_dry_run_blocked_requests,
                        "quorum_screenshots_count": quorum_screenshots_count,
                        "quorum_recorded_answers_count": quorum_recorded_answers_count,
                    }
                    if spec["mode"] == "quorum"
                    else {}
                )
            ),
            "evidence": merged_evidence,
            "trace_files": trace_paths,
            "error": error_msg,
        }
        # Only overwrite checkpoint when succeeded or when no prior succeeded checkpoint exists.
        if status == "succeeded" or not ckpt_path.is_file():
            write_json_atomic(ckpt_path, receipt)
        store.record_model_result(
            job_id,
            mk,
            status=status,
            elapsed_sec=elapsed,
            cost_usd=receipt["cost_usd"],
            research_cost_usd=receipt["research_cost_usd"],
            input_tokens=total_in_tok,
            output_tokens=total_out_tok,
            error=error_msg,
        )
        return receipt

    if pending_members:
        with ThreadPoolExecutor(max_workers=max(1, len(pending_members))) as pool:
            future_map = {pool.submit(_run_one_model, m): m for m in pending_members}
            for fut in as_completed(future_map):
                m = future_map[fut]
                try:
                    rec = fut.result()
                except Exception as exc:
                    prior_row = prior_model_rows.get(m["key"]) or {}
                    rec = {
                        "model_key": m["key"],
                        "epoch_name": m["epoch_name"],
                        "lab": m.get("lab"),
                        "pi_model": m["pi_model"],
                        "status": "failed",
                        "elapsed_sec": 0.0,
                        "cost_usd": round(float(prior_row.get("cost_usd") or 0.0), 6),
                        "research_cost_usd": round(float(prior_row.get("research_cost_usd") or 0.0), 6),
                        "usage": {},
                        "cells": {},
                        "answer": {},
                        "evidence": [],
                        "trace_files": [],
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                    store.record_model_result(job_id, m["key"], status="failed", error=rec["error"])
                receipts_by_key[m["key"]] = rec

    ordered_receipts = [receipts_by_key[m["key"]] for m in members if m["key"] in receipts_by_key]
    succeeded_n = sum(1 for r in ordered_receipts if r["status"] == "succeeded")
    all_succeeded = bool(ordered_receipts) and succeeded_n == len(ordered_receipts)
    if cap_cancel_triggered[0]:
        if all_succeeded:
            final_status = "succeeded"
            final_error = None
        else:
            final_status = "canceled"
            final_error = cap_exceeded_msg[0]
    elif cancel.is_set() or store.is_cancel_requested(job_id):
        final_status = "canceled"
        final_error = "Canceled by caller"
    elif all_succeeded:
        final_status = "succeeded"
        final_error = None
    elif succeeded_n > 0:
        final_status = "partial"
        failed_models = [r["model_key"] for r in ordered_receipts if r["status"] != "succeeded"]
        final_error = f"Partial completion; failed models: {', '.join(failed_models)}"
    else:
        final_status = "failed"
        final_error = "; ".join(f"{r['model_key']}: {r.get('error')}" for r in ordered_receipts if r.get("error")) or "All models failed"

    result = aggregate_job_results(spec, panel_info, ordered_receipts)
    result["job_id"] = job_id
    result["status"] = final_status
    result["error"] = final_error

    all_evidence = [
        {"model_key": r["model_key"], **ev}
        for r in ordered_receipts
        for ev in (r.get("evidence") or [])
    ]
    trace_files = [Path(tp) for r in ordered_receipts for tp in (r.get("trace_files") or [])]
    _write_job_artifacts(job_dir, result, all_evidence, trace_files)

    archived_uri = None
    if results_bucket:
        archived_uri = _archive_to_gcs(job_dir, job_id, results_bucket)
    store.finish_job(job_id, final_status, error=final_error, archived_uri=archived_uri)
    return final_status


class ForecastWorker:
    """Async supervisor for the separate ad-hoc forecast worker lane."""

    def __init__(
        self,
        *,
        store: JobStore,
        jobs_dir: str | Path,
        callers: CallerRegistry,
        max_concurrent_jobs: int = DEFAULT_MAX_CONCURRENT_JOBS,
        airo_config: str | Path | None = None,
        env_file: str | Path | None = None,
        eci_dir: str | Path | None = None,
        results_bucket: str | None = None,
        poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
        release_code_path: Path | None = None,
        signal_pgid_fn=None,
        runtime_cost_cap_multiplier: float | None = DEFAULT_RUNTIME_COST_CAP_MULTIPLIER,
    ):
        self.store = store
        self.jobs_dir = Path(jobs_dir).expanduser().resolve()
        self.callers = callers
        self.max_concurrent_jobs = max(1, int(max_concurrent_jobs))
        self.airo_config = Path(airo_config) if airo_config else None
        self.env_file = Path(env_file) if env_file else None
        self.eci_dir = Path(eci_dir) if eci_dir else None
        self.results_bucket = results_bucket
        self.poll_interval_sec = float(poll_interval_sec)
        self._active: dict[str, subprocess.Popen] = {}
        self._cancel_signaled: set[str] = set()
        self._stop = False
        self._startup_release = release_code_path or self._current_release_code()
        self._signal_pgid = signal_pgid_fn or ForecastApp._default_signal_pgid
        self.runtime_cost_cap_multiplier = runtime_cost_cap_multiplier

    def _current_release_code(self) -> Path | None:
        if not self.airo_config or not self.airo_config.is_file():
            return None
        try:
            cfg = json.loads(self.airo_config.read_text(encoding="utf-8"))
            current = Path(cfg["root"]).expanduser().resolve() / "current"
            if current.exists():
                return current.resolve(strict=True) / "code"
        except (OSError, ValueError, KeyError):
            return None
        return None

    def _caller_limit(self, caller_id: str) -> int:
        try:
            policy = self.callers.policy_for_caller_id(caller_id)
        except (AuthError, OSError, ValueError) as exc:
            sys.stderr.write(
                f"[fri-forecast-worker] caller policy lookup failed for {caller_id!r}: {exc}; defaulting limit=1\n"
            )
            return 1
        return policy.max_concurrent_jobs if policy is not None else 1

    def _caller_auto_approve_usd(self, caller_id: str) -> float:
        try:
            policy = self.callers.policy_for_caller_id(caller_id)
        except (AuthError, OSError, ValueError) as exc:
            sys.stderr.write(
                f"[fri-forecast-worker] caller policy lookup failed for {caller_id!r}: {exc}; "
                f"defaulting auto_approve_usd={DEFAULT_AUTO_APPROVE_USD:.2f}\n"
            )
            return DEFAULT_AUTO_APPROVE_USD
        return float(policy.auto_approve_usd) if policy is not None else DEFAULT_AUTO_APPROVE_USD

    def _reconcile_dead(self) -> list[dict]:
        return self.store.reconcile_dead_running_jobs(
            jobs_dir=self.jobs_dir,
            pid_alive_fn=pid_is_alive,
            active_job_ids=set(self._active),
            current_worker_pid=os.getpid(),
            runtime_cost_cap_multiplier=self.runtime_cost_cap_multiplier,
            caller_auto_approve_fn=self._caller_auto_approve_usd,
        )

    def _spawn_job_subprocess(self, job_id: str) -> subprocess.Popen:
        cmd = [
            sys.executable,
            "-m",
            "fri_forecaster.service.worker",
            "--run-job",
            job_id,
            "--jobs-dir",
            str(self.jobs_dir),
            "--db",
            str(self.store.path),
        ]
        if self.airo_config:
            cmd.extend(["--airo-config", str(self.airo_config)])
        if self.env_file:
            cmd.extend(["--env-file", str(self.env_file)])
        if self.eci_dir:
            cmd.extend(["--eci-dir", str(self.eci_dir)])
        if self.results_bucket:
            cmd.extend(["--results-bucket", self.results_bucket])
        if self.runtime_cost_cap_multiplier is not None:
            cmd.extend(["--runtime-cost-cap-multiplier", str(self.runtime_cost_cap_multiplier)])
        job = self.store.get_job(job_id)
        if job is not None:
            cmd.extend(["--auto-approve-usd", str(self._caller_auto_approve_usd(job["caller_id"]))])
        child_env = _strip_ambient_secrets(os.environ)
        proc = subprocess.Popen(cmd, env=child_env, start_new_session=True)
        try:
            self.store.set_job_pgid(job_id, proc.pid)
        except Exception:
            self._signal_pgid(proc.pid)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            raise
        return proc

    def signal_canceled_active(self) -> list[str]:
        """Deliver SIGTERM to any active job subprocess whose cancel_requested flag is set."""
        signaled: list[str] = []
        for job_id, proc in list(self._active.items()):
            if proc.poll() is not None:
                continue
            if job_id in self._cancel_signaled:
                continue
            if self.store.is_cancel_requested(job_id):
                self._cancel_signaled.add(job_id)
                if self._signal_pgid(proc.pid):
                    signaled.append(job_id)
        return signaled

    def reap_finished(self) -> list[str]:
        finished = []
        for job_id, proc in list(self._active.items()):
            if proc.poll() is not None:
                del self._active[job_id]
                self._cancel_signaled.discard(job_id)
                finished.append(job_id)
        return finished

    def check_release_update(self, argv: list[str] | None = None) -> bool:
        """If no jobs are active and `<airo_root>/current/code` switched, os.execv into the new release."""
        if self._active or self._startup_release is None:
            return False
        latest = self._current_release_code()
        if latest is None or latest == self._startup_release:
            return False
        new_python = latest / ".venv" / "bin" / "python"
        exe = str(new_python) if new_python.is_file() else sys.executable
        exec_argv = [exe, "-m", "fri_forecaster.service.worker", *(argv if argv is not None else sys.argv[1:])]
        sys.stderr.write(f"[fri-forecast-worker] release switched {self._startup_release} -> {latest}; execv\n")
        os.execv(exe, exec_argv)
        return True

    def tick(self) -> int:
        """One supervisor pass: reap finished subprocesses, expire stale approvals, signal canceled jobs, reconcile dead jobs, claim & spawn."""
        self.reap_finished()
        self.store.expire_pending_approvals()
        self.signal_canceled_active()
        self._reconcile_dead()
        started = 0
        while len(self._active) < self.max_concurrent_jobs:
            claimed = self.store.claim_next_job(
                global_max_concurrent=self.max_concurrent_jobs,
                caller_max_concurrent_fn=self._caller_limit,
                worker_pid=os.getpid(),
            )
            if claimed is None:
                break
            job_id = claimed["job_id"]
            if self.store.is_cancel_requested(job_id):
                self._reconcile_dead()
                continue
            try:
                proc = self._spawn_job_subprocess(job_id)
            except Exception as exc:
                sys.stderr.write(
                    f"[fri-forecast-worker] failed to spawn subprocess for {job_id}: {type(exc).__name__}: {exc}\n"
                )
                self._reconcile_dead()
                break
            self._active[job_id] = proc
            started += 1
        self.signal_canceled_active()
        return started

    def run_forever(self, *, once: bool = False) -> None:
        self._reconcile_dead()
        while not self._stop:
            self.check_release_update()
            self.tick()
            if once:
                for proc in list(self._active.values()):
                    proc.wait()
                self.reap_finished()
                return
            time.sleep(self.poll_interval_sec)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="fri-forecast-worker", description="FRI Forecast async ad-hoc job worker")
    ap.add_argument("--config", default=os.environ.get("FRI_FORECAST_CONFIG", "/etc/fri-forecaster/service.json"))
    ap.add_argument("--jobs-dir", default=None)
    ap.add_argument("--db", default=None)
    ap.add_argument("--callers", default=None)
    ap.add_argument("--airo-config", default=None)
    ap.add_argument("--env-file", default=None)
    ap.add_argument("--eci-dir", default=None)
    ap.add_argument("--max-concurrent", type=int, default=None)
    ap.add_argument("--results-bucket", default=None)
    ap.add_argument(
        "--runtime-cost-cap-multiplier",
        type=float,
        default=None,
        help="Cancel remaining work in a running job if actual spend exceeds max(estimated_cost_usd, auto_approve_usd) * multiplier (default 1.5; <=0 disables)",
    )
    ap.add_argument(
        "--auto-approve-usd",
        type=float,
        default=None,
        help="Internal: caller auto_approve_usd floor for runtime cost cap (defaults to caller policy or 50.0)",
    )
    ap.add_argument("--poll-interval", type=float, default=DEFAULT_POLL_INTERVAL_SEC)
    ap.add_argument("--once", action="store_true", help="Claim and finish available work once, then exit")
    ap.add_argument("--run-job", default=None, help="Internal: execute a single claimed job_id inside this subprocess")
    args = ap.parse_args(argv)

    cfg = load_service_config(args.config)
    jobs_dir = Path(args.jobs_dir or os.environ.get("FRI_FORECAST_JOBS_DIR") or cfg.get("jobs_dir") or DEFAULT_JOBS_DIR)
    db_path = Path(args.db or os.environ.get("FRI_FORECAST_DB") or cfg.get("db") or (jobs_dir / "queue.db"))
    callers_path = Path(args.callers or os.environ.get("FRI_FORECAST_CALLERS") or cfg.get("callers") or DEFAULT_CALLERS_PATH)
    airo_cfg = args.airo_config or os.environ.get("FRI_FORECAST_AIRO_CONFIG") or cfg.get("airo_config") or str(DEFAULT_AIRO_CONFIG)
    env_file = args.env_file or os.environ.get("FRI_FORECAST_ENV_FILE") or cfg.get("env_file")
    eci_dir = args.eci_dir or os.environ.get("FRI_FORECAST_ECI_DIR") or cfg.get("eci_dir")
    results_bucket = args.results_bucket or os.environ.get("FRI_FORECAST_RESULTS_BUCKET") or cfg.get("results_bucket")
    max_concurrent = args.max_concurrent or int(
        os.environ.get("FRI_FORECAST_MAX_CONCURRENT") or cfg.get("max_concurrent_jobs") or DEFAULT_MAX_CONCURRENT_JOBS
    )
    raw_cap_mult = (
        args.runtime_cost_cap_multiplier
        if args.runtime_cost_cap_multiplier is not None
        else (
            os.environ.get("FRI_FORECAST_RUNTIME_COST_CAP_MULTIPLIER")
            if os.environ.get("FRI_FORECAST_RUNTIME_COST_CAP_MULTIPLIER") not in (None, "")
            else cfg.get("runtime_cost_cap_multiplier", DEFAULT_RUNTIME_COST_CAP_MULTIPLIER)
        )
    )
    runtime_cost_cap_multiplier = float(raw_cap_mult) if raw_cap_mult is not None else DEFAULT_RUNTIME_COST_CAP_MULTIPLIER

    store = JobStore(db_path)

    if args.run_job:
        _sanitize_process_environ()
        cancel_ev = threading.Event()

        def _on_term(_signum, _frame):
            cancel_ev.set()

        signal.signal(signal.SIGTERM, _on_term)
        signal.signal(signal.SIGINT, _on_term)
        run_callers: CallerRegistry | None = None
        if args.auto_approve_usd is None and callers_path.is_file():
            try:
                run_callers = CallerRegistry(callers_path)
            except (AuthError, OSError, ValueError):
                run_callers = None
        status = execute_job(
            args.run_job,
            store=store,
            jobs_dir=jobs_dir,
            airo_config=airo_cfg,
            env_file=env_file,
            eci_dir=eci_dir,
            results_bucket=results_bucket,
            cancel_event=cancel_ev,
            runtime_cost_cap_multiplier=runtime_cost_cap_multiplier,
            auto_approve_usd=args.auto_approve_usd,
            callers=run_callers,
        )
        return 0 if status in ("succeeded", "partial", "canceled") else 1

    worker = ForecastWorker(
        store=store,
        jobs_dir=jobs_dir,
        callers=CallerRegistry(callers_path),
        max_concurrent_jobs=max_concurrent,
        airo_config=airo_cfg,
        env_file=env_file,
        eci_dir=eci_dir,
        results_bucket=results_bucket,
        poll_interval_sec=args.poll_interval,
        runtime_cost_cap_multiplier=runtime_cost_cap_multiplier,
    )

    def _stop(_signum, _frame):
        worker._stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    worker.run_forever(once=args.once)
    return 0


if __name__ == "__main__":
    sys.exit(main())
