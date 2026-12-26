#!/usr/bin/env python3
"""Aggregate per-dashboard cost, usage, run history, schedule, and health into stats.json.

Reads a dashboard runtime root (e.g. /srv/forecast/<dashboard>) read-only and emits a
sanitized JSON document suitable for publishing to R2 at <dashboard>/stats.json (strictly
outside public site manifests). Never includes raw prompts, rationales, secrets, or paths.

Standard library only.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import shutil
import sys
from typing import Any

SCHEMA_VERSION = 1
KNOWN_DASHBOARDS = ("airo", "eeai", "rsi")
WEEKDAYS = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}
BAD_STATUSES = frozenset({"failed", "missed", "interrupted", "expired"})
FORECAST_JOBS = frozenset({"airo", "eeai-weekly", "eeai-composed-weekly", "rsi-weekly"})
MAX_JOB_RUNS = 80
MAX_MONTHLY_ROWS = 24
DASHBOARD_META = {
    "airo": {"acronym": "AIRO", "title": "Automated AI Risk Outlook", "cadence_per_month": 8.67},
    "eeai": {"acronym": "EEAI", "title": "Economic Effects of AI", "cadence_per_month": 4.33},
    "rsi": {"acronym": "RSI", "title": "Recursive Self-Improvement", "cadence_per_month": 4.33},
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _safe_float(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value) if math.isfinite(value) and value >= 0 else 0.0


def _safe_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value) if math.isfinite(value) and value >= 0 else 0


def _round_usd(value: float) -> float:
    return round(float(value), 6)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return rows
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _extract_research_cost(evidence: Any) -> tuple[float, int, int]:
    """Return (search_cost_usd, research_calls, research_errors) from an evidence list."""
    if not isinstance(evidence, list):
        return 0.0, 0, 0
    total = 0.0
    calls = 0
    errors = 0
    for item in evidence:
        if not isinstance(item, dict):
            continue
        calls += 1
        res = item.get("result")
        if item.get("error") or (isinstance(res, dict) and res.get("error")):
            errors += 1
        if isinstance(res, dict):
            c = res.get("cost_usd")
            if c is None and isinstance(res.get("costDollars"), dict):
                c = res["costDollars"].get("total")
            total += _safe_float(c)
    return _round_usd(total), calls, errors


def _usage_seconds(u: dict[str, Any]) -> int:
    secs = _safe_int(u.get("seconds"))
    if secs:
        return secs
    harness = u.get("harness")
    if isinstance(harness, dict):
        return _safe_int(harness.get("seconds"))
    return 0


def _merge_usage(acc: dict[str, Any], u: dict[str, Any]) -> None:
    acc["llm_cost_usd"] = _round_usd(acc["llm_cost_usd"] + _safe_float(u.get("cost_usd")))
    acc["input_tokens"] += _safe_int(u.get("input_tokens"))
    acc["output_tokens"] += _safe_int(u.get("output_tokens"))
    acc["cached_tokens"] += _safe_int(u.get("cached_tokens"))
    acc["turns"] += _safe_int(u.get("turns"))
    acc["unpriced_turns"] += _safe_int(u.get("unpriced_turns"))
    acc["refusals"] += _safe_int(u.get("refusals"))
    acc["seconds"] += _usage_seconds(u)
    if u.get("api_error"):
        err = str(u["api_error"]).strip()[:120]
        if err and err not in acc["errors"]:
            acc["errors"].append(err)


def _empty_model_entry(label: str, model_id: str = "") -> dict[str, Any]:
    return {
        "label": label,
        "model": model_id or label,
        "calls": 0,
        "llm_cost_usd": 0.0,
        "search_cost_usd": 0.0,
        "total_cost_usd": 0.0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_tokens": 0,
        "turns": 0,
        "unpriced_turns": 0,
        "seconds": 0,
        "research_calls": 0,
        "research_errors": 0,
        "refusals": 0,
        "errors": [],
    }


def _finalize_run(
    run_id: str,
    run_date: str,
    models_by_key: dict[str, dict[str, Any]],
    *,
    questions: int = 0,
    instrument: str | None = None,
    conditions: list[str] | None = None,
    search_backend: str | None = None,
) -> dict[str, Any]:
    models = sorted(models_by_key.values(), key=lambda m: (-m["total_cost_usd"], m["label"]))
    for m in models:
        m["total_cost_usd"] = _round_usd(m["llm_cost_usd"] + m["search_cost_usd"])
    models.sort(key=lambda m: (-m["total_cost_usd"], m["label"]))

    llm_cost = _round_usd(sum(m["llm_cost_usd"] for m in models))
    search_cost = _round_usd(sum(m["search_cost_usd"] for m in models))
    total_cost = _round_usd(llm_cost + search_cost)
    max_seconds = max((m["seconds"] for m in models), default=0)

    out: dict[str, Any] = {
        "run_id": run_id,
        "date": run_date,
        "llm_cost_usd": llm_cost,
        "search_cost_usd": search_cost,
        "total_cost_usd": total_cost,
        "input_tokens": sum(m["input_tokens"] for m in models),
        "output_tokens": sum(m["output_tokens"] for m in models),
        "cached_tokens": sum(m["cached_tokens"] for m in models),
        "turns": sum(m["turns"] for m in models),
        "unpriced_turns": sum(m["unpriced_turns"] for m in models),
        "research_calls": sum(m["research_calls"] for m in models),
        "research_errors": sum(m["research_errors"] for m in models),
        "refusals": sum(m["refusals"] for m in models),
        "calls": sum(m["calls"] for m in models),
        "questions": questions,
        "duration_seconds": max_seconds or None,
        "status": "succeeded",
        "models": models,
    }
    if instrument:
        out["instrument"] = instrument
    if conditions:
        out["conditions"] = sorted(set(conditions))
    if search_backend:
        out["search"] = search_backend
    return out


def _date_from_run_id(run_id: str) -> str:
    s = run_id.strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    if len(s) >= 8 and s[:8].isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return ""


def _parse_eeai_runs(results_dir: Path) -> list[dict[str, Any]]:
    if not results_dir.is_dir():
        return []
    candidates: dict[str, Path] = {}
    for p in sorted(results_dir.glob("*.jsonl")):
        candidates[p.stem] = p
    for p in sorted(results_dir.glob("*/answers.jsonl")):
        candidates[p.parent.name] = p

    runs: list[dict[str, Any]] = []
    for run_id, path in sorted(candidates.items()):
        rows = _read_jsonl(path)
        if not rows or any(r.get("synthetic") for r in rows):
            continue
        models: dict[str, dict[str, Any]] = {}
        questions: set[str] = set()
        run_date = ""
        instrument = None
        search_backend = None
        for r in rows:
            if not run_date and isinstance(r.get("run_date"), str):
                run_date = r["run_date"][:10]
            if not instrument and isinstance(r.get("instrument"), str):
                instrument = r["instrument"]
            qid = r.get("question_id")
            if isinstance(qid, str) and qid:
                questions.add(qid)
            call = r.get("call")
            if not isinstance(call, dict):
                continue
            label = str(r.get("label") or r.get("key") or r.get("model") or "unknown")
            model_id = str(r.get("model") or label)
            entry = models.setdefault(label, _empty_model_entry(label, model_id))
            entry["calls"] += 1
            if not search_backend and isinstance(call.get("search"), str):
                search_backend = call["search"]
            usages = call.get("usage")
            if isinstance(usages, dict):
                usages = [usages]
            if isinstance(usages, list) and usages:
                for u in usages:
                    if isinstance(u, dict):
                        _merge_usage(entry, u)
            elif call.get("cost_usd") is not None:
                entry["llm_cost_usd"] = _round_usd(entry["llm_cost_usd"] + _safe_float(call.get("cost_usd")))
            s_cost, s_calls, s_errs = _extract_research_cost(call.get("evidence"))
            entry["search_cost_usd"] = _round_usd(entry["search_cost_usd"] + s_cost)
            entry["research_calls"] += s_calls
            entry["research_errors"] += s_errs
            entry["total_cost_usd"] = _round_usd(entry["llm_cost_usd"] + entry["search_cost_usd"])
        if not models:
            continue
        runs.append(
            _finalize_run(
                run_id,
                run_date or _date_from_run_id(run_id),
                models,
                questions=len(questions),
                instrument=instrument,
                search_backend=search_backend,
            )
        )
    return runs


def _parse_rsi_runs(results_dir: Path) -> list[dict[str, Any]]:
    if not results_dir.is_dir():
        return []
    runs: list[dict[str, Any]] = []
    for folder in sorted(results_dir.iterdir()):
        if not folder.is_dir():
            continue
        plan = _read_json(folder / "plan.json")
        if not isinstance(plan, dict):
            continue
        run_id = folder.name
        run_date = str(plan.get("date") or _date_from_run_id(run_id))[:10]
        search_backend = plan.get("search") if isinstance(plan.get("search"), str) else None
        conditions: list[str] = []
        if isinstance(plan.get("conditions"), list):
            conditions = [str(c) for c in plan["conditions"] if isinstance(c, str)]
        elif isinstance(plan.get("web_access"), str):
            conditions = [plan["web_access"]]

        label_by_key = {}
        for m in plan.get("members") or []:
            if isinstance(m, dict) and m.get("key"):
                label_by_key[str(m["key"])] = str(m.get("label") or m.get("model") or m["key"])

        search_dirs: list[Path] = []
        if isinstance(plan.get("conditions"), list) and plan["conditions"]:
            for cond in plan["conditions"]:
                sub = folder / str(cond)
                if sub.is_dir():
                    search_dirs.append(sub)
        else:
            search_dirs.append(folder)

        models: dict[str, dict[str, Any]] = {}
        questions: set[str] = set()
        skip_names = {"plan.json", "ensemble.json", "prior-ensemble.json", "prior-history.json", "weekly_summary.json"}
        for sdir in search_dirs:
            for f in sorted(sdir.glob("*.json")):
                if f.name in skip_names:
                    continue
                rec = _read_json(f)
                if not isinstance(rec, dict) or "usage" not in rec:
                    continue
                key = f.stem
                model_id = str(rec.get("model") or key)
                label = label_by_key.get(key) or model_id
                entry = models.setdefault(label, _empty_model_entry(label, model_id))
                entry["calls"] += 1
                if isinstance(rec.get("usage"), dict):
                    _merge_usage(entry, rec["usage"])
                s_cost, s_calls, s_errs = _extract_research_cost(rec.get("evidence"))
                entry["search_cost_usd"] = _round_usd(entry["search_cost_usd"] + s_cost)
                entry["research_calls"] += s_calls
                entry["research_errors"] += s_errs
                entry["total_cost_usd"] = _round_usd(entry["llm_cost_usd"] + entry["search_cost_usd"])
                answers = (rec.get("response") or {}).get("answers")
                if isinstance(answers, dict):
                    questions.update(str(q) for q in answers.keys())

        summary_doc = _read_json(folder / "weekly_summary.json")
        if isinstance(summary_doc, dict) and isinstance(summary_doc.get("usage"), dict):
            su = summary_doc["usage"]
            if _safe_float(su.get("cost_usd")) > 0 or _safe_int(su.get("output_tokens")) > 0:
                entry = models.setdefault("Weekly summary", _empty_model_entry("Weekly summary", str(summary_doc.get("model") or "summary")))
                entry["calls"] += 1
                _merge_usage(entry, su)
                entry["total_cost_usd"] = _round_usd(entry["llm_cost_usd"] + entry["search_cost_usd"])

        if not models:
            continue
        runs.append(
            _finalize_run(
                run_id,
                run_date,
                models,
                questions=len(questions),
                conditions=conditions,
                search_backend=search_backend,
            )
        )
    return runs


def _parse_airo_runs(results_dir: Path) -> list[dict[str, Any]]:
    if not results_dir.is_dir():
        return []
    # `runs/` is the canonical superset on forecast-prod; fall back to `conditional_runs_combined/`.
    source_dir = results_dir / "runs"
    if not source_dir.is_dir() or not any(source_dir.glob("*.jsonl")):
        source_dir = results_dir / "conditional_runs_combined"
    if not source_dir.is_dir():
        return []

    runs: list[dict[str, Any]] = []
    for path in sorted(source_dir.glob("*.jsonl")):
        rows = _read_jsonl(path)
        if not rows:
            continue
        run_id = path.stem
        run_date = ""
        models: dict[str, dict[str, Any]] = {}
        questions: set[str] = set()
        conditions: set[str] = set()
        seen_calls: set[str] = set()

        for idx, r in enumerate(rows):
            if not run_date:
                d = r.get("date") or r.get("run_date")
                if isinstance(d, str) and d:
                    run_date = d[:10]
            q = r.get("question_id") or r.get("question")
            if isinstance(q, str) and q:
                questions.add(q)
            cond = r.get("condition")
            if isinstance(cond, str) and cond:
                conditions.add(cond)
            usage = r.get("usage")
            if not isinstance(usage, dict) or not usage:
                continue
            call_id = r.get("call_id")
            if isinstance(call_id, str) and call_id:
                if call_id in seen_calls:
                    continue
                seen_calls.add(call_id)
            label = str(r.get("label") or r.get("model") or "unknown")
            harness = usage.get("harness") if isinstance(usage.get("harness"), dict) else {}
            model_id = str(r.get("model") or harness.get("pi_model") or label)
            entry = models.setdefault(label, _empty_model_entry(label, model_id))
            entry["calls"] += 1
            _merge_usage(entry, usage)
            s_cost, s_calls, s_errs = _extract_research_cost(r.get("evidence"))
            entry["search_cost_usd"] = _round_usd(entry["search_cost_usd"] + s_cost)
            entry["research_calls"] += s_calls
            entry["research_errors"] += s_errs
            entry["total_cost_usd"] = _round_usd(entry["llm_cost_usd"] + entry["search_cost_usd"])

        if not models:
            continue
        runs.append(
            _finalize_run(
                run_id,
                run_date or _date_from_run_id(run_id),
                models,
                questions=len(questions),
                conditions=sorted(conditions),
            )
        )
    return runs


def _load_receipts(runs_dir: Path) -> list[dict[str, Any]]:
    if not runs_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for p in runs_dir.glob("*.json"):
        raw = _read_json(p)
        if not isinstance(raw, dict):
            continue
        started = _parse_iso(raw.get("started"))
        finished = _parse_iso(raw.get("finished"))
        duration = None
        if started and finished and finished >= started:
            duration = round((finished - started).total_seconds(), 1)
        job_val = raw.get("job")
        if isinstance(job_val, dict):
            job_name = str(job_val.get("id") or "")
        else:
            job_name = str(job_val or "")
        items.append(
            {
                "key": str(raw.get("key") or p.stem),
                "job": job_name,
                "kind": str(raw.get("kind") or ("forecast" if job_name in FORECAST_JOBS else "job")),
                "release": str(raw.get("release") or "") or None,
                "status": str(raw.get("status") or "unknown"),
                "started": raw.get("started") if isinstance(raw.get("started"), str) else None,
                "finished": raw.get("finished") if isinstance(raw.get("finished"), str) else None,
                "duration_seconds": duration,
                "stage": str(raw.get("stage") or "")[:80] or None,
                "error": str(raw.get("error") or "")[:80] or None,
                "reason": str(raw.get("reason") or "")[:120] or None,
            }
        )
    items.sort(key=lambda r: r.get("started") or r.get("finished") or r["key"], reverse=True)
    return items


def _next_run_utc(job: dict[str, Any], now: datetime) -> str | None:
    if isinstance(job.get("daily_utc"), str):
        try:
            hh, mm = [int(x) for x in job["daily_utc"].split(":", 1)]
        except ValueError:
            return None
        cand = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand <= now:
            cand += timedelta(days=1)
        return cand.isoformat()
    if isinstance(job.get("weekly_utc"), str):
        parts = job["weekly_utc"].split()
        if len(parts) != 2 or parts[0] not in WEEKDAYS:
            return None
        try:
            hh, mm = [int(x) for x in parts[1].split(":", 1)]
        except ValueError:
            return None
        target_wd = WEEKDAYS[parts[0]]
        delta_days = (target_wd - now.weekday()) % 7
        cand = (now + timedelta(days=delta_days)).replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand <= now:
            cand += timedelta(days=7)
        return cand.isoformat()
    if isinstance(job.get("at"), str):
        dt = _parse_iso(job["at"])
        if dt and dt > now:
            return dt.isoformat()
    return None


def _load_schedule(dashboard: str, root: Path, now: datetime) -> dict[str, Any]:
    enabled = (root / "jobs-enabled").exists()
    jobs_path = root / "current" / "code" / "packages" / "ops" / "jobs.json"
    raw_jobs = _read_json(jobs_path)
    jobs_out: list[dict[str, Any]] = []
    if isinstance(raw_jobs, list):
        for j in raw_jobs:
            if not isinstance(j, dict):
                continue
            owner = j.get("dashboard") or "airo"
            if owner != dashboard:
                continue
            cadence = j.get("weekly_utc") or j.get("daily_utc") or j.get("at") or ""
            jobs_out.append(
                {
                    "id": str(j.get("id") or ""),
                    "kind": str(j.get("kind") or ""),
                    "cadence": str(cadence),
                    "next_run_utc": _next_run_utc(j, now) if enabled else None,
                }
            )
    return {"jobs_enabled": enabled, "jobs": jobs_out}


def _load_release(root: Path) -> dict[str, Any] | None:
    rel = _read_json(root / "current" / "site" / "release.json")
    if not isinstance(rel, dict):
        rel = _read_json(root / "current" / "release.json")
    if not isinstance(rel, dict):
        return None
    return {
        "release": rel.get("release"),
        "commit": rel.get("commit") or rel.get("code_commit"),
        "frontend_commit": rel.get("frontend_commit") or rel.get("publication_commit"),
        "publication": rel.get("publication"),
    }


def _load_storage(root: Path) -> dict[str, Any] | None:
    if not root.exists():
        return None
    try:
        du = shutil.disk_usage(root)
    except OSError:
        return None
    free_gib = round(du.free / (1024 ** 3), 2)
    total_gib = round(du.total / (1024 ** 3), 2)
    used_pct = round((du.used / du.total) * 100.0, 1) if du.total else 0.0
    return {
        "free_gib": free_gib,
        "total_gib": total_gib,
        "used_percent": used_pct,
        "healthy": du.free >= 2 * (1024 ** 3) and used_pct < 90.0,
    }


def _attach_receipts_to_runs(forecast_runs: list[dict[str, Any]], receipts: list[dict[str, Any]]) -> None:
    """Attach matching receipt key, wall duration, and status to forecast runs by date."""
    by_date: dict[str, dict[str, Any]] = {}
    for rec in receipts:
        if rec["job"] not in FORECAST_JOBS and rec["kind"] != "forecast":
            continue
        if rec["status"] == "skipped":
            continue
        d = (rec.get("started") or "")[:10]
        if d and d not in by_date:
            by_date[d] = rec
    for run in forecast_runs:
        rec = by_date.get(run["date"])
        if rec:
            run["receipt_key"] = rec["key"]
            run["status"] = rec["status"]
            if rec.get("duration_seconds") is not None:
                run["duration_seconds"] = rec["duration_seconds"]
            if rec.get("error"):
                run["error"] = rec["error"]


def build_stats(
    dashboard: str,
    root: Path,
    *,
    public_url: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    dashboard = dashboard.strip().lower()
    if dashboard not in KNOWN_DASHBOARDS:
        raise ValueError(f"Unknown dashboard: {dashboard!r}")
    now = now or _utcnow()
    root = Path(root)
    results_dir = root / "state" / "results"

    if dashboard == "eeai":
        forecast_runs = _parse_eeai_runs(results_dir)
    elif dashboard == "rsi":
        forecast_runs = _parse_rsi_runs(results_dir)
    else:
        forecast_runs = _parse_airo_runs(results_dir)

    forecast_runs.sort(key=lambda r: (r.get("date") or "", r.get("run_id") or ""), reverse=True)
    receipts = _load_receipts(root / "runs")
    _attach_receipts_to_runs(forecast_runs, receipts)

    # Monthly spend rollup
    monthly_map: dict[str, dict[str, Any]] = {}
    for run in forecast_runs:
        month = (run.get("date") or "")[:7]
        if len(month) != 7:
            continue
        m = monthly_map.setdefault(
            month,
            {
                "month": month,
                "forecast_runs": 0,
                "llm_cost_usd": 0.0,
                "search_cost_usd": 0.0,
                "total_cost_usd": 0.0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
            },
        )
        m["forecast_runs"] += 1
        m["llm_cost_usd"] = _round_usd(m["llm_cost_usd"] + run["llm_cost_usd"])
        m["search_cost_usd"] = _round_usd(m["search_cost_usd"] + run["search_cost_usd"])
        m["total_cost_usd"] = _round_usd(m["total_cost_usd"] + run["total_cost_usd"])
        m["input_tokens"] += run["input_tokens"]
        m["output_tokens"] += run["output_tokens"]
        m["cached_tokens"] += run["cached_tokens"]
    monthly_spend = sorted(monthly_map.values(), key=lambda x: x["month"], reverse=True)[:MAX_MONTHLY_ROWS]

    cur_month = now.strftime("%Y-%m")
    cutoff_30d = (now - timedelta(days=30)).date().isoformat()
    cutoff_30d_dt = now - timedelta(days=30)

    total_llm = _round_usd(sum(r["llm_cost_usd"] for r in forecast_runs))
    total_search = _round_usd(sum(r["search_cost_usd"] for r in forecast_runs))
    total_cost = _round_usd(total_llm + total_search)
    mtd_cost = _round_usd(sum(r["total_cost_usd"] for r in forecast_runs if (r.get("date") or "").startswith(cur_month)))
    last_30d_cost = _round_usd(sum(r["total_cost_usd"] for r in forecast_runs if (r.get("date") or "") >= cutoff_30d))

    priced_runs = [r for r in forecast_runs if r["total_cost_usd"] > 0]
    last_run_cost = forecast_runs[0]["total_cost_usd"] if forecast_runs else None
    avg_run_cost = _round_usd(sum(r["total_cost_usd"] for r in priced_runs) / len(priced_runs)) if priced_runs else None
    recent_priced = priced_runs[:4]
    recent_avg = (sum(r["total_cost_usd"] for r in recent_priced) / len(recent_priced)) if recent_priced else None
    cadence = DASHBOARD_META[dashboard]["cadence_per_month"]
    projected_monthly = _round_usd(recent_avg * cadence) if recent_avg is not None else None

    recent_failures_30d = 0
    for rec in receipts:
        if rec["status"] not in BAD_STATUSES:
            continue
        ts = _parse_iso(rec.get("finished") or rec.get("started"))
        if ts and ts >= cutoff_30d_dt:
            recent_failures_30d += 1

    # Keep all recent receipts + ensure recent failures are preserved even if many daily jobs ran.
    job_runs = receipts[:MAX_JOB_RUNS]
    seen_keys = {r["key"] for r in job_runs}
    for rec in receipts[MAX_JOB_RUNS:]:
        if rec["status"] in BAD_STATUSES and rec["key"] not in seen_keys:
            job_runs.append(rec)
            seen_keys.add(rec["key"])
            if len(job_runs) >= MAX_JOB_RUNS + 20:
                break

    active_panel = [m["label"] for m in forecast_runs[0]["models"] if m["label"] != "Weekly summary"] if forecast_runs else []

    integrity = None
    if dashboard == "airo":
        li = _read_json(results_dir / "validation" / "latest-integrity.json")
        if isinstance(li, dict):
            integrity = {
                "date": li.get("date"),
                "passed": bool(li.get("passed_integrity_checks")),
                "errors": len(li.get("errors") or []),
                "coherence_warnings": len(li.get("coherence_warnings") or []),
                "debrief_warnings": len(li.get("debrief_warnings") or []),
                "recorded_cost_usd": _safe_float(li.get("recorded_cost_usd")),
            }

    meta = DASHBOARD_META[dashboard]
    return {
        "schema_version": SCHEMA_VERSION,
        "dashboard": dashboard,
        "acronym": meta["acronym"],
        "title": meta["title"],
        "public_url": public_url or f"https://{dashboard}.forecastingresearch.org",
        "generated_utc": now.isoformat(),
        "summary": {
            "total_cost_usd": total_cost,
            "total_llm_cost_usd": total_llm,
            "total_search_cost_usd": total_search,
            "mtd_cost_usd": mtd_cost,
            "last_30d_cost_usd": last_30d_cost,
            "last_run_cost_usd": last_run_cost,
            "avg_run_cost_usd": avg_run_cost,
            "projected_monthly_usd": projected_monthly,
            "total_forecast_runs": len(forecast_runs),
            "total_input_tokens": sum(r["input_tokens"] for r in forecast_runs),
            "total_output_tokens": sum(r["output_tokens"] for r in forecast_runs),
            "total_cached_tokens": sum(r["cached_tokens"] for r in forecast_runs),
            "recent_failures_30d": recent_failures_30d,
            "latest_run_date": forecast_runs[0]["date"] if forecast_runs else None,
            "latest_job_status": receipts[0]["status"] if receipts else None,
            "active_panel": active_panel,
        },
        "schedule": _load_schedule(dashboard, root, now),
        "release": _load_release(root),
        "storage": _load_storage(root),
        "integrity": integrity,
        "monthly_spend": monthly_spend,
        "forecast_runs": forecast_runs,
        "job_runs": job_runs,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", type=Path, help="Dashboard runtime JSON config (e.g. /etc/fri-dashboards/eeai.json)")
    ap.add_argument("--dashboard", choices=KNOWN_DASHBOARDS, help="Dashboard name (overrides config)")
    ap.add_argument("--root", type=Path, help="Dashboard runtime root (overrides config)")
    ap.add_argument("--out", type=Path, help="Write JSON to this file (default: stdout)")
    args = ap.parse_args(argv)

    cfg: dict[str, Any] = {}
    if args.config:
        loaded = _read_json(args.config)
        if not isinstance(loaded, dict):
            ap.error(f"Could not read config JSON: {args.config}")
        cfg = loaded

    dashboard = args.dashboard or cfg.get("dashboard") or "airo"
    root = args.root or (Path(cfg["root"]) if cfg.get("root") else None)
    if root is None:
        ap.error("Provide --root or --config with a 'root' field")
    public_url = cfg.get("public_url") if isinstance(cfg.get("public_url"), str) else None

    stats = build_stats(dashboard, root, public_url=public_url)
    payload = json.dumps(stats, indent=2, sort_keys=False) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        tmp = args.out.with_suffix(args.out.suffix + ".tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(args.out)
    else:
        sys.stdout.write(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
