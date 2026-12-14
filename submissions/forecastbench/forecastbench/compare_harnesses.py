#!/usr/bin/env python3
"""Compare ForecastBench harnesses (Arm A one-at-a-time vs. Arm B in-environment).

Consumes Arm A and Arm B member directories (or `results.jsonl` / submission JSON
files) plus manifests, workspace telemetry, and pi traces, and produces:

  1. Day-0 forecast agreement:
     mean |delta p|, median |delta p|, RMSE, signed bias, Pearson r, Spearman r,
     share differing by >5pp / >10pp / >20pp, extremeness (mean p*(1-p)),
     per-source breakdown, and top tail disagreements.
  2. Effort scaling (per-question & total):
     Exa calls/q (web_search + read_page, plus share with 0 searches), input /
     cached / output / reasoning tokens/q, turns/q, run_python & file tool calls,
     and wall-clock time.
  3. Cost & operational summary:
     LLM + research USD, cost/q, cost ratio (Arm A / Arm B), savings %, coverage
     vs. ForecastBench's 95% market/dataset rule, compactions, refusals, errors,
     and validator pass rates.
  4. Rolling Day+7 / Day+30 / Day+90 / All-Resolved accuracy scoring:
     stratified paired question-clustered bootstrap Brier score differences
     (Delta B = B_arm_b - B_arm_a; negative = Arm B better) with ForecastBench's
     50% market / 50% dataset weighting, 95% CI, one-sided 95% non-inferiority
     upper bound, and two-sided bootstrap p-value against `forecastbench-datasets`
     resolution files.

Uses Python standard library only (zero numpy/scipy dependency).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import math
from pathlib import Path
import random
import statistics
import sys
from typing import Any, Mapping, Sequence

MARKET_SOURCES = frozenset({"kalshi", "manifold", "metaculus", "polymarket", "infer"})
DATASET_SOURCES = frozenset({"acled", "dbnomics", "fred", "serpapi", "wikipedia", "yfinance"})
DEFAULT_ROLLING_WINDOWS = (7, 30, 90)
DEFAULT_N_BOOT = 5000
DEFAULT_SEED = 42
DEFAULT_NI_MARGIN = 0.008
DEFAULT_TOP_TAIL = 15


@dataclass
class ArmData:
    label: str
    source_path: str
    forecasts: dict[tuple[str, str, str], float]
    questions: dict[tuple[str, str], dict[str, Any]]
    manifest: dict[str, Any]
    effort: dict[str, Any]
    cost: dict[str, Any]
    ops: dict[str, Any]
    coverage: dict[str, Any]
    forecast_due_date: str | None = None


@dataclass(frozen=True)
class ResolutionRecord:
    source: str
    question_id: str
    resolution_date: str  # "final" for market, ISO YYYY-MM-DD for dataset
    resolved_to: float    # 0.0 or 1.0
    kind: str             # "market" or "dataset"
    resolved_date: str | None  # ISO YYYY-MM-DD when resolved (for rolling Day+k filtering)


# ── Helpers: parsing timestamps, kinds, ranks, correlations ──────────────────

def _is_market_source(source: str, resolution_date: Any = None) -> bool:
    if source in MARKET_SOURCES:
        return True
    if source in DATASET_SOURCES:
        return False
    if isinstance(resolution_date, (list, tuple)):
        return len(resolution_date) == 0 or all(d in (None, "", "N/A", "final") for d in resolution_date)
    return resolution_date in (None, "", "N/A", "final")


def _norm_rdate(source: str, rdate: Any) -> str:
    if _is_market_source(source, rdate):
        return "final"
    if rdate in (None, "", "N/A", "final"):
        return "final"
    return str(rdate)


def _is_resolved_question(q: Mapping[str, Any]) -> bool:
    """Match `fri_forecaster.eligibility.is_resolved`."""
    return q.get("resolved") is True or q.get("status") == "resolved"


def _expected_dates_for_qset_question(q: Mapping[str, Any]) -> list[str]:
    src = str(q["source"])
    raw_rd = q.get("resolution_dates")
    if _is_market_source(src, raw_rd):
        return ["final"]
    if isinstance(raw_rd, list):
        return [str(d) for d in raw_rd if d not in (None, "", "N/A")]
    if raw_rd not in (None, "", "N/A"):
        return [str(raw_rd)]
    return []


def _valid_prob_count(probs: Any) -> int:
    if not isinstance(probs, Mapping):
        return 0
    return sum(
        1 for v in probs.values()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    )


def _parse_iso_dt(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _extract_iso_date(raw: Any) -> str | None:
    if not isinstance(raw, str) or len(raw.strip()) < 10:
        return None
    cand = raw.strip()[:10]
    try:
        date.fromisoformat(cand)
        return cand
    except ValueError:
        return None


def _pearson_r(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    n = len(xs)
    if n < 2:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0.0 or syy <= 0.0:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    r = sxy / math.sqrt(sxx * syy)
    return max(-1.0, min(1.0, r))


def _average_ranks(values: Sequence[float]) -> list[float]:
    n = len(values)
    order = sorted(range(n), key=lambda i: values[i])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        v = values[order[i]]
        while j + 1 < n and values[order[j + 1]] == v:
            j += 1
        avg_rank = 0.5 * (i + j) + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg_rank
        i = j + 1
    return ranks


def _spearman_r(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) < 2:
        return None
    return _pearson_r(_average_ranks(xs), _average_ranks(ys))


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile matching numpy.percentile defaults."""
    n = len(sorted_vals)
    if n == 0:
        return float("nan")
    if n == 1:
        return float(sorted_vals[0])
    pos = (pct / 100.0) * (n - 1)
    lo = int(math.floor(pos))
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _safe_ratio(num: float | None, den: float | None) -> float | None:
    if num is None or den is None or den == 0:
        return None
    return round(float(num) / float(den), 4)


# ── Loading arms (results.jsonl, manifests, telemetry, events.jsonl) ─────────

def _read_events_metrics(events_path: Path) -> dict[str, Any]:
    """Parse a single `events.jsonl` trace for Exa calls, tool calls, and reasoning tokens."""
    out: dict[str, Any] = {
        "web_search_calls": 0,
        "read_page_calls": 0,
        "run_python_calls": 0,
        "file_tool_calls": 0,
        "reasoning_tokens": 0,
        "reasoning_tokens_reported": False,
        "research_cost_usd": 0.0,
    }
    if not events_path.is_file():
        return out
    file_tools = frozenset({"read", "write", "edit", "ls", "grep"})
    with events_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            et = ev.get("type")
            if et == "tool_execution_start":
                tn = str(ev.get("toolName") or "")
                if tn == "web_search":
                    out["web_search_calls"] += 1
                elif tn == "read_page":
                    out["read_page_calls"] += 1
                elif tn == "run_python":
                    out["run_python_calls"] += 1
                elif tn in file_tools:
                    out["file_tool_calls"] += 1
            elif et == "tool_execution_end":
                tn = str(ev.get("toolName") or "")
                if tn in ("web_search", "read_page"):
                    details = ((ev.get("result") or {}).get("details")) if isinstance(ev.get("result"), dict) else None
                    if isinstance(details, dict):
                        c = details.get("cost_usd")
                        if c is None and isinstance(details.get("costDollars"), dict):
                            c = details["costDollars"].get("total")
                        if isinstance(c, (int, float)) and not isinstance(c, bool):
                            out["research_cost_usd"] += float(c)
            elif et == "message_end":
                msg = ev.get("message") or {}
                if msg.get("role") == "assistant":
                    u = msg.get("usage") or {}
                    for rkey in ("reasoning", "reasoning_tokens", "reasoningTokens", "thinking", "thinkingTokens"):
                        val = u.get(rkey)
                        if isinstance(val, (int, float)) and not isinstance(val, bool):
                            out["reasoning_tokens"] += int(val)
                            out["reasoning_tokens_reported"] = True
                            break
    return out


def _read_results_jsonl(path: Path) -> tuple[list[dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    """Read results.jsonl returning `(all_rows, latest_by_key)`.

    `all_rows` preserves every attempt (including retries/failures) for effort,
    cost, and error accounting; `latest_by_key` keeps the most-complete attempt
    per `(source, id)` for forecasts and coverage.
    """
    all_rows: list[dict[str, Any]] = []
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not isinstance(r, dict) or "source" not in r or "id" not in r:
                continue
            all_rows.append(r)
            k = (str(r["source"]), str(r["id"]))
            if k not in latest or _valid_prob_count(r.get("probabilities")) >= _valid_prob_count(latest[k].get("probabilities")):
                latest[k] = r
    return all_rows, latest


def _load_question_set_meta(qset_path: Path | None) -> dict[str, Any] | None:
    if qset_path is None or not qset_path.is_file():
        return None
    try:
        return json.loads(qset_path.read_text(encoding="utf-8"))
    except ValueError:
        return None


def _question_is_complete_for_qset(qinfo: Mapping[str, Any], q: Mapping[str, Any]) -> bool:
    src = str(q["source"])
    exp_dates = {_norm_rdate(src, d) for d in _expected_dates_for_qset_question(q)}
    if not exp_dates:
        return False
    ans_dates = qinfo.get("answered_dates")
    if ans_dates is not None:
        return exp_dates <= set(ans_dates)
    return bool(qinfo.get("complete"))


def _compute_coverage(
    questions: Mapping[tuple[str, str], dict[str, Any]],
    qset: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if qset and isinstance(qset.get("questions"), list):
        open_qs = [
            q for q in qset["questions"]
            if isinstance(q, Mapping) and not isinstance(q.get("id"), list) and not _is_resolved_question(q)
        ]
        mkt_expected = [q for q in open_qs if _is_market_source(str(q["source"]), q.get("resolution_dates"))]
        ds_expected = [q for q in open_qs if not _is_market_source(str(q["source"]), q.get("resolution_dates"))]
        mkt_complete = sum(
            1 for q in mkt_expected
            if (qinfo := questions.get((str(q["source"]), str(q["id"])))) is not None
            and _question_is_complete_for_qset(qinfo, q)
        )
        ds_complete = sum(
            1 for q in ds_expected
            if (qinfo := questions.get((str(q["source"]), str(q["id"])))) is not None
            and _question_is_complete_for_qset(qinfo, q)
        )
        cells_expected = sum(len(_expected_dates_for_qset_question(q)) for q in open_qs)
        cells_answered = 0
        for q in open_qs:
            qinfo = questions.get((str(q["source"]), str(q["id"])))
            if qinfo is None:
                continue
            exp_dates = {_norm_rdate(str(q["source"]), d) for d in _expected_dates_for_qset_question(q)}
            ans_dates = qinfo.get("answered_dates")
            if ans_dates is not None:
                cells_answered += len(exp_dates & set(ans_dates))
            else:
                cells_answered += min(len(exp_dates), int(qinfo.get("n_answered") or 0))
    else:
        mkt_expected = [q for q in questions.values() if q["kind"] == "market"]
        ds_expected = [q for q in questions.values() if q["kind"] == "dataset"]
        mkt_complete = sum(1 for q in mkt_expected if q.get("complete"))
        ds_complete = sum(1 for q in ds_expected if q.get("complete"))
        cells_expected = sum(len(q.get("wanted") or ()) for q in questions.values())
        cells_answered = sum(int(q.get("n_answered") or 0) for q in questions.values())
    mkt_tot = len(mkt_expected)
    ds_tot = len(ds_expected)
    mkt_rate = (mkt_complete / mkt_tot) if mkt_tot else None
    ds_rate = (ds_complete / ds_tot) if ds_tot else None
    meets_95 = (
        (mkt_rate is None or mkt_rate >= 0.95)
        and (ds_rate is None or ds_rate >= 0.95)
        and (mkt_tot + ds_tot > 0)
    )
    return {
        "market_complete": mkt_complete,
        "market_total": mkt_tot,
        "market_rate": round(mkt_rate, 4) if mkt_rate is not None else None,
        "dataset_complete": ds_complete,
        "dataset_total": ds_tot,
        "dataset_rate": round(ds_rate, 4) if ds_rate is not None else None,
        "cells_answered": cells_answered,
        "cells_expected": cells_expected,
        "cell_rate": round(cells_answered / cells_expected, 4) if cells_expected else None,
        "meets_95_rule": meets_95,
    }


def load_arm(
    path: str | Path,
    *,
    label: str | None = None,
    question_set: Mapping[str, Any] | None = None,
) -> ArmData:
    """Load an arm from a member directory, `results.jsonl`, or ForecastBench submission JSON."""
    p = Path(path).resolve()
    if not p.exists():
        raise FileNotFoundError(f"arm path does not exist: {p}")

    arm_label = label or p.name
    member_dir: Path | None = None
    results_path: Path | None = None
    submission_path: Path | None = None

    if p.is_dir():
        member_dir = p
        if (p / "results.jsonl").is_file():
            results_path = p / "results.jsonl"
        else:
            raise FileNotFoundError(f"no results.jsonl in member directory: {p}")
    elif p.suffix == ".jsonl":
        results_path = p
        member_dir = p.parent
    elif p.suffix == ".json":
        submission_path = p
        member_dir = p.parent
    else:
        raise ValueError(f"unsupported arm path (expected directory, .jsonl, or .json): {p}")

    manifest: dict[str, Any] = {}
    if member_dir and (member_dir / "manifest.json").is_file():
        try:
            manifest = json.loads((member_dir / "manifest.json").read_text(encoding="utf-8"))
        except ValueError:
            manifest = {}

    qset = question_set
    if qset is None and member_dir is not None:
        for cand in (
            member_dir / "sampled_question_set.json",
            member_dir.parent.parent / "question_set.json",
            member_dir.parent / "question_set.json",
        ):
            loaded = _load_question_set_meta(cand)
            if loaded is not None:
                qset = loaded
                break

    due_date = str(qset.get("forecast_due_date")) if isinstance(qset, Mapping) and qset.get("forecast_due_date") else None
    if due_date is None and isinstance(manifest.get("question_set"), str) and len(manifest["question_set"]) >= 10:
        due_date = _extract_iso_date(manifest["question_set"][:10])

    forecasts: dict[tuple[str, str, str], float] = {}
    questions: dict[tuple[str, str], dict[str, Any]] = {}
    qset_expected: dict[tuple[str, str], list[str]] = {}
    if qset and isinstance(qset.get("questions"), list):
        for q in qset["questions"]:
            if not isinstance(q, Mapping) or isinstance(q.get("id"), list) or _is_resolved_question(q):
                continue
            qset_expected[(str(q["source"]), str(q["id"]))] = _expected_dates_for_qset_question(q)

    if submission_path is not None:
        sub = json.loads(submission_path.read_text(encoding="utf-8"))
        if due_date is None and isinstance(sub.get("question_set"), str):
            due_date = _extract_iso_date(sub["question_set"][:10])
        by_q: dict[tuple[str, str], dict[str, float]] = {}
        for row in sub.get("forecasts") or []:
            src = str(row["source"])
            qid = str(row["id"])
            rdate = _norm_rdate(src, row.get("resolution_date"))
            val = row.get("forecast")
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                forecasts[(src, qid, rdate)] = float(val)
                by_q.setdefault((src, qid), {})[rdate] = float(val)
        for (src, qid), pmap in by_q.items():
            expected_dates = qset_expected.get((src, qid))
            if expected_dates is not None:
                wanted = expected_dates
                wanted_norm = {_norm_rdate(src, d) for d in wanted}
                is_complete = bool(wanted_norm) and wanted_norm <= set(pmap.keys())
                kind = "market" if _is_market_source(src, wanted) else "dataset"
            else:
                wanted = sorted(pmap)
                is_complete = bool(pmap)
                kind = "market" if _is_market_source(src, next(iter(pmap), None)) else "dataset"
            questions[(src, qid)] = {
                "source": src,
                "id": qid,
                "kind": kind,
                "wanted": wanted,
                "answered_dates": sorted(pmap),
                "n_answered": len(pmap),
                "complete": is_complete,
            }
        cov = _compute_coverage(questions, qset)
        return ArmData(
            label=arm_label,
            source_path=str(p),
            forecasts=forecasts,
            questions=questions,
            manifest=manifest,
            effort={"n_questions": len(questions)},
            cost={},
            ops={},
            coverage=cov,
            forecast_due_date=due_date,
        )

    assert results_path is not None
    all_rows, latest_by_key = _read_results_jsonl(results_path)
    for r in latest_by_key.values():
        src = str(r["source"])
        qid = str(r["id"])
        wanted = [str(d) for d in (r.get("wanted") or ())]
        if not wanted and (src, qid) in qset_expected:
            wanted = list(qset_expected[(src, qid)])
        probs = r.get("probabilities") or {}
        kind = "market" if _is_market_source(src, wanted if wanted else None) else "dataset"
        valid_dates: set[str] = set()
        if isinstance(probs, Mapping):
            for d, v in probs.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                    rd = _norm_rdate(src, d)
                    forecasts[(src, qid, rd)] = float(v)
                    valid_dates.add(rd)
        wanted_norm = {_norm_rdate(src, d) for d in wanted}
        is_complete = bool(wanted_norm) and wanted_norm <= valid_dates
        questions[(src, qid)] = {
            "source": src,
            "id": qid,
            "kind": kind,
            "wanted": wanted,
            "answered_dates": sorted(valid_dates),
            "n_answered": len(valid_dates),
            "complete": is_complete,
        }

    # Load workspace_telemetry.json (or chunks/*/telemetry.json) if this is a workspace arm.
    ws_tel: dict[str, Any] | None = None
    if member_dir is not None:
        wt_path = member_dir / "workspace_telemetry.json"
        if wt_path.is_file():
            try:
                ws_tel = json.loads(wt_path.read_text(encoding="utf-8"))
            except ValueError:
                ws_tel = None
        elif (member_dir / "chunks").is_dir():
            chunk_tels = []
            for tp in sorted((member_dir / "chunks").glob("*/telemetry.json")):
                try:
                    chunk_tels.append(json.loads(tp.read_text(encoding="utf-8")))
                except ValueError:
                    continue
            if chunk_tels:
                reasoning_vals = [t["reasoning_tokens"] for t in chunk_tels if t.get("reasoning_tokens") is not None]
                first_try_vals = [t["validate_first_try_ok"] for t in chunk_tels if t.get("validate_first_try_ok") is not None]
                starts = [dt for t in chunk_tels if (dt := _parse_iso_dt(t.get("started_at"))) is not None]
                ends = [dt for t in chunk_tels if (dt := _parse_iso_dt(t.get("completed_at"))) is not None]
                span = (max(ends) - min(starts)).total_seconds() if starts and ends else sum(float(t.get("wall_clock_sec") or 0) for t in chunk_tels)
                llm_c = round(sum(float(t.get("cost_usd") or 0.0) for t in chunk_tels), 6)
                res_c = round(sum(float(t.get("research_cost_usd") or 0.0) for t in chunk_tels), 6)
                ws_tel = {
                    "harness_mode": "workspace",
                    "n_chunks": len(chunk_tels),
                    "n_questions": sum(int(t.get("n_questions") or 0) for t in chunk_tels),
                    "wall_clock_sec": round(span, 3),
                    "sum_chunk_wall_clock_sec": round(sum(float(t.get("wall_clock_sec") or 0.0) for t in chunk_tels), 3),
                    "turns": sum(int(t.get("turns") or 0) for t in chunk_tels),
                    "input_tokens": sum(int(t.get("input_tokens") or 0) for t in chunk_tels),
                    "cached_tokens": sum(int(t.get("cached_tokens") or 0) for t in chunk_tels),
                    "output_tokens": sum(int(t.get("output_tokens") or 0) for t in chunk_tels),
                    "reasoning_tokens": sum(int(v) for v in reasoning_vals) if reasoning_vals else None,
                    "cost_usd": llm_c,
                    "research_cost_usd": res_c,
                    "total_cost_usd": round(llm_c + res_c, 6),
                    "exa_calls": sum(int(t.get("exa_calls") or 0) for t in chunk_tels),
                    "web_search_calls": sum(int(t.get("web_search_calls") or 0) for t in chunk_tels),
                    "read_page_calls": sum(int(t.get("read_page_calls") or 0) for t in chunk_tels),
                    "research_ok": sum(int(t.get("research_ok") or 0) for t in chunk_tels),
                    "research_failed": sum(int(t.get("research_failed") or 0) for t in chunk_tels),
                    "run_python_calls": sum(int(t.get("run_python_calls") or 0) for t in chunk_tels),
                    "file_tool_calls": sum(int(t.get("file_tool_calls") or 0) for t in chunk_tels),
                    "compactions": sum(int(t.get("compactions") or 0) for t in chunk_tels),
                    "compaction_failures": sum(int(t.get("compaction_failures") or 0) for t in chunk_tels),
                    "refusals": sum(int(t.get("refusals") or 0) for t in chunk_tels),
                    "chunks_validated_ok": sum(1 for t in chunk_tels if t.get("validation_ok")),
                    "validate_first_try_ok": sum(1 for v in first_try_vals if v),
                    "validate_first_try_known": len(first_try_vals),
                    "chunks": chunk_tels,
                }

    n_q = max(1, len(questions))
    if ws_tel is not None:
        q_denom = max(1, int(ws_tel.get("n_questions") or len(questions)))
        n_chunks = int(ws_tel.get("n_chunks") or len(ws_tel.get("chunks") or []) or 1)
        chunks_list = ws_tel.get("chunks") or []
        api_errors = sum(1 for c in chunks_list if c.get("api_error") or c.get("error"))
        ft_known = int(ws_tel.get("validate_first_try_known") or 0)
        ft_ok = int(ws_tel.get("validate_first_try_ok") or 0)
        reasoning_tot = ws_tel.get("reasoning_tokens")
        llm_cost = float(ws_tel.get("cost_usd") or 0.0)
        res_cost = float(ws_tel.get("research_cost_usd") or 0.0)
        tot_cost = float(ws_tel.get("total_cost_usd") if ws_tel.get("total_cost_usd") is not None else llm_cost + res_cost)

        effort = {
            "harness_mode": "workspace",
            "n_questions": len(questions),
            "n_chunks": n_chunks,
            "exa_calls": int(ws_tel.get("exa_calls") or 0),
            "exa_calls_per_q": round(float(ws_tel.get("exa_calls") or 0) / q_denom, 4),
            "web_search_calls": int(ws_tel.get("web_search_calls") or 0),
            "web_search_per_q": round(float(ws_tel.get("web_search_calls") or 0) / q_denom, 4),
            "read_page_calls": int(ws_tel.get("read_page_calls") or 0),
            "read_page_per_q": round(float(ws_tel.get("read_page_calls") or 0) / q_denom, 4),
            "research_ok": int(ws_tel.get("research_ok") or 0),
            "research_failed": int(ws_tel.get("research_failed") or 0),
            "share_zero_search": None,  # Workspace chunks pool searches across questions
            "input_tokens": int(ws_tel.get("input_tokens") or 0),
            "input_tokens_per_q": round(float(ws_tel.get("input_tokens") or 0) / q_denom, 2),
            "cached_tokens": int(ws_tel.get("cached_tokens") or 0),
            "cached_tokens_per_q": round(float(ws_tel.get("cached_tokens") or 0) / q_denom, 2),
            "output_tokens": int(ws_tel.get("output_tokens") or 0),
            "output_tokens_per_q": round(float(ws_tel.get("output_tokens") or 0) / q_denom, 2),
            "reasoning_tokens": int(reasoning_tot) if reasoning_tot is not None else None,
            "reasoning_tokens_per_q": round(float(reasoning_tot) / q_denom, 2) if reasoning_tot is not None else None,
            "turns": int(ws_tel.get("turns") or 0),
            "turns_per_q": round(float(ws_tel.get("turns") or 0) / q_denom, 4),
            "run_python_calls": int(ws_tel.get("run_python_calls") or 0),
            "file_tool_calls": int(ws_tel.get("file_tool_calls") or 0),
            "wall_clock_sec": round(float(ws_tel.get("wall_clock_sec") or 0.0), 3),
            "sum_call_sec": round(float(ws_tel.get("sum_chunk_wall_clock_sec") or ws_tel.get("wall_clock_sec") or 0.0), 3),
            "seconds_per_q": round(float(ws_tel.get("wall_clock_sec") or 0.0) / q_denom, 3),
        }
        cost = {
            "llm_cost_usd": round(llm_cost, 6),
            "research_cost_usd": round(res_cost, 6),
            "total_cost_usd": round(tot_cost, 6),
            "cost_per_question_usd": round(tot_cost / q_denom, 6),
        }
        ops = {
            "n_chunks": n_chunks,
            "compactions": int(ws_tel.get("compactions") or 0),
            "compaction_failures": int(ws_tel.get("compaction_failures") or 0),
            "refusals": int(ws_tel.get("refusals") or 0),
            "api_errors": api_errors,
            "validate_ok_rate": round(float(ws_tel.get("chunks_validated_ok") or 0) / max(1, n_chunks), 4),
            "validate_first_try_rate": round(ft_ok / ft_known, 4) if ft_known > 0 else None,
        }
    else:
        # Per-question Arm A (or workspace results.jsonl without workspace_telemetry.json).
        # Accumulate across ALL rows (including retried/failed attempts) using float sums
        # rounded once at the end so fractional per-question allocations do not truncate to 0.
        in_tok_f = 0.0
        cached_tok_f = 0.0
        out_tok_f = 0.0
        reasoning_tok_f = 0.0
        reasoning_seen = False
        turns_f = 0.0
        llm_cost = 0.0
        res_cost = 0.0
        exa_calls_f = 0.0
        web_calls_f = 0.0
        read_calls_f = 0.0
        res_ok_f = 0.0
        res_fail_f = 0.0
        run_py_f = 0.0
        file_tools_f = 0.0
        compactions_non_chunk = 0
        compaction_failures_non_chunk = 0
        refusals_non_chunk = 0
        api_errors_non_chunk = 0
        chunk_compactions: dict[tuple[str, str], int] = {}
        chunk_compaction_failures: dict[tuple[str, str], int] = {}
        chunk_refusals: dict[tuple[str, str], int] = {}
        chunk_api_errors: set[tuple[str, str]] = set()
        seen_chunk_ids: set[str] = set()
        seen_events_paths: set[Path] = set()
        q_exa_by_key: dict[tuple[str, str], float] = {}
        sum_secs = 0.0
        start_dts: list[datetime] = []
        end_dts: list[datetime] = []

        for r in all_rows:
            u = r.get("usage") or {}
            in_tok_f += float(u.get("input_tokens") or 0.0)
            cached_tok_f += float(u.get("cached_tokens") or 0.0)
            out_tok_f += float(u.get("output_tokens") or 0.0)
            turns_f += float(u.get("turns") or 0.0)
            llm_cost += float(u.get("cost_usd") or 0.0)
            res_cost += float(u.get("research_cost_usd") or 0.0)

            attempt_rel = r.get("attempt") if isinstance(r.get("attempt"), str) else ""
            raw_cid = r.get("chunk_id") or u.get("chunk_id")
            cid = str(raw_cid) if isinstance(raw_cid, str) and raw_cid.strip() else None
            if cid is not None:
                seen_chunk_ids.add(cid)
                ckey = (cid, attempt_rel)
                chunk_compactions[ckey] = max(chunk_compactions.get(ckey, 0), int(u.get("compactions") or 0))
                chunk_compaction_failures[ckey] = max(
                    chunk_compaction_failures.get(ckey, 0), int(u.get("compaction_failures") or 0)
                )
                chunk_refusals[ckey] = max(chunk_refusals.get(ckey, 0), int(u.get("refusals") or 0))
                if u.get("api_error") or u.get("fatal") or r.get("rc") not in (0, None):
                    chunk_api_errors.add(ckey)
            else:
                compactions_non_chunk += int(u.get("compactions") or 0)
                compaction_failures_non_chunk += int(u.get("compaction_failures") or 0)
                refusals_non_chunk += int(u.get("refusals") or 0)
                if u.get("api_error") or u.get("fatal") or r.get("rc") not in (0, None):
                    api_errors_non_chunk += 1

            q_secs = float(u.get("seconds") or 0.0)
            sum_secs += q_secs
            sdt = _parse_iso_dt(r.get("started_at"))
            edt = _parse_iso_dt(r.get("completed_at"))
            if edt is not None:
                end_dts.append(edt)
                if sdt is None and q_secs > 0:
                    sdt = edt - timedelta(seconds=q_secs)
            if sdt is not None:
                start_dts.append(sdt)

            q_reason: float | None = None
            for rkey in ("reasoning_tokens", "thinking_tokens", "reasoning"):
                if isinstance(u.get(rkey), (int, float)) and not isinstance(u.get(rkey), bool):
                    q_reason = float(u[rkey])
                    break

            ev_metrics = None
            ev_already_counted = False
            if member_dir is not None and attempt_rel:
                ev_path = member_dir / attempt_rel / "events.jsonl"
                if ev_path.is_file():
                    if ev_path in seen_events_paths:
                        ev_already_counted = True
                    else:
                        seen_events_paths.add(ev_path)
                        ev_metrics = _read_events_metrics(ev_path)

            q_exa_f = 0.0
            if ev_metrics is not None:
                q_web = float(ev_metrics["web_search_calls"])
                q_read = float(ev_metrics["read_page_calls"])
                q_exa_f = q_web + q_read
                web_calls_f += q_web
                read_calls_f += q_read
                run_py_f += float(ev_metrics["run_python_calls"])
                file_tools_f += float(ev_metrics["file_tool_calls"])
                if not u.get("research_cost_usd"):
                    res_cost += ev_metrics["research_cost_usd"]
                if q_reason is None and ev_metrics["reasoning_tokens_reported"]:
                    q_reason = float(ev_metrics["reasoning_tokens"])
            elif not ev_already_counted:
                q_exa_f = float(r.get("n_evidence") or 0.0)
                if q_exa_f == 0.0 and (u.get("research_ok") or u.get("research_failed")):
                    q_exa_f = float(u.get("research_ok") or 0.0) + float(u.get("research_failed") or 0.0)
                tel = r.get("telemetry") or {}
                if isinstance(tel, Mapping):
                    alloc_web = float(tel.get("allocated_web_search_calls") or 0.0)
                    alloc_read = float(tel.get("allocated_read_page_calls") or 0.0)
                    web_calls_f += alloc_web
                    read_calls_f += alloc_read
                    if q_exa_f == 0.0:
                        if tel.get("allocated_exa_calls"):
                            q_exa_f = float(tel.get("allocated_exa_calls") or 0.0)
                        elif alloc_web > 0.0 or alloc_read > 0.0:
                            q_exa_f = alloc_web + alloc_read

            if q_reason is not None:
                reasoning_tok_f += q_reason
                reasoning_seen = True

            exa_calls_f += q_exa_f
            qkey = (str(r["source"]), str(r["id"]))
            q_exa_by_key[qkey] = q_exa_by_key.get(qkey, 0.0) + q_exa_f
            res_ok_f += float(u.get("research_ok") or 0.0)
            res_fail_f += float(u.get("research_failed") or 0.0)

        in_tok = int(round(in_tok_f))
        cached_tok = int(round(cached_tok_f))
        out_tok = int(round(out_tok_f))
        reasoning_tok = int(round(reasoning_tok_f))
        turns = int(round(turns_f))
        exa_calls = int(round(exa_calls_f))
        web_calls = int(round(web_calls_f))
        read_calls = int(round(read_calls_f))
        res_ok = int(round(res_ok_f))
        res_fail = int(round(res_fail_f))
        run_py = int(round(run_py_f))
        file_tools = int(round(file_tools_f))
        compactions = compactions_non_chunk + sum(chunk_compactions.values())
        compaction_failures = compaction_failures_non_chunk + sum(chunk_compaction_failures.values())
        refusals = refusals_non_chunk + sum(chunk_refusals.values())
        api_errors = api_errors_non_chunk + len(chunk_api_errors)
        zero_search_q = sum(1 for k in questions if q_exa_by_key.get(k, 0.0) <= 0.0)

        wall_clock = (max(end_dts) - min(start_dts)).total_seconds() if start_dts and end_dts else sum_secs
        tot_cost = round(llm_cost + res_cost, 6)
        n_chunks_out = len(seen_chunk_ids) if seen_chunk_ids else None
        effort = {
            "harness_mode": manifest.get("harness_mode") or ("workspace" if seen_chunk_ids else "one-at-a-time"),
            "n_questions": len(questions),
            "n_chunks": n_chunks_out,
            "exa_calls": exa_calls,
            "exa_calls_per_q": round(exa_calls / n_q, 4),
            "web_search_calls": web_calls,
            "web_search_per_q": round(web_calls / n_q, 4),
            "read_page_calls": read_calls,
            "read_page_per_q": round(read_calls / n_q, 4),
            "research_ok": res_ok,
            "research_failed": res_fail,
            "share_zero_search": None if seen_chunk_ids else (round(zero_search_q / n_q, 4) if all_rows else None),
            "input_tokens": in_tok,
            "input_tokens_per_q": round(in_tok / n_q, 2),
            "cached_tokens": cached_tok,
            "cached_tokens_per_q": round(cached_tok / n_q, 2),
            "output_tokens": out_tok,
            "output_tokens_per_q": round(out_tok / n_q, 2),
            "reasoning_tokens": reasoning_tok if reasoning_seen else None,
            "reasoning_tokens_per_q": round(reasoning_tok / n_q, 2) if reasoning_seen else None,
            "turns": turns,
            "turns_per_q": round(turns / n_q, 4),
            "run_python_calls": run_py,
            "file_tool_calls": file_tools,
            "wall_clock_sec": round(wall_clock, 3),
            "sum_call_sec": round(sum_secs, 3),
            "seconds_per_q": round(wall_clock / n_q, 3),
        }
        cost = {
            "llm_cost_usd": round(llm_cost, 6),
            "research_cost_usd": round(res_cost, 6),
            "total_cost_usd": tot_cost,
            "cost_per_question_usd": round(tot_cost / n_q, 6),
        }
        ops = {
            "n_chunks": n_chunks_out,
            "compactions": compactions,
            "compaction_failures": compaction_failures,
            "refusals": refusals,
            "api_errors": api_errors,
            "validate_ok_rate": None,
            "validate_first_try_rate": None,
        }

    cov = _compute_coverage(questions, qset)
    return ArmData(
        label=arm_label,
        source_path=str(p),
        forecasts=forecasts,
        questions=questions,
        manifest=manifest,
        effort=effort,
        cost=cost,
        ops=ops,
        coverage=cov,
        forecast_due_date=due_date,
    )


# ── Day-0 Agreement ──────────────────────────────────────────────────────────

def _agreement_slice(pairs: Sequence[tuple[tuple[str, str, str], float, float]]) -> dict[str, Any]:
    n = len(pairs)
    if n == 0:
        return {"n_cells": 0, "n_questions": 0}
    pa = [a for _, a, _ in pairs]
    pb = [b for _, _, b in pairs]
    diffs = [b - a for a, b in zip(pa, pb)]
    abs_diffs = [abs(d) for d in diffs]
    qkeys = {(k[0], k[1]) for k, _, _ in pairs}
    ext_a = sum(a * (1.0 - a) for a in pa) / n
    ext_b = sum(b * (1.0 - b) for b in pb) / n
    pr = _pearson_r(pa, pb)
    sr = _spearman_r(pa, pb)
    return {
        "n_cells": n,
        "n_questions": len(qkeys),
        "mean_abs_diff": round(sum(abs_diffs) / n, 6),
        "median_abs_diff": round(statistics.median(abs_diffs), 6),
        "max_abs_diff": round(max(abs_diffs), 6),
        "rmse": round(math.sqrt(sum(d * d for d in diffs) / n), 6),
        "signed_bias": round(sum(diffs) / n, 6),
        "pearson_r": round(pr, 6) if pr is not None else None,
        "spearman_r": round(sr, 6) if sr is not None else None,
        "share_within_5pp": round(sum(1 for d in abs_diffs if d <= 0.05) / n, 4),
        "share_within_10pp": round(sum(1 for d in abs_diffs if d <= 0.10) / n, 4),
        "share_gt_5pp": round(sum(1 for d in abs_diffs if d > 0.05) / n, 4),
        "share_gt_10pp": round(sum(1 for d in abs_diffs if d > 0.10) / n, 4),
        "share_gt_20pp": round(sum(1 for d in abs_diffs if d > 0.20) / n, 4),
        "extremeness_a": round(ext_a, 6),
        "extremeness_b": round(ext_b, 6),
        "extremeness_delta": round(ext_b - ext_a, 6),
    }


def compute_day0_agreement(
    arm_a: ArmData,
    arm_b: ArmData,
    *,
    top_tail: int = DEFAULT_TOP_TAIL,
) -> dict[str, Any]:
    """Compute Day-0 paired forecast agreement between Arm A and Arm B."""
    common_keys = sorted(set(arm_a.forecasts) & set(arm_b.forecasts))
    all_pairs = [(k, arm_a.forecasts[k], arm_b.forecasts[k]) for k in common_keys]
    mkt_pairs = [p for p in all_pairs if _is_market_source(p[0][0], p[0][2])]
    ds_pairs = [p for p in all_pairs if not _is_market_source(p[0][0], p[0][2])]

    by_source: dict[str, list[tuple[tuple[str, str, str], float, float]]] = {}
    for p in all_pairs:
        by_source.setdefault(p[0][0], []).append(p)

    tail = sorted(all_pairs, key=lambda item: (-abs(item[2] - item[1]), item[0]))[: max(0, int(top_tail))]
    tail_rows = [
        {
            "source": k[0],
            "id": k[1],
            "kind": "market" if _is_market_source(k[0], k[2]) else "dataset",
            "resolution_date": k[2],
            "p_a": round(a, 6),
            "p_b": round(b, 6),
            "delta_p": round(b - a, 6),
            "abs_delta_p": round(abs(b - a), 6),
        }
        for k, a, b in tail
    ]

    return {
        "overall": _agreement_slice(all_pairs),
        "market": _agreement_slice(mkt_pairs),
        "dataset": _agreement_slice(ds_pairs),
        "by_source": {src: _agreement_slice(rows) for src, rows in sorted(by_source.items())},
        "tail_disagreements": tail_rows,
    }


# ── Effort, Cost, and Ops Comparison ─────────────────────────────────────────

def compute_effort_and_cost(arm_a: ArmData, arm_b: ArmData) -> dict[str, Any]:
    """Summarize effort scaling (Arm B vs Arm A), cost ratio, and operational reliability."""
    ea, eb = arm_a.effort, arm_b.effort
    ca, cb = arm_a.cost, arm_b.cost
    cost_a = ca.get("total_cost_usd")
    cost_b = cb.get("total_cost_usd")
    cost_ratio_a_over_b = _safe_ratio(cost_a, cost_b)
    savings_pct = (
        round((1.0 - (cost_b / cost_a)) * 100.0, 2)
        if isinstance(cost_a, (int, float)) and isinstance(cost_b, (int, float)) and cost_a > 0
        else None
    )
    return {
        "arm_a": {
            "label": arm_a.label,
            "effort": ea,
            "cost": ca,
            "ops": arm_a.ops,
            "coverage": arm_a.coverage,
        },
        "arm_b": {
            "label": arm_b.label,
            "effort": eb,
            "cost": cb,
            "ops": arm_b.ops,
            "coverage": arm_b.coverage,
        },
        "ratios_b_over_a": {
            "exa_calls_per_q": _safe_ratio(eb.get("exa_calls_per_q"), ea.get("exa_calls_per_q")),
            "input_tokens_per_q": _safe_ratio(eb.get("input_tokens_per_q"), ea.get("input_tokens_per_q")),
            "output_tokens_per_q": _safe_ratio(eb.get("output_tokens_per_q"), ea.get("output_tokens_per_q")),
            "reasoning_tokens_per_q": _safe_ratio(eb.get("reasoning_tokens_per_q"), ea.get("reasoning_tokens_per_q")),
            "turns_per_q": _safe_ratio(eb.get("turns_per_q"), ea.get("turns_per_q")),
            "wall_clock_sec": _safe_ratio(eb.get("wall_clock_sec"), ea.get("wall_clock_sec")),
            "cost_per_question_usd": _safe_ratio(cb.get("cost_per_question_usd"), ca.get("cost_per_question_usd")),
        },
        "cost_ratio_a_over_b": cost_ratio_a_over_b,
        "cost_savings_pct": savings_pct,
    }


# ── Resolution loading & Stratified Paired Cluster Bootstrap Brier Scoring ───

def load_resolutions(paths: Sequence[str | Path]) -> tuple[dict[tuple[str, str, str], ResolutionRecord], str | None]:
    """Load resolved outcomes from one or more `forecastbench-datasets` resolution files or dirs."""
    files: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            files.extend(sorted(p.glob("*resolution_set*.json")))
            files.extend(sorted(f for f in p.glob("*.json") if f not in files))
        elif p.is_file():
            files.append(p)
        else:
            raise FileNotFoundError(f"resolution file/dir not found: {raw}")

    records: dict[tuple[str, str, str], ResolutionRecord] = {}
    inferred_due: str | None = None

    for fp in files:
        payload = json.loads(fp.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            if inferred_due is None and payload.get("forecast_due_date"):
                inferred_due = _extract_iso_date(payload["forecast_due_date"])
            rows = payload.get("resolutions") or []
        elif isinstance(payload, list):
            rows = payload
        else:
            continue

        for r in rows:
            if not isinstance(r, dict):
                continue
            qid_raw = r.get("id")
            if isinstance(qid_raw, list) or qid_raw is None or not r.get("source"):
                continue
            if not r.get("resolved"):
                continue
            y = r.get("resolved_to")
            if isinstance(y, bool) or not isinstance(y, (int, float)) or float(y) not in (0.0, 1.0):
                continue

            src = str(r["source"])
            qid = str(qid_raw)
            raw_rdate = r.get("resolution_date")
            market = _is_market_source(src, raw_rdate)
            rkey_date = "final" if market else str(raw_rdate)
            if not market and rkey_date in ("", "None", "N/A"):
                continue

            if market:
                res_day = (
                    _extract_iso_date(r.get("resolved_at"))
                    or _extract_iso_date(r.get("resolution_datetime"))
                    or _extract_iso_date(raw_rdate)
                    or _extract_iso_date(r.get("market_info_close_datetime"))
                )
            else:
                res_day = _extract_iso_date(raw_rdate)

            key = (src, qid, rkey_date)
            existing = records.get(key)
            if existing is not None and existing.resolved_date is not None:
                if res_day is None or existing.resolved_date < res_day:
                    res_day = existing.resolved_date

            rec = ResolutionRecord(
                source=src,
                question_id=qid,
                resolution_date=rkey_date,
                resolved_to=float(y),
                kind="market" if market else "dataset",
                resolved_date=res_day,
            )
            records[key] = rec

    return records, inferred_due


def _validate_n_boot(n_boot: int) -> int:
    if isinstance(n_boot, bool) or not isinstance(n_boot, int) or n_boot < 1:
        raise ValueError(f"n_boot must be an integer >= 1, got {n_boot!r}")
    return n_boot


def _bootstrap_stratum_stats(
    cluster_ba: Sequence[float],
    cluster_bb: Sequence[float],
    n_cells: int,
    *,
    boot_deltas: Sequence[float],
    ni_margin: float,
) -> dict[str, Any]:
    n_cl = len(cluster_ba)
    if n_cl == 0:
        return {"n_clusters": 0, "n_cells": 0}
    sorted_d = sorted(boot_deltas)
    n_b = len(sorted_d)
    if n_b < 1:
        raise ValueError("boot_deltas must contain at least 1 draw when cluster_ba is non-empty")
    mean_a = sum(cluster_ba) / n_cl
    mean_b = sum(cluster_bb) / n_cl
    delta = mean_b - mean_a
    b_mean = sum(sorted_d) / n_b
    se = math.sqrt(sum((x - b_mean) ** 2 for x in sorted_d) / max(1, n_b - 1))
    ci_lo = _percentile(sorted_d, 2.5)
    ci_hi = _percentile(sorted_d, 97.5)
    upper_95 = _percentile(sorted_d, 95.0)
    p_ge = sum(1 for x in sorted_d if x >= 0.0) / n_b
    p_le = sum(1 for x in sorted_d if x <= 0.0) / n_b
    boot_p = min(1.0, 2.0 * min(p_ge, p_le))
    return {
        "n_clusters": n_cl,
        "n_cells": n_cells,
        "brier_a": round(mean_a, 6),
        "brier_b": round(mean_b, 6),
        "delta": round(delta, 6),
        "se": round(se, 6),
        "ci95_lo": round(ci_lo, 6),
        "ci95_hi": round(ci_hi, 6),
        "one_sided_95_upper": round(upper_95, 6),
        "ni_margin": ni_margin,
        "non_inferior": upper_95 <= ni_margin,
        "boot_p": round(boot_p, 6),
    }


def _resample_means(diffs: Sequence[float], n_boot: int, rng: random.Random) -> list[float]:
    n_boot = _validate_n_boot(n_boot)
    n = len(diffs)
    if n == 0:
        return []
    inv_n = 1.0 / n
    randrange = rng.randrange
    d_list = list(diffs)
    out = [0.0] * n_boot
    for b in range(n_boot):
        s = 0.0
        for _ in range(n):
            s += d_list[randrange(n)]
        out[b] = s * inv_n
    return out


def score_paired_bootstrap(
    arm_a: ArmData,
    arm_b: ArmData,
    resolutions: Mapping[tuple[str, str, str], ResolutionRecord],
    *,
    n_boot: int = DEFAULT_N_BOOT,
    seed: int = DEFAULT_SEED,
    ni_margin: float = DEFAULT_NI_MARGIN,
) -> dict[str, Any]:
    """Stratified paired question-clustered bootstrap Brier comparison (50% market / 50% dataset).

    Delta B = B_arm_b - B_arm_a (negative = Arm B more accurate; positive = Arm B worse).
    Each dataset question's resolved horizons are averaged into one question-level
    Brier score before averaging/bootstrapping across questions.
    """
    n_boot = _validate_n_boot(n_boot)
    paired_keys = sorted(set(arm_a.forecasts) & set(arm_b.forecasts) & set(resolutions))
    clusters: dict[tuple[str, str], dict[str, Any]] = {}
    for k in paired_keys:
        rec = resolutions[k]
        pa = arm_a.forecasts[k]
        pb = arm_b.forecasts[k]
        ba = (pa - rec.resolved_to) ** 2
        bb = (pb - rec.resolved_to) ** 2
        ckey = (rec.source, rec.question_id)
        entry = clusters.setdefault(ckey, {"kind": rec.kind, "source": rec.source, "ba": [], "bb": []})
        entry["ba"].append(ba)
        entry["bb"].append(bb)

    mkt_ba: list[float] = []
    mkt_bb: list[float] = []
    mkt_cells = 0
    ds_ba: list[float] = []
    ds_bb: list[float] = []
    ds_cells = 0
    by_src: dict[str, dict[str, Any]] = {}

    for ckey in sorted(clusters):
        c = clusters[ckey]
        q_ba = sum(c["ba"]) / len(c["ba"])
        q_bb = sum(c["bb"]) / len(c["bb"])
        q_cells = len(c["ba"])
        if c["kind"] == "market":
            mkt_ba.append(q_ba)
            mkt_bb.append(q_bb)
            mkt_cells += q_cells
        else:
            ds_ba.append(q_ba)
            ds_bb.append(q_bb)
            ds_cells += q_cells
        sb = by_src.setdefault(c["source"], {"ba": [], "bb": [], "cells": 0})
        sb["ba"].append(q_ba)
        sb["bb"].append(q_bb)
        sb["cells"] += q_cells

    rng = random.Random(int(seed))
    mkt_diffs = [b - a for a, b in zip(mkt_ba, mkt_bb)]
    ds_diffs = [b - a for a, b in zip(ds_ba, ds_bb)]
    boot_mkt = _resample_means(mkt_diffs, n_boot, rng) if mkt_diffs else []
    boot_ds = _resample_means(ds_diffs, n_boot, rng) if ds_diffs else []

    mkt_stats = _bootstrap_stratum_stats(mkt_ba, mkt_bb, mkt_cells, boot_deltas=boot_mkt, ni_margin=ni_margin) if mkt_ba else {"n_clusters": 0, "n_cells": 0}
    ds_stats = _bootstrap_stratum_stats(ds_ba, ds_bb, ds_cells, boot_deltas=boot_ds, ni_margin=ni_margin) if ds_ba else {"n_clusters": 0, "n_cells": 0}

    overall_stats: dict[str, Any]
    if mkt_ba and ds_ba:
        boot_ov = [0.5 * (dm + dd) for dm, dd in zip(boot_mkt, boot_ds)]
        sorted_ov = sorted(boot_ov)
        mean_a_ov = 0.5 * (mkt_stats["brier_a"] + ds_stats["brier_a"])
        mean_b_ov = 0.5 * (mkt_stats["brier_b"] + ds_stats["brier_b"])
        delta_ov = mean_b_ov - mean_a_ov
        b_mean = sum(sorted_ov) / n_boot
        se_ov = math.sqrt(sum((x - b_mean) ** 2 for x in sorted_ov) / max(1, n_boot - 1))
        ci_lo = _percentile(sorted_ov, 2.5)
        ci_hi = _percentile(sorted_ov, 97.5)
        upper_95 = _percentile(sorted_ov, 95.0)
        p_ge = sum(1 for x in sorted_ov if x >= 0.0) / n_boot
        p_le = sum(1 for x in sorted_ov if x <= 0.0) / n_boot
        overall_stats = {
            "weighting": "50_50_market_dataset",
            "n_clusters": len(mkt_ba) + len(ds_ba),
            "n_cells": mkt_cells + ds_cells,
            "brier_a": round(mean_a_ov, 6),
            "brier_b": round(mean_b_ov, 6),
            "delta": round(delta_ov, 6),
            "se": round(se_ov, 6),
            "ci95_lo": round(ci_lo, 6),
            "ci95_hi": round(ci_hi, 6),
            "one_sided_95_upper": round(upper_95, 6),
            "ni_margin": ni_margin,
            "non_inferior": upper_95 <= ni_margin,
            "boot_p": round(min(1.0, 2.0 * min(p_ge, p_le)), 6),
        }
    else:
        overall_stats = {
            "weighting": "50_50_market_dataset",
            "n_clusters": len(mkt_ba) + len(ds_ba),
            "n_cells": mkt_cells + ds_cells,
            "note": "50/50 overall requires >=1 resolved market cluster and >=1 resolved dataset cluster",
        }

    src_stats: dict[str, Any] = {}
    for src, sb in sorted(by_src.items()):
        sdiffs = [b - a for a, b in zip(sb["ba"], sb["bb"])]
        sboot = _resample_means(sdiffs, n_boot, rng)
        src_stats[src] = _bootstrap_stratum_stats(sb["ba"], sb["bb"], sb["cells"], boot_deltas=sboot, ni_margin=ni_margin)

    return {
        "n_boot": n_boot,
        "seed": seed,
        "ni_margin": ni_margin,
        "overall": overall_stats,
        "market": mkt_stats,
        "dataset": ds_stats,
        "by_source": src_stats,
    }


def score_rolling_windows(
    arm_a: ArmData,
    arm_b: ArmData,
    resolutions: Mapping[tuple[str, str, str], ResolutionRecord],
    *,
    forecast_due_date: str | None,
    windows: Sequence[int] = DEFAULT_ROLLING_WINDOWS,
    n_boot: int = DEFAULT_N_BOOT,
    seed: int = DEFAULT_SEED,
    ni_margin: float = DEFAULT_NI_MARGIN,
) -> dict[str, Any]:
    """Compute rolling Day+7 / Day+30 / Day+90 and All-Resolved paired bootstrap Brier tables."""
    n_boot = _validate_n_boot(n_boot)
    out: dict[str, Any] = {
        "forecast_due_date": forecast_due_date,
        "windows": {},
        "all_resolved": score_paired_bootstrap(
            arm_a, arm_b, resolutions, n_boot=n_boot, seed=seed, ni_margin=ni_margin
        ),
    }
    due = date.fromisoformat(forecast_due_date) if forecast_due_date else None
    if due is None:
        return out

    for w_days in windows:
        cutoff = (due + timedelta(days=int(w_days))).isoformat()
        filtered = {
            k: rec
            for k, rec in resolutions.items()
            if rec.resolved_date is not None and rec.resolved_date <= cutoff
        }
        out["windows"][f"day+{int(w_days)}"] = {
            "cutoff_date": cutoff,
            **score_paired_bootstrap(
                arm_a, arm_b, filtered, n_boot=n_boot, seed=seed, ni_margin=ni_margin
            ),
        }
    return out


# ── Report assembly & Markdown formatting ────────────────────────────────────

def compare_arms(
    arm_a: ArmData,
    arm_b: ArmData,
    *,
    resolutions: Mapping[tuple[str, str, str], ResolutionRecord] | None = None,
    resolution_snapshots: Mapping[str, Mapping[tuple[str, str, str], ResolutionRecord]] | None = None,
    forecast_due_date: str | None = None,
    windows: Sequence[int] = DEFAULT_ROLLING_WINDOWS,
    n_boot: int = DEFAULT_N_BOOT,
    seed: int = DEFAULT_SEED,
    ni_margin: float = DEFAULT_NI_MARGIN,
    top_tail: int = DEFAULT_TOP_TAIL,
) -> dict[str, Any]:
    """Run full Day-0, effort/cost/ops, and rolling Brier comparison for one (Arm A, Arm B) pair."""
    n_boot = _validate_n_boot(n_boot)
    due = forecast_due_date or arm_a.forecast_due_date or arm_b.forecast_due_date
    report: dict[str, Any] = {
        "arm_a": arm_a.label,
        "arm_b": arm_b.label,
        "forecast_due_date": due,
        "day0_agreement": compute_day0_agreement(arm_a, arm_b, top_tail=top_tail),
        "effort_and_cost": compute_effort_and_cost(arm_a, arm_b),
    }
    if resolutions is not None:
        report["rolling_brier"] = score_rolling_windows(
            arm_a,
            arm_b,
            resolutions,
            forecast_due_date=due,
            windows=windows,
            n_boot=n_boot,
            seed=seed,
            ni_margin=ni_margin,
        )
    if resolution_snapshots:
        report["snapshot_brier"] = {
            snap_label: score_paired_bootstrap(
                arm_a, arm_b, snap_res, n_boot=n_boot, seed=seed, ni_margin=ni_margin
            )
            for snap_label, snap_res in resolution_snapshots.items()
        }
    return report


def _fmt(val: Any, fmt_str: str = ".4f") -> str:
    if val is None:
        return "n/a"
    if isinstance(val, bool):
        return "yes" if val else "no"
    if isinstance(val, int):
        return f"{val:,}"
    if isinstance(val, float):
        return format(val, fmt_str)
    return str(val)


def _append_brier_rows(lines: list[str], entries: Sequence[tuple[str, Mapping[str, Any]]]) -> None:
    for mlabel, mdata in entries:
        for st in ("overall", "market", "dataset"):
            s = mdata.get(st) or {}
            if "delta" not in s:
                continue
            lines.append(
                f"| `{mlabel}` | {st} | {s['n_clusters']} ({s['n_cells']}) | {s['brier_a']:.5f} | "
                f"{s['brier_b']:.5f} | {s['delta']:+.5f} | [{s['ci95_lo']:+.5f}, {s['ci95_hi']:+.5f}] | "
                f"{s['one_sided_95_upper']:+.5f} | {_fmt(s['non_inferior'])} (≤+{s['ni_margin']:.3f}) | {s['boot_p']:.4f} |"
            )


def render_markdown_report(comparison: Mapping[str, Any]) -> str:
    """Render a concise Markdown summary covering Day-0 agreement, effort/cost, and rolling Brier."""
    a_lbl = comparison["arm_a"]
    b_lbl = comparison["arm_b"]
    d0 = comparison["day0_agreement"]
    ec = comparison["effort_and_cost"]
    ea, eb = ec["arm_a"]["effort"], ec["arm_b"]["effort"]
    ca, cb = ec["arm_a"]["cost"], ec["arm_b"]["cost"]
    oa, ob = ec["arm_a"]["ops"], ec["arm_b"]["ops"]
    cova, covb = ec["arm_a"]["coverage"], ec["arm_b"]["coverage"]
    ratios = ec["ratios_b_over_a"]

    lines: list[str] = [
        f"# Harness Comparison: `{b_lbl}` vs. `{a_lbl}`",
        "",
        f"- **Reference (Arm A):** `{a_lbl}`",
        f"- **Treatment (Arm B):** `{b_lbl}`",
        f"- **Forecast due date:** `{comparison.get('forecast_due_date') or 'unknown'}`",
        "",
        "## 1. Day-0 Forecast Agreement",
        "",
        "| Slice | Cells | Questions | Mean |Δp| | Median |Δp| | Bias (B-A) | Pearson r | Spearman r | >5pp | >10pp | Extremeness A / B |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for sname in ("overall", "market", "dataset"):
        s = d0.get(sname) or {}
        if not s.get("n_cells"):
            continue
        lines.append(
            f"| **{sname}** | {s['n_cells']} | {s['n_questions']} | {_fmt(s['mean_abs_diff'])} | "
            f"{_fmt(s['median_abs_diff'])} | {_fmt(s['signed_bias'], '+.4f')} | {_fmt(s['pearson_r'], '.3f')} | "
            f"{_fmt(s['spearman_r'], '.3f')} | {_fmt(s['share_gt_5pp'] * 100, '.1f')}% | "
            f"{_fmt(s['share_gt_10pp'] * 100, '.1f')}% | {_fmt(s['extremeness_a'], '.3f')} / {_fmt(s['extremeness_b'], '.3f')} |"
        )
    for src, s in sorted((d0.get("by_source") or {}).items()):
        lines.append(
            f"| `{src}` | {s['n_cells']} | {s['n_questions']} | {_fmt(s['mean_abs_diff'])} | "
            f"{_fmt(s['median_abs_diff'])} | {_fmt(s['signed_bias'], '+.4f')} | {_fmt(s['pearson_r'], '.3f')} | "
            f"{_fmt(s['spearman_r'], '.3f')} | {_fmt(s['share_gt_5pp'] * 100, '.1f')}% | "
            f"{_fmt(s['share_gt_10pp'] * 100, '.1f')}% | {_fmt(s['extremeness_a'], '.3f')} / {_fmt(s['extremeness_b'], '.3f')} |"
        )

    tails = d0.get("tail_disagreements") or []
    if tails:
        lines += [
            "",
            "### Largest Tail Disagreements",
            "",
            "| Source | ID | Resolution Date | Arm A | Arm B | Δp (B-A) |",
            "|---|---|---|---:|---:|---:|",
        ]
        for row in tails[:10]:
            lines.append(
                f"| `{row['source']}` | `{row['id']}` | `{row['resolution_date']}` | "
                f"{row['p_a']:.3f} | {row['p_b']:.3f} | {row['delta_p']:+.3f} |"
            )

    lines += [
        "",
        "## 2. Effort Scaling & Cost / Ops Summary",
        "",
        f"| Metric | `{a_lbl}` | `{b_lbl}` | Ratio (B / A) |",
        "|---|---:|---:|---:|",
        f"| Exa calls / q | {_fmt(ea.get('exa_calls_per_q'), '.2f')} | {_fmt(eb.get('exa_calls_per_q'), '.2f')} | {_fmt(ratios.get('exa_calls_per_q'), '.2f')}x |",
        f"| Output tokens / q | {_fmt(ea.get('output_tokens_per_q'), '.1f')} | {_fmt(eb.get('output_tokens_per_q'), '.1f')} | {_fmt(ratios.get('output_tokens_per_q'), '.2f')}x |",
        f"| Reasoning tokens / q | {_fmt(ea.get('reasoning_tokens_per_q'), '.1f')} | {_fmt(eb.get('reasoning_tokens_per_q'), '.1f')} | {_fmt(ratios.get('reasoning_tokens_per_q'), '.2f')}x |",
        f"| Input tokens / q | {_fmt(ea.get('input_tokens_per_q'), '.1f')} | {_fmt(eb.get('input_tokens_per_q'), '.1f')} | {_fmt(ratios.get('input_tokens_per_q'), '.2f')}x |",
        f"| Turns / q | {_fmt(ea.get('turns_per_q'), '.2f')} | {_fmt(eb.get('turns_per_q'), '.2f')} | {_fmt(ratios.get('turns_per_q'), '.2f')}x |",
        f"| Wall-clock (sec) | {_fmt(ea.get('wall_clock_sec'), '.1f')} | {_fmt(eb.get('wall_clock_sec'), '.1f')} | {_fmt(ratios.get('wall_clock_sec'), '.2f')}x |",
        f"| Total cost (USD) | ${_fmt(ca.get('total_cost_usd'), '.2f')} | ${_fmt(cb.get('total_cost_usd'), '.2f')} | A/B={_fmt(ec.get('cost_ratio_a_over_b'), '.2f')}x ({_fmt(ec.get('cost_savings_pct'), '.1f')}% saved) |",
        f"| Cost / question (USD) | ${_fmt(ca.get('cost_per_question_usd'), '.4f')} | ${_fmt(cb.get('cost_per_question_usd'), '.4f')} | {_fmt(ratios.get('cost_per_question_usd'), '.2f')}x |",
        f"| Coverage (market / dataset) | {cova.get('market_complete')}/{cova.get('market_total')} · {cova.get('dataset_complete')}/{cova.get('dataset_total')} | {covb.get('market_complete')}/{covb.get('market_total')} · {covb.get('dataset_complete')}/{covb.get('dataset_total')} | ≥95%: {_fmt(cova.get('meets_95_rule'))} / {_fmt(covb.get('meets_95_rule'))} |",
        f"| Compactions / Refusals / Errors | {oa.get('compactions', 0)} / {oa.get('refusals', 0)} / {oa.get('api_errors', 0)} | {ob.get('compactions', 0)} / {ob.get('refusals', 0)} / {ob.get('api_errors', 0)} | val_ok={_fmt(ob.get('validate_ok_rate'), '.2%')} |",
    ]

    sec_num = 3
    rb = comparison.get("rolling_brier")
    if rb:
        lines += [
            "",
            f"## {sec_num}. Rolling Stratified Paired Cluster-Bootstrap Brier Scores (ΔB = B_B - B_A; negative = Arm B better)",
            "",
            "| Milestone | Stratum | Clusters (Cells) | Brier A | Brier B | ΔB | 95% CI | 1-Sided 95% Upper | Non-Inferior? | p-value |",
            "|---|---|---:|---:|---:|---:|---|---:|---|---:|",
        ]
        entries: list[tuple[str, Mapping[str, Any]]] = list((rb.get("windows") or {}).items())
        entries.append(("all_resolved", rb["all_resolved"]))
        _append_brier_rows(lines, entries)
        sec_num += 1

    sb = comparison.get("snapshot_brier")
    if sb:
        lines += [
            "",
            f"## {sec_num}. Snapshot Stratified Paired Cluster-Bootstrap Brier Scores (ΔB = B_B - B_A; negative = Arm B better)",
            "",
            "| Snapshot | Stratum | Clusters (Cells) | Brier A | Brier B | ΔB | 95% CI | 1-Sided 95% Upper | Non-Inferior? | p-value |",
            "|---|---|---:|---:|---:|---:|---|---:|---|---:|",
        ]
        _append_brier_rows(lines, list(sb.items()))

    return "\n".join(lines) + "\n"


# ── CLI ──────────────────────────────────────────────────────────────────────

def _parse_labeled_path(raw: str) -> tuple[str | None, str]:
    if "=" in raw:
        lbl, path = raw.split("=", 1)
        if lbl.strip() and path.strip():
            return lbl.strip(), path.strip()
    return None, raw


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m forecastbench.compare_harnesses",
        description="Compare Arm A (one-at-a-time) vs. Arm B (in-environment workspace) ForecastBench runs.",
    )
    ap.add_argument("--arm-a", required=True, help="Path (or label=path) to Arm A member dir, results.jsonl, or submission JSON")
    ap.add_argument("--arm-b", action="append", required=True,
                    help="Path (or label=path) to Arm B member dir, results.jsonl, or submission JSON (repeatable for B1 & B2)")
    ap.add_argument("--question-set", default=None, help="Optional question_set.json for exact coverage denominators")
    ap.add_argument("--resolutions", action="append", default=[],
                    help="Optional resolution set JSON file(s) or directory for rolling Day+7/Day+30/Day+90 Brier scoring")
    ap.add_argument("--resolution-snapshot", action="append", default=[],
                    help="Optional named resolution snapshot label=path (repeatable)")
    ap.add_argument("--due-date", default=None, help="Override forecast_due_date (YYYY-MM-DD) for rolling Day+k windows")
    ap.add_argument("--windows", default="7,30,90", help="Comma-separated rolling day cutoffs (default: 7,30,90)")
    ap.add_argument("--n-boot", type=int, default=DEFAULT_N_BOOT, help="Bootstrap draws (default: 5000)")
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED, help="Bootstrap RNG seed (default: 42)")
    ap.add_argument("--ni-margin", type=float, default=DEFAULT_NI_MARGIN, help="Non-inferiority Brier margin (default: 0.008)")
    ap.add_argument("--top-tail", type=int, default=DEFAULT_TOP_TAIL, help="Number of largest tail disagreements to list")
    ap.add_argument("--out-json", default=None, help="Optional path to write full structured JSON report")
    ap.add_argument("--out-md", default=None, help="Optional path to write Markdown report")
    args = ap.parse_args(argv)
    if args.n_boot < 1:
        ap.error("--n-boot must be >= 1")

    qset = _load_question_set_meta(Path(args.question_set)) if args.question_set else None
    a_lbl, a_path = _parse_labeled_path(args.arm_a)
    arm_a = load_arm(a_path, label=a_lbl or "arm-a", question_set=qset)

    resolutions = None
    res_due = None
    if args.resolutions:
        resolutions, res_due = load_resolutions(args.resolutions)

    snapshots: dict[str, dict[tuple[str, str, str], ResolutionRecord]] = {}
    for raw_snap in args.resolution_snapshot:
        slbl, spath = _parse_labeled_path(raw_snap)
        snap_res, s_due = load_resolutions([spath])
        snapshots[slbl or Path(spath).stem] = snap_res
        if res_due is None and s_due is not None:
            res_due = s_due

    windows = tuple(int(x.strip()) for x in args.windows.split(",") if x.strip())
    due_date = args.due_date or res_due or arm_a.forecast_due_date

    comparisons: list[dict[str, Any]] = []
    md_sections: list[str] = []
    for idx, raw_b in enumerate(args.arm_b, start=1):
        b_lbl, b_path = _parse_labeled_path(raw_b)
        arm_b = load_arm(b_path, label=b_lbl or f"arm-b{idx}", question_set=qset)
        comp = compare_arms(
            arm_a,
            arm_b,
            resolutions=resolutions,
            resolution_snapshots=snapshots or None,
            forecast_due_date=due_date,
            windows=windows,
            n_boot=args.n_boot,
            seed=args.seed,
            ni_margin=args.ni_margin,
            top_tail=args.top_tail,
        )
        comparisons.append(comp)
        md_sections.append(render_markdown_report(comp))

    full_md = "\n---\n\n".join(md_sections)
    payload: Any = comparisons[0] if len(comparisons) == 1 else {"arm_a": arm_a.label, "comparisons": comparisons}

    if args.out_json:
        out_j = Path(args.out_json)
        out_j.parent.mkdir(parents=True, exist_ok=True)
        out_j.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    if args.out_md:
        out_m = Path(args.out_md)
        out_m.parent.mkdir(parents=True, exist_ok=True)
        out_m.write_text(full_md, encoding="utf-8")

    sys.stdout.write(full_md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
