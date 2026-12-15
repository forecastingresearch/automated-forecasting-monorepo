#!/usr/bin/env python3
"""Forecast-in-Environment (workspace + sandboxed Python) adapter for ForecastBench.

Runs ForecastBench questions through `fri_forecaster.workspace.run` (direct on
`forecast-prod`) or `fri-forecastd` (`mode="workspace"`), preserving exact
Baseline prompt parity with Arm A (`SYSTEM = " "`, verbatim `build_prompt()`
fields, research offered and never required) while delivering questions on disk:

    workspace/
      README.md                  # [read-only] neutral Baseline instructions + schema
      questions.json             # [read-only] verbatim ForecastBench question fields
      validate.py                # [read-only] standalone stdlib validator (anti-boilerplate)
      output/                    # [writable] model deliverables:
        forecasts.csv            #   source,id,resolution_date,probability
        rationales.json          #   {"source::id": {"rationale": "...", "key_sources": [...]}}

Supports:
  - Deterministic stratified pilot sampling (`--sample-market`, `--sample-dataset`, `--sample-seed`)
    plus exporting the exact sampled `question_set.json` so Arm A and Arm B share identical inputs.
  - Chunked workspaces (`--chunk-size 50 --group-by source|kind|none`, Arm B1) and monolithic
    workspaces (`--chunk-size all`, Arm B2).
  - Resumable per-chunk execution via `local` (`fri_forecaster.workspace.run`) or `service`
    (`fri-forecastd` `mode="workspace"`), plus zero-spend `--dry-run` / `--estimate`.
  - Canonical `results.jsonl` + `manifest.json` export compatible with `forecastbench build`,
    plus per-chunk and per-question token, Exa-call, turn, and timestamp telemetry.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import sys
import tarfile
import threading
import time
from typing import Any, Callable, Mapping, Sequence

import forecastbench as fb
from fri_forecaster import baseline, harness, panel, tools as fri_tools, workspace as fri_workspace
from fri_forecaster.keys import load_keys
from fri_forecaster.service.client import ForecastClient, load_client_config
from fri_forecaster.service.schema import estimate_job_cost, validate_job_spec
from fri_forecaster.tool_cli import BACKENDS, DEFAULT_SEARCH, SEARCH_ENV, SEARCH_KEYS, required_search_keys

from . import validate_workspace as validator

WORKSPACE_PROMPT_VERSION = "fb-ws-airo-v1"
WORKSPACE_READONLY = ("README.md", "questions.json", "validate.py")
WORKSPACE_ENSURE_DIRS = ("output",)
DEFAULT_WORKSPACE_MAX_TURNS = 250
DEFAULT_PYTHON_TIMEOUT = 120.0
VALIDATE_SCRIPT_PATH = Path(__file__).resolve().with_name("validate_workspace.py")
_FILE_TOOLS = frozenset({"read", "write", "edit", "ls", "grep"})


def _normalize_block_domains(domains: Sequence[str] | None) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in domains or ():
        for token in str(raw).replace(",", " ").split():
            host = token.strip().lower().rstrip(".")
            if host and host not in seen:
                seen.add(host)
                out.append(host)
    return out


@dataclass(frozen=True)
class WorkspaceChunk:
    chunk_id: str
    group: str
    index: int
    questions: tuple[dict[str, Any], ...]
    n_cells: int


# ── Deterministic stratified sampling & chunking ─────────────────────────────

def _proportional_allocation(counts: Mapping[str, int], total_target: int) -> dict[str, int]:
    """Largest-remainder proportional allocation across named strata, deterministic on ties."""
    total_avail = sum(counts.values())
    if total_target <= 0 or total_avail <= 0:
        return {k: 0 for k in counts}
    target = min(total_target, total_avail)
    raw = {k: (v * target) / total_avail for k, v in counts.items()}
    alloc = {k: min(counts[k], int(math.floor(raw[k]))) for k in counts}
    remainder = target - sum(alloc.values())
    if remainder > 0:
        order = sorted(
            counts.keys(),
            key=lambda k: (-(raw[k] - alloc[k]), -counts[k], k),
        )
        for k in order:
            if remainder <= 0:
                break
            if alloc[k] < counts[k]:
                alloc[k] += 1
                remainder -= 1
    return alloc


def _sample_stratum(qs: Sequence[dict[str, Any]], target: int, rng: random.Random) -> list[dict[str, Any]]:
    by_source: dict[str, list[dict[str, Any]]] = {}
    for q in sorted(qs, key=lambda item: (str(item["source"]), str(item["id"]))):
        by_source.setdefault(str(q["source"]), []).append(q)
    counts = {src: len(items) for src, items in by_source.items()}
    alloc = _proportional_allocation(counts, target)
    picked: list[dict[str, Any]] = []
    for src in sorted(by_source):
        k = alloc[src]
        if k <= 0:
            continue
        items = list(by_source[src])
        if k >= len(items):
            picked.extend(items)
        else:
            picked.extend(rng.sample(items, k))
    picked.sort(key=lambda item: (str(item["source"]), str(item["id"])))
    return picked


def sample_stratified(
    questions: Sequence[dict[str, Any]],
    *,
    n: int | None = None,
    n_market: int | None = None,
    n_dataset: int | None = None,
    seed: int = 42,
) -> list[dict[str, Any]]:
    """Deterministically draw a market/dataset + source-stratified subset of open questions.

    - If `n_market` / `n_dataset` are omitted and `n` is given, splits `n` 50/50
      (with any shortfall on one side filled from the other, matching `sample_of`).
    - Within each stratum (market and dataset), allocates proportionally across
      `source` via largest-remainder allocation and samples with `random.Random(seed)`.
    """
    if n is None and n_market is None and n_dataset is None:
        return list(questions)

    market = [q for q in questions if fb.is_market(q)]
    dataset = [q for q in questions if not fb.is_market(q)]

    if n_market is None and n_dataset is None:
        assert n is not None
        if n < 0:
            raise ValueError(f"sample size n must be >= 0, got {n}")
        want_m = min(n // 2, len(market))
        want_d = min(n - want_m, len(dataset))
        if want_m + want_d < n:
            if len(market) > want_m:
                want_m = min(len(market), n - want_d)
            elif len(dataset) > want_d:
                want_d = min(len(dataset), n - want_m)
    else:
        want_m = len(market) if n_market is None else max(0, min(int(n_market), len(market)))
        want_d = len(dataset) if n_dataset is None else max(0, min(int(n_dataset), len(dataset)))

    rng = random.Random(int(seed))
    picked_m = _sample_stratum(market, want_m, rng)
    picked_d = _sample_stratum(dataset, want_d, rng)
    return picked_m + picked_d


def build_sampled_question_set(
    qset: Mapping[str, Any],
    sampled_questions: Sequence[dict[str, Any]],
    *,
    seed: int | None = None,
    n_market: int | None = None,
    n_dataset: int | None = None,
) -> dict[str, Any]:
    """Wrap sampled questions into a standard ForecastBench question-set payload."""
    out = dict(qset)
    out["questions"] = list(sampled_questions)
    out["pilot_sample"] = {
        "seed": seed,
        "n_questions": len(sampled_questions),
        "n_market": sum(1 for q in sampled_questions if fb.is_market(q)),
        "n_dataset": sum(1 for q in sampled_questions if not fb.is_market(q)),
        "n_cells": sum(len(fb.dates_of(q)) for q in sampled_questions),
        "requested_market": n_market,
        "requested_dataset": n_dataset,
        "source_question_set_sha256": hashlib.sha256(
            json.dumps(dict(qset), sort_keys=True).encode("utf-8")
        ).hexdigest(),
    }
    return out


def parse_chunk_size(raw: str | int | None) -> int | None:
    """Parse `--chunk-size`: `'all'` / None -> monolithic (None); positive int -> chunk cap."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"invalid chunk_size: {raw!r}")
    if isinstance(raw, int):
        if raw <= 0:
            raise ValueError(f"chunk_size must be positive or 'all', got {raw}")
        return raw
    text = str(raw).strip().lower()
    if text in ("all", "monolithic", "none"):
        return None
    try:
        val = int(text)
    except ValueError as exc:
        raise ValueError(f"chunk_size must be a positive integer or 'all', got {raw!r}") from exc
    if val <= 0:
        raise ValueError(f"chunk_size must be positive or 'all', got {raw!r}")
    return val


def _balanced_splits(items: Sequence[dict[str, Any]], max_size: int) -> list[list[dict[str, Any]]]:
    n = len(items)
    if n == 0:
        return []
    k = max(1, math.ceil(n / max_size))
    base, extra = divmod(n, k)
    out: list[list[dict[str, Any]]] = []
    pos = 0
    for i in range(k):
        sz = base + (1 if i < extra else 0)
        out.append(list(items[pos : pos + sz]))
        pos += sz
    return out


def plan_chunks(
    questions: Sequence[dict[str, Any]],
    *,
    chunk_size: str | int | None = 50,
    group_by: str = "source",
) -> list[WorkspaceChunk]:
    """Partition questions into deterministic workspace chunks (Arm B1 chunked or Arm B2 monolithic)."""
    if group_by not in ("source", "kind", "none"):
        raise ValueError(f"group_by must be one of ('source', 'kind', 'none'), got {group_by!r}")
    cap = parse_chunk_size(chunk_size)
    ordered = list(questions)
    if not ordered:
        return []

    if cap is None:
        n_cells = sum(len(fb.dates_of(q)) for q in ordered)
        return [WorkspaceChunk(chunk_id="chunk-01-all", group="all", index=1, questions=tuple(ordered), n_cells=n_cells)]

    groups: list[tuple[str, list[dict[str, Any]]]] = []
    if group_by == "source":
        by_src: dict[str, list[dict[str, Any]]] = {}
        for q in ordered:
            by_src.setdefault(str(q["source"]), []).append(q)
        for src in sorted(by_src):
            groups.append((src, by_src[src]))
    elif group_by == "kind":
        mkt = [q for q in ordered if fb.is_market(q)]
        ds = [q for q in ordered if not fb.is_market(q)]
        if mkt:
            groups.append(("market", mkt))
        if ds:
            groups.append(("dataset", ds))
    else:
        groups.append(("batch", ordered))

    chunks: list[WorkspaceChunk] = []
    seq = 0
    for gname, gitems in groups:
        parts = _balanced_splits(gitems, cap)
        for part_idx, part in enumerate(parts, start=1):
            seq += 1
            suffix = f"-p{part_idx}" if len(parts) > 1 else ""
            cid = f"chunk-{seq:02d}-{fb.slug(gname)}{suffix}"
            n_cells = sum(len(fb.dates_of(q)) for q in part)
            chunks.append(
                WorkspaceChunk(
                    chunk_id=cid,
                    group=gname,
                    index=seq,
                    questions=tuple(part),
                    n_cells=n_cells,
                )
            )
    return chunks


# ── Workspace seeding (exact Baseline + build_prompt parity) ─────────────────

def serialize_question_for_workspace(q: Mapping[str, Any], due: str) -> dict[str, Any]:
    """Serialize one ForecastBench question preserving exact `build_prompt()` fields verbatim."""
    market = fb.is_market(q)
    dates = fb.dates_of(q)
    text = str(q["question"])
    if not market:
        text = text.replace("{forecast_due_date}", due).replace("{resolution_date}", "the resolution date")

    entry: dict[str, Any] = {
        "source": str(q["source"]),
        "id": q["id"],
        "kind": "market" if market else "dataset",
        "rationale_key": f"{q['source']}::{q['id']}",
        "wanted_dates": list(dates),
        "question": text,
    }
    for k in (
        "source_intro",
        "resolution_criteria",
        "market_info_resolution_criteria",
        "background",
        "market_info_close_datetime",
        "url",
    ):
        val = fb._field(q, k)
        if val is not None:
            entry[k] = val
    if fb._field(q, "freeze_datetime_value") is not None:
        entry["freeze_datetime"] = q.get("freeze_datetime")
        entry["freeze_datetime_value"] = q["freeze_datetime_value"]
        if q.get("freeze_datetime_value_explanation") is not None:
            entry["freeze_datetime_value_explanation"] = q.get("freeze_datetime_value_explanation")
    entry["prompt_text"] = fb.build_prompt(q, due)
    return entry


def build_questions_payload(chunk: WorkspaceChunk, qset: Mapping[str, Any]) -> dict[str, Any]:
    """Build the read-only `questions.json` document seeded into a workspace chunk."""
    due = str(qset["forecast_due_date"])
    return {
        "forecast_due_date": due,
        "question_set": str(qset["question_set"]),
        "chunk_id": chunk.chunk_id,
        "group": chunk.group,
        "n_questions": len(chunk.questions),
        "n_cells": chunk.n_cells,
        "questions": [serialize_question_for_workspace(q, due) for q in chunk.questions],
    }


def render_workspace_readme(chunk: WorkspaceChunk, qset: Mapping[str, Any]) -> str:
    """Build the neutral Baseline-faithful `README.md` placed in the workspace."""
    due = str(qset["forecast_due_date"])
    n_mkt = sum(1 for q in chunk.questions if fb.is_market(q))
    n_ds = len(chunk.questions) - n_mkt
    sources = sorted({str(q["source"]) for q in chunk.questions})

    lines = [
        "# ForecastBench Workspace",
        "",
        f"Today is {due}.",
        f"Question set: `{qset['question_set']}` (chunk `{chunk.chunk_id}`)",
        f"Questions in this workspace: **{len(chunk.questions)}** ({n_mkt} market, {n_ds} dataset; "
        f"**{chunk.n_cells}** total forecast cells across sources: {', '.join(f'`{s}`' for s in sources)}).",
        "",
        "## Workspace Files",
        "",
        "- `README.md` *(read-only)* — this file.",
        "- `questions.json` *(read-only)* — all questions to forecast, with verbatim text, resolution "
        "criteria, freeze values, close times, URLs, `wanted_dates`, and `prompt_text`.",
        "- `validate.py` *(read-only)* — standalone validator checking output schema, completeness, "
        "probability bounds `[0.0, 1.0]`, and rationale quality. Run with `run_python(script=\"validate.py\")`.",
        "- `output/` *(writable)* — place your two final output files here.",
        "",
        "You may create working scripts or notes in the workspace and run Python via `run_python` "
        "(networkless sandbox). `web_search` and `read_page` are available for web research.",
        "",
        "## Forecast Definition",
        "",
        "- For each **market** question (`kind == \"market\"`), give one forecast with "
        "`resolution_date` equal to `\"final\"`: the probability the question resolves Yes.",
        "- For each **dataset** question (`kind == \"dataset\"`), give one forecast for EACH date in "
        "`wanted_dates`: the probability the question resolves Yes when evaluated on that date.",
        "- Every probability must be a finite number in `[0.0, 1.0]`.",
        "",
        "## Required Deliverables in `output/`",
        "",
        "### 1. `output/forecasts.csv`",
        "",
        "UTF-8 CSV with exact header:",
        "",
        "```csv",
        "source,id,resolution_date,probability",
        "```",
        "",
        f"Must contain all **{chunk.n_cells}** expected `(source, id, resolution_date)` rows with no "
        "missing, duplicate, or unknown keys.",
        "",
        "### 2. `output/rationales.json`",
        "",
        f"JSON object mapping every question key `\"<source>::<id>\"` (**{len(chunk.questions)}** keys) to:",
        "",
        "```json",
        "{",
        "  \"kalshi::example_id\": {",
        "    \"rationale\": \"Concise rationale explaining your probability estimate.\",",
        "    \"key_sources\": [\"https://...\"]",
        "  }",
        "}",
        "```",
        "",
        "Write a genuine, question-specific rationale for each question (avoid placeholders or "
        "copy-pasted templates). `key_sources` should be a list of URLs or source names you consulted "
        "(may be `[]` if none were used for a question).",
        "",
        "## Validation and Submission",
        "",
        "1. Run `run_python(script=\"validate.py\")` and fix any reported issues until it exits with "
        "`VALIDATION PASSED`.",
        "2. Call `submit_forecast` once when validation passes.",
        "",
    ]
    return "\n".join(lines)


def build_workspace_files(chunk: WorkspaceChunk, qset: Mapping[str, Any]) -> dict[str, str]:
    """Return the read-only seed file mapping for a ForecastBench workspace chunk."""
    q_payload = build_questions_payload(chunk, qset)
    return {
        "README.md": render_workspace_readme(chunk, qset),
        "questions.json": json.dumps(q_payload, indent=2, ensure_ascii=False) + "\n",
        "validate.py": VALIDATE_SCRIPT_PATH.read_text(encoding="utf-8"),
    }


def build_workspace_prompt(chunk: WorkspaceChunk, qset: Mapping[str, Any]) -> str:
    """Neutral Baseline kickoff prompt for one ForecastBench workspace chunk."""
    due = str(qset["forecast_due_date"])
    return (
        f"Today is {due}. Read README.md and questions.json in the workspace, produce "
        f"output/forecasts.csv ({chunk.n_cells} forecast cells across {len(chunk.questions)} questions) "
        "and output/rationales.json, verify them with run_python(script=\"validate.py\"), and then "
        "call submit_forecast once."
    )


def build_service_job_spec(
    chunk: WorkspaceChunk,
    qset: Mapping[str, Any],
    *,
    model: str,
    project: str = "forecastbench",
    search: str = DEFAULT_SEARCH,
    max_turns: int = DEFAULT_WORKSPACE_MAX_TURNS,
    python_timeout_sec: float = DEFAULT_PYTHON_TIMEOUT,
    max_retries: int = 2,
    idempotency_key: str | None = None,
    block_url_patterns: Sequence[str] | None = None,
    block_domains: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build and schema-validate a `fri-forecastd` ForecastJobSpec v1 for one workspace chunk."""
    due = str(qset["forecast_due_date"])
    files = build_workspace_files(chunk, qset)
    ensemble_cfg: dict[str, Any]
    if model.strip().lower() == "rule_b":
        ensemble_cfg = {"rule": "rule_b", "k": panel.PANEL_K, "require_all_keys": False}
    else:
        ensemble_cfg = {"rule": "explicit", "models": [model], "require_all_keys": True}

    raw_spec: dict[str, Any] = {
        "schema_version": "1",
        **({"idempotency_key": idempotency_key} if idempotency_key else {}),
        "project": project,
        "title": f"ForecastBench {due} workspace {chunk.chunk_id} ({len(chunk.questions)}q / {chunk.n_cells} cells)",
        "mode": "workspace",
        "ensemble": ensemble_cfg,
        "research": {
            "backend": search,
            "min_research": 0,
            "block_url_patterns": list(block_url_patterns or ()),
            "block_domains": _normalize_block_domains(block_domains),
        },
        "execution": {
            "batch_mode": "batched",
            "max_turns": int(max_turns),
            "per_call_timeout_sec": None,
            "max_retries": int(max_retries),
        },
        "prompt": build_workspace_prompt(chunk, qset),
        "workspace": {
            "files": files,
            "readonly": list(WORKSPACE_READONLY),
            "ensure_dirs": list(WORKSPACE_ENSURE_DIRS),
            "allow_python": True,
            "python_timeout_sec": float(python_timeout_sec),
            "validate_script": "validate.py",
            "validate_args": ["--json"],
        },
    }
    return validate_job_spec(raw_spec)


# ── Workspace output parsing & telemetry extraction ──────────────────────────

def extract_workspace_outputs(
    workspace_dir: str | Path,
) -> tuple[dict[tuple[str, str], dict[str, float]], dict[str, dict[str, Any]]]:
    """Read `output/forecasts.csv` and `output/rationales.json` from a completed workspace."""
    root = Path(workspace_dir)
    csv_path = root / "output" / "forecasts.csv"
    rat_path = root / "output" / "rationales.json"

    probs_by_q: dict[tuple[str, str], dict[str, float]] = {}
    if csv_path.is_file():
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                src = (row.get("source") or "").strip()
                qid = (row.get("id") or "").strip()
                rdate = (row.get("resolution_date") or "").strip()
                raw_p = (row.get("probability") or "").strip()
                if not src or not qid or not rdate:
                    continue
                try:
                    p = float(raw_p)
                except ValueError:
                    continue
                if math.isfinite(p) and 0.0 <= p <= 1.0:
                    probs_by_q.setdefault((src, qid), {})[rdate] = p

    rationales_by_key: dict[str, dict[str, Any]] = {}
    if rat_path.is_file():
        try:
            raw = json.loads(rat_path.read_text(encoding="utf-8"))
        except ValueError:
            raw = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(v, dict):
                    text = v.get("rationale")
                    ks = v.get("key_sources")
                    rationales_by_key[str(k)] = {
                        "rationale": text.strip() if isinstance(text, str) else None,
                        "key_sources": [str(u) for u in ks] if isinstance(ks, list) else [],
                    }
                elif isinstance(v, str):
                    rationales_by_key[str(k)] = {"rationale": v.strip(), "key_sources": []}

    return probs_by_q, rationales_by_key


def extract_tarball_workspace(
    tar_path: str | Path,
    dest_dir: str | Path,
    *,
    model_key: str | None = None,
) -> tuple[Path, Path | None, Path | None]:
    """Safely extract one model's workspace directory (and optional events.jsonl / evidence.json) from `workspace.tar.gz`."""
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    ws_out = dest / "workspace"
    ws_out.mkdir(parents=True, exist_ok=True)
    events_out: Path | None = None
    evidence_out: Path | None = None

    with tarfile.open(tar_path, "r:gz") as tf:
        members = tf.getmembers()
        ws_keys = sorted({
            norm.split("/", 2)[1]
            for m in members
            for norm in (m.name.lstrip("./"),)
            if norm.startswith("workspaces/") and len(norm.split("/")) >= 3 and norm.split("/")[1]
        })
        chosen_key = model_key if (model_key and model_key in ws_keys) else (ws_keys[0] if ws_keys else None)
        prefix = f"workspaces/{chosen_key}/" if chosen_key else None

        for m in members:
            if not m.isfile() or m.issym() or m.islnk():
                continue
            name = m.name.lstrip("./")
            if name == "events.jsonl":
                src_f = tf.extractfile(m)
                if src_f is not None:
                    events_out = dest / "events.jsonl"
                    events_out.write_bytes(src_f.read())
                continue
            if name == "evidence.json":
                src_f = tf.extractfile(m)
                if src_f is not None:
                    evidence_out = dest / "evidence.json"
                    evidence_out.write_bytes(src_f.read())
                continue
            if prefix and name.startswith(prefix):
                rel = name[len(prefix) :]
                if not rel or rel.startswith("/") or ".." in Path(rel).parts:
                    continue
                target = (ws_out / rel).resolve()
                if ws_out.resolve() not in target.parents and target != ws_out.resolve():
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                src_f = tf.extractfile(m)
                if src_f is not None:
                    target.write_bytes(src_f.read())

    return ws_out, events_out, evidence_out


def extract_trace_telemetry(trace_path: str | Path | None) -> dict[str, Any]:
    """Parse pi `events.jsonl` to extract tool call counts and reasoning tokens."""
    out: dict[str, Any] = {
        "web_search_calls": 0,
        "read_page_calls": 0,
        "run_python_calls": 0,
        "file_tool_calls": 0,
        "submit_forecast_calls": 0,
        "reasoning_tokens": 0,
        "reasoning_tokens_reported": False,
        "tool_counts": {},
    }
    if not trace_path or not os.path.isfile(trace_path):
        return out

    tool_counts: dict[str, int] = {}
    with open(trace_path, encoding="utf-8", errors="replace") as f:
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
            etype = ev.get("type")
            if etype == "tool_execution_start":
                tname = str(ev.get("toolName") or "")
                if tname:
                    tool_counts[tname] = tool_counts.get(tname, 0) + 1
            elif etype == "message_end":
                msg = ev.get("message") or {}
                if msg.get("role") == "assistant":
                    u = msg.get("usage") or {}
                    for rkey in ("reasoning", "reasoning_tokens", "reasoningTokens", "thinking", "thinkingTokens"):
                        val = u.get(rkey)
                        if isinstance(val, (int, float)) and not isinstance(val, bool):
                            out["reasoning_tokens"] += int(val)
                            out["reasoning_tokens_reported"] = True
                            break

    out["tool_counts"] = tool_counts
    out["web_search_calls"] = tool_counts.get("web_search", 0)
    out["read_page_calls"] = tool_counts.get("read_page", 0)
    out["run_python_calls"] = tool_counts.get("run_python", 0)
    out["file_tool_calls"] = sum(tool_counts.get(t, 0) for t in _FILE_TOOLS)
    out["submit_forecast_calls"] = tool_counts.get("submit_forecast", 0)
    return out


def _extract_research_cost(evidence: Sequence[Mapping[str, Any]] | None) -> float:
    total = 0.0
    for ev in evidence or ():
        res = ev.get("result")
        if not isinstance(res, Mapping):
            continue
        c = res.get("cost_usd")
        if c is None and isinstance(res.get("costDollars"), Mapping):
            c = res["costDollars"].get("total")
        if isinstance(c, (int, float)) and not isinstance(c, bool):
            total += float(c)
    return round(total, 6)


def build_chunk_telemetry(
    chunk: WorkspaceChunk,
    *,
    model: str,
    backend: str,
    started_at: str,
    completed_at: str,
    wall_clock_sec: float,
    usage: Mapping[str, Any] | None,
    evidence: Sequence[Mapping[str, Any]] | None,
    trace_path: str | Path | None,
    validation_report: Mapping[str, Any],
    job_id: str | None = None,
    rc: int | None = 0,
    error: str | None = None,
) -> dict[str, Any]:
    """Assemble full per-chunk telemetry for both auditability and `compare_harnesses.py`."""
    u = dict(usage or {})
    trace = extract_trace_telemetry(trace_path)

    ev_list = list(evidence or ())
    ev_web = sum(1 for e in ev_list if e.get("tool") == "web_search")
    ev_read = sum(1 for e in ev_list if e.get("tool") == "read_page")
    web_calls = trace["web_search_calls"] or ev_web
    read_calls = trace["read_page_calls"] or ev_read
    exa_calls = web_calls + read_calls

    research_ok = u.get("research_ok")
    if research_ok is None:
        research_ok = sum(1 for e in ev_list if not e.get("error")) if ev_list else exa_calls
    research_failed = u.get("research_failed")
    if research_failed is None:
        research_failed = sum(1 for e in ev_list if e.get("error")) if ev_list else 0

    reasoning_tokens: int | None = None
    for rkey in ("reasoning_tokens", "thinking_tokens", "reasoning"):
        if isinstance(u.get(rkey), (int, float)) and not isinstance(u.get(rkey), bool):
            reasoning_tokens = int(u[rkey])
            break
    if reasoning_tokens is None and trace["reasoning_tokens_reported"]:
        reasoning_tokens = int(trace["reasoning_tokens"])

    llm_cost = round(float(u.get("cost_usd") or 0.0), 6)
    res_cost = u.get("research_cost_usd")
    if res_cost is None:
        res_cost = _extract_research_cost(ev_list)
    res_cost = round(float(res_cost or 0.0), 6)

    validation_ok = bool(validation_report.get("ok"))
    submit_calls = trace["submit_forecast_calls"]
    validate_first_try_ok: bool | None = None
    if submit_calls > 0:
        validate_first_try_ok = validation_ok and submit_calls == 1

    return {
        "chunk_id": chunk.chunk_id,
        "group": chunk.group,
        "model": model,
        "backend": backend,
        "job_id": job_id,
        "rc": rc,
        "error": error,
        "started_at": started_at,
        "completed_at": completed_at,
        "wall_clock_sec": round(float(wall_clock_sec), 3),
        "n_questions": len(chunk.questions),
        "n_cells": chunk.n_cells,
        "turns": int(u.get("turns") or 0),
        "input_tokens": int(u.get("input_tokens") or 0),
        "cached_tokens": int(u.get("cached_tokens") or 0),
        "output_tokens": int(u.get("output_tokens") or 0),
        "reasoning_tokens": reasoning_tokens,
        "cost_usd": llm_cost,
        "research_cost_usd": res_cost,
        "total_cost_usd": round(llm_cost + res_cost, 6),
        "exa_calls": exa_calls,
        "web_search_calls": web_calls,
        "read_page_calls": read_calls,
        "research_ok": int(research_ok or 0),
        "research_failed": int(research_failed or 0),
        "run_python_calls": trace["run_python_calls"],
        "file_tool_calls": trace["file_tool_calls"],
        "submit_forecast_calls": submit_calls,
        "tool_counts": trace["tool_counts"],
        "compactions": int(u.get("compactions") or 0),
        "compaction_failures": int(u.get("compaction_failures") or 0),
        "refusals": int(u.get("refusals") or 0),
        "api_error": u.get("api_error"),
        "validation_ok": validation_ok,
        "validate_first_try_ok": validate_first_try_ok,
        "validation_stats": validation_report.get("stats") or {},
        "validation_problems": list((validation_report.get("problems") or [])[:50]),
    }


def export_chunk_results(
    chunk: WorkspaceChunk,
    *,
    workspace_dir: str | Path,
    member_dir: str | Path,
    chunk_telemetry: Mapping[str, Any],
    attempt_rel: str,
) -> list[dict[str, Any]]:
    """Convert workspace CSV + rationales into canonical `forecastbench` `results.jsonl` records."""
    probs_by_q, rationales_by_key = extract_workspace_outputs(workspace_dir)
    n_q = max(1, len(chunk.questions))

    per_q_usage = {
        "harness": "pi-workspace",
        "chunk_id": chunk.chunk_id,
        "chunk_questions": n_q,
        "turns": round(float(chunk_telemetry.get("turns") or 0) / n_q, 4),
        "input_tokens": round(float(chunk_telemetry.get("input_tokens") or 0) / n_q, 2),
        "cached_tokens": round(float(chunk_telemetry.get("cached_tokens") or 0) / n_q, 2),
        "output_tokens": round(float(chunk_telemetry.get("output_tokens") or 0) / n_q, 2),
        **(
            {"reasoning_tokens": round(float(chunk_telemetry["reasoning_tokens"]) / n_q, 2)}
            if chunk_telemetry.get("reasoning_tokens") is not None
            else {}
        ),
        "cost_usd": round(float(chunk_telemetry.get("cost_usd") or 0.0) / n_q, 6),
        "research_cost_usd": round(float(chunk_telemetry.get("research_cost_usd") or 0.0) / n_q, 6),
        "research_ok": round(float(chunk_telemetry.get("research_ok") or 0) / n_q, 4),
        "research_failed": round(float(chunk_telemetry.get("research_failed") or 0) / n_q, 4),
        "seconds": round(float(chunk_telemetry.get("wall_clock_sec") or 0.0) / n_q, 3),
        "compactions": int(chunk_telemetry.get("compactions") or 0),
        "compaction_failures": int(chunk_telemetry.get("compaction_failures") or 0),
        "refusals": int(chunk_telemetry.get("refusals") or 0),
    }

    records: list[dict[str, Any]] = []
    for q in chunk.questions:
        src = str(q["source"])
        qid_str = str(q["id"])
        dates = fb.dates_of(q)
        raw_probs = probs_by_q.get((src, qid_str)) or {}
        probs = {d: float(raw_probs[d]) for d in dates if d in raw_probs}
        rat_entry = rationales_by_key.get(f"{src}::{qid_str}") or {}
        records.append({
            "id": q["id"],
            "source": src,
            "probabilities": probs,
            "wanted": dates,
            "rationale": rat_entry.get("rationale"),
            "key_sources": rat_entry.get("key_sources") or [],
            "rc": chunk_telemetry.get("rc", 0),
            "usage": dict(per_q_usage),
            "n_evidence": round(float(chunk_telemetry.get("exa_calls") or 0) / n_q, 4),
            "attempt": attempt_rel,
            "chunk_id": chunk.chunk_id,
            "started_at": chunk_telemetry.get("started_at"),
            "completed_at": chunk_telemetry.get("completed_at"),
            "telemetry": {
                "chunk_id": chunk.chunk_id,
                "chunk_questions": n_q,
                "chunk_cells": chunk.n_cells,
                "allocated_input_tokens": per_q_usage["input_tokens"],
                "allocated_cached_tokens": per_q_usage["cached_tokens"],
                "allocated_output_tokens": per_q_usage["output_tokens"],
                "allocated_reasoning_tokens": per_q_usage.get("reasoning_tokens"),
                "allocated_cost_usd": per_q_usage["cost_usd"],
                "allocated_research_cost_usd": per_q_usage["research_cost_usd"],
                "allocated_exa_calls": round(float(chunk_telemetry.get("exa_calls") or 0) / n_q, 4),
                "allocated_web_search_calls": round(float(chunk_telemetry.get("web_search_calls") or 0) / n_q, 4),
                "allocated_read_page_calls": round(float(chunk_telemetry.get("read_page_calls") or 0) / n_q, 4),
                "allocated_turns": per_q_usage["turns"],
                "allocated_seconds": per_q_usage["seconds"],
            },
        })
    return records


# ── Execution backends: local (`fri_forecaster.workspace.run`) & `fri-forecastd` ──

def run_chunk_local(
    chunk: WorkspaceChunk,
    qset: Mapping[str, Any],
    *,
    model: str,
    chunk_dir: str | Path,
    search: str = DEFAULT_SEARCH,
    max_turns: int = DEFAULT_WORKSPACE_MAX_TURNS,
    python_timeout: float = DEFAULT_PYTHON_TIMEOUT,
    timeout: float | None = None,
    retries: int = 1,
    pi: str | None = None,
    sandbox_backend: str | None = None,
    workspace_runner: Callable[..., dict[str, Any]] | None = None,
    block_domains: Sequence[str] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Execute one workspace chunk locally via `fri_forecaster.workspace.run`."""
    cdir = Path(chunk_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    ws_dir = cdir / "workspace"
    files = build_workspace_files(chunk, qset)
    prompt = build_workspace_prompt(chunk, qset)

    ws_real = fri_workspace.prepare_workspace(
        ws_dir,
        files=files,
        readonly=WORKSPACE_READONLY,
        ensure_dirs=WORKSPACE_ENSURE_DIRS,
        preserve_existing=True,
    )
    submit_validator = {
        "module": "fri_forecaster.workspace",
        "function": "validate_workspace_script",
        "kwargs": {
            "workspace_dir": ws_real,
            "script": "validate.py",
            "args": ["--json"],
            "readonly": list(WORKSPACE_READONLY),
            "timeout_seconds": float(python_timeout),
            **({"sandbox_backend": sandbox_backend} if sandbox_backend else {}),
        },
    }

    started_at = datetime.now(timezone.utc).isoformat()
    t0 = time.monotonic()
    runner = workspace_runner or fri_workspace.run
    norm_block_domains = _normalize_block_domains(block_domains)
    run_env = {SEARCH_ENV: search}
    if norm_block_domains:
        run_env[fri_tools.BLOCK_DOMAINS_ENV] = " ".join(norm_block_domains)
    res = runner(
        model,
        prompt,
        workdir=str(cdir),
        workspace_dir=ws_real,
        files=files,
        readonly=WORKSPACE_READONLY,
        ensure_dirs=WORKSPACE_ENSURE_DIRS,
        preserve_existing=True,
        submit_validator=submit_validator,
        allow_python=True,
        python_timeout=float(python_timeout),
        sandbox_backend=sandbox_backend,
        max_turns=int(max_turns),
        timeout=timeout,
        env=run_env,
        retries=int(retries),
        pi=pi,
    )
    wall_clock_sec = time.monotonic() - t0
    completed_at = datetime.now(timezone.utc).isoformat()

    val_report = validator.validate_workspace(ws_real)
    telemetry = build_chunk_telemetry(
        chunk,
        model=model,
        backend="local",
        started_at=started_at,
        completed_at=completed_at,
        wall_clock_sec=wall_clock_sec,
        usage=res.get("usage"),
        evidence=res.get("evidence"),
        trace_path=res.get("trace"),
        validation_report=val_report,
        rc=res.get("rc", 0),
        error=res.get("fatal") or (res.get("usage") or {}).get("api_error"),
    )
    return Path(ws_real), telemetry


def run_chunk_service(
    chunk: WorkspaceChunk,
    qset: Mapping[str, Any],
    *,
    model: str,
    chunk_dir: str | Path,
    client: ForecastClient,
    project: str = "forecastbench",
    search: str = DEFAULT_SEARCH,
    max_turns: int = DEFAULT_WORKSPACE_MAX_TURNS,
    python_timeout: float = DEFAULT_PYTHON_TIMEOUT,
    max_retries: int = 2,
    idempotency_key: str | None = None,
    poll_interval: float = 5.0,
    max_poll_interval: float = 30.0,
    on_update: Callable[[str], None] | None = None,
    block_domains: Sequence[str] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Submit one workspace chunk to `fri-forecastd`, wait for completion, and download outputs."""
    cdir = Path(chunk_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    spec = build_service_job_spec(
        chunk,
        qset,
        model=model,
        project=project,
        search=search,
        max_turns=max_turns,
        python_timeout_sec=python_timeout,
        max_retries=max_retries,
        idempotency_key=idempotency_key,
        block_domains=block_domains,
    )
    (cdir / "job_spec.json").write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")

    started_at = datetime.now(timezone.utc).isoformat()
    t0 = time.monotonic()
    sub = client.submit(spec)
    job_id = str(sub["job_id"])
    (cdir / "submit_response.json").write_text(json.dumps(sub, indent=2) + "\n", encoding="utf-8")
    if on_update:
        on_update(f"[{chunk.chunk_id}] submitted job_id={job_id} status={sub.get('status')}")
        if sub.get("status") == "pending_approval" and sub.get("approve_url"):
            on_update(f"[{chunk.chunk_id}] approval required: {sub['approve_url']}")

    final_info = client.wait_for_job(
        job_id,
        poll_interval=poll_interval,
        max_poll_interval=max_poll_interval,
        on_update=(lambda msg: on_update(f"[{chunk.chunk_id}] {msg}")) if on_update else None,
    )
    wall_clock_sec = time.monotonic() - t0
    completed_at = datetime.now(timezone.utc).isoformat()

    try:
        result_doc = client.result(job_id)
    except Exception:
        result_doc = final_info
    (cdir / "service_result.json").write_text(json.dumps(result_doc, indent=2) + "\n", encoding="utf-8")

    model_rec = ((result_doc.get("models") or [{}])[0]) if isinstance(result_doc.get("models"), list) else {}
    model_key = model_rec.get("model_key")
    ws_dir = cdir / "workspace"
    events_path: Path | None = None
    evidence_path: Path | None = None

    artifacts = final_info.get("artifacts") or result_doc.get("artifacts") or []
    if "workspace.tar.gz" in artifacts:
        tar_path = cdir / "workspace.tar.gz"
        client.download_artifact_to(job_id, "workspace.tar.gz", tar_path)
        ws_dir, events_path, evidence_path = extract_tarball_workspace(tar_path, cdir, model_key=model_key)

    evidence = model_rec.get("evidence")
    if evidence is None:
        if evidence_path is None and "evidence.json" in artifacts and hasattr(client, "artifact"):
            try:
                raw_ev = client.artifact(job_id, "evidence.json")
                evidence_path = cdir / "evidence.json"
                evidence_path.write_bytes(raw_ev)
            except Exception:
                evidence_path = None
        if evidence_path is not None and evidence_path.is_file():
            try:
                ev_doc = json.loads(evidence_path.read_text(encoding="utf-8"))
                raw_list = ev_doc.get("evidence") if isinstance(ev_doc, dict) else ev_doc
                if isinstance(raw_list, list):
                    evidence = [
                        e
                        for e in raw_list
                        if isinstance(e, Mapping) and (not model_key or e.get("model_key") in (None, model_key))
                    ]
            except ValueError:
                pass

    # Ensure questions.json is present for local re-validation even if tarball omitted seeded files.
    if not (ws_dir / "questions.json").is_file():
        ws_dir.mkdir(parents=True, exist_ok=True)
        (ws_dir / "questions.json").write_text(
            json.dumps(build_questions_payload(chunk, qset), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    val_report = validator.validate_workspace(ws_dir)
    usage = dict(model_rec.get("usage") or result_doc.get("usage") or {})
    if model_rec.get("cost_usd") is not None and "cost_usd" not in usage:
        usage["cost_usd"] = model_rec["cost_usd"]
    if model_rec.get("research_cost_usd") is not None and "research_cost_usd" not in usage:
        usage["research_cost_usd"] = model_rec["research_cost_usd"]

    status_ok = final_info.get("status") == "succeeded" and model_rec.get("status", "succeeded") == "succeeded"
    telemetry = build_chunk_telemetry(
        chunk,
        model=model,
        backend="service",
        started_at=started_at,
        completed_at=completed_at,
        wall_clock_sec=wall_clock_sec,
        usage=usage,
        evidence=evidence,
        trace_path=events_path,
        validation_report=val_report,
        job_id=job_id,
        rc=0 if status_ok else 1,
        error=model_rec.get("error") or (None if status_ok else f"service status={final_info.get('status')}"),
    )
    return ws_dir, telemetry


# ── Manifest, round orchestration, and CLI ───────────────────────────────────

def workspace_manifest_of(
    qset: Mapping[str, Any],
    *,
    model: str,
    thinking: str,
    search: str,
    chunk_size: str | int | None,
    group_by: str,
    chunks: Sequence[WorkspaceChunk],
    backend: str,
    max_turns: int,
    pi: str | None = None,
    sample_seed: int | None = None,
    n_market: int | None = None,
    n_dataset: int | None = None,
    block_domains: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build manifest.json for a ForecastBench workspace member directory."""
    readme_sample = render_workspace_readme(chunks[0], qset) if chunks else ""
    norm_block_domains = _normalize_block_domains(block_domains)
    return {
        "model": model,
        "thinking": thinking,
        "research": True,
        "min_research": 0,
        "harness_mode": "workspace",
        "backend": backend,
        "condition": "none",
        "question_set": qset["question_set"],
        "question_set_sha256": hashlib.sha256(json.dumps(dict(qset), sort_keys=True).encode("utf-8")).hexdigest(),
        "system_sha256": hashlib.sha256(baseline.SYSTEM.encode("utf-8")).hexdigest(),
        "validate_sha256": hashlib.sha256(VALIDATE_SCRIPT_PATH.read_bytes()).hexdigest(),
        "readme_sample_sha256": hashlib.sha256(readme_sample.encode("utf-8")).hexdigest(),
        "prompt_version": WORKSPACE_PROMPT_VERSION,
        "chunk_size": "all" if parse_chunk_size(chunk_size) is None else parse_chunk_size(chunk_size),
        "group_by": group_by,
        "n_chunks": len(chunks),
        "chunks": [
            {"chunk_id": c.chunk_id, "group": c.group, "n_questions": len(c.questions), "n_cells": c.n_cells}
            for c in chunks
        ],
        "max_turns": int(max_turns),
        **({"pi": pi, "pi_version": harness.pi_version(pi)} if pi else {"pi_version": harness.PINNED_PI_VERSION}),
        **({} if search == "tavily" else {"search": search}),
        **({"sample_seed": sample_seed} if sample_seed is not None else {}),
        **({"sample_market": n_market} if n_market is not None else {}),
        **({"sample_dataset": n_dataset} if n_dataset is not None else {}),
        **({"block_domains": norm_block_domains} if norm_block_domains else {}),
    }


def _aggregate_workspace_telemetry(
    chunk_telemetries: Sequence[Mapping[str, Any]],
    *,
    model: str,
    backend: str,
    chunk_size: str | int | None,
    group_by: str,
    started_at: str,
    completed_at: str,
    wall_clock_sec: float,
) -> dict[str, Any]:
    total_q = sum(int(t.get("n_questions") or 0) for t in chunk_telemetries)
    total_cells = sum(int(t.get("n_cells") or 0) for t in chunk_telemetries)
    reasoning_vals = [t.get("reasoning_tokens") for t in chunk_telemetries if t.get("reasoning_tokens") is not None]
    first_try_vals = [t.get("validate_first_try_ok") for t in chunk_telemetries if t.get("validate_first_try_ok") is not None]
    llm_cost = round(sum(float(t.get("cost_usd") or 0.0) for t in chunk_telemetries), 6)
    res_cost = round(sum(float(t.get("research_cost_usd") or 0.0) for t in chunk_telemetries), 6)
    return {
        "harness_mode": "workspace",
        "model": model,
        "backend": backend,
        "chunk_size": "all" if parse_chunk_size(chunk_size) is None else parse_chunk_size(chunk_size),
        "group_by": group_by,
        "started_at": started_at,
        "completed_at": completed_at,
        "wall_clock_sec": round(float(wall_clock_sec), 3),
        "sum_chunk_wall_clock_sec": round(sum(float(t.get("wall_clock_sec") or 0.0) for t in chunk_telemetries), 3),
        "n_chunks": len(chunk_telemetries),
        "n_questions": total_q,
        "n_cells": total_cells,
        "turns": sum(int(t.get("turns") or 0) for t in chunk_telemetries),
        "input_tokens": sum(int(t.get("input_tokens") or 0) for t in chunk_telemetries),
        "cached_tokens": sum(int(t.get("cached_tokens") or 0) for t in chunk_telemetries),
        "output_tokens": sum(int(t.get("output_tokens") or 0) for t in chunk_telemetries),
        "reasoning_tokens": sum(int(v) for v in reasoning_vals) if reasoning_vals else None,
        "cost_usd": llm_cost,
        "research_cost_usd": res_cost,
        "total_cost_usd": round(llm_cost + res_cost, 6),
        "exa_calls": sum(int(t.get("exa_calls") or 0) for t in chunk_telemetries),
        "web_search_calls": sum(int(t.get("web_search_calls") or 0) for t in chunk_telemetries),
        "read_page_calls": sum(int(t.get("read_page_calls") or 0) for t in chunk_telemetries),
        "research_ok": sum(int(t.get("research_ok") or 0) for t in chunk_telemetries),
        "research_failed": sum(int(t.get("research_failed") or 0) for t in chunk_telemetries),
        "run_python_calls": sum(int(t.get("run_python_calls") or 0) for t in chunk_telemetries),
        "file_tool_calls": sum(int(t.get("file_tool_calls") or 0) for t in chunk_telemetries),
        "compactions": sum(int(t.get("compactions") or 0) for t in chunk_telemetries),
        "compaction_failures": sum(int(t.get("compaction_failures") or 0) for t in chunk_telemetries),
        "refusals": sum(int(t.get("refusals") or 0) for t in chunk_telemetries),
        "chunks_validated_ok": sum(1 for t in chunk_telemetries if t.get("validation_ok")),
        "validate_first_try_ok": sum(1 for v in first_try_vals if v),
        "validate_first_try_known": len(first_try_vals),
        "chunks": list(chunk_telemetries),
    }


def run_workspace_round(
    *,
    root: str | Path,
    question_set: str | Path,
    model: str,
    chunk_size: str | int | None = 50,
    group_by: str = "source",
    backend: str = "local",
    search: str = DEFAULT_SEARCH,
    max_turns: int = DEFAULT_WORKSPACE_MAX_TURNS,
    python_timeout: float = DEFAULT_PYTHON_TIMEOUT,
    timeout: float | None = None,
    retries: int = 1,
    workers: int = 2,
    sample: int | None = None,
    sample_market: int | None = None,
    sample_dataset: int | None = None,
    sample_seed: int = 42,
    limit: int | None = None,
    pi: str | None = None,
    sandbox_backend: str | None = None,
    project: str = "forecastbench",
    dry_run: bool = False,
    estimate_only: bool = False,
    export_question_set: str | Path | None = None,
    client: ForecastClient | None = None,
    env_file: str | Path | None = None,
    api_url: str | None = None,
    workspace_runner: Callable[..., dict[str, Any]] | None = None,
    idempotency_prefix: str | None = None,
    block_domains: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Orchestrate a ForecastBench in-environment run (dry-run, estimate, local, or fri-forecastd)."""
    root_path = Path(root).resolve()
    root_path.mkdir(parents=True, exist_ok=True)

    qpath = root_path / "question_set.json"
    if qpath.is_file():
        qset = json.loads(qpath.read_text(encoding="utf-8"))
        if str(question_set) != "latest-llm.json":
            incoming = fb.load_question_set(str(question_set))
            if incoming["question_set"] != qset["question_set"]:
                raise SystemExit(f"{root_path} holds {qset['question_set']}; use another --root")
    else:
        qset = fb.load_question_set(str(question_set))
        qpath.write_text(json.dumps(qset), encoding="utf-8")

    qs = fb.questions_of(qset)
    if limit is not None:
        qs = qs[:limit]
    if sample is not None or sample_market is not None or sample_dataset is not None:
        qs = sample_stratified(
            qs,
            n=sample,
            n_market=sample_market,
            n_dataset=sample_dataset,
            seed=sample_seed,
        )

    sampled_qset = build_sampled_question_set(
        qset,
        qs,
        seed=sample_seed if (sample is not None or sample_market is not None or sample_dataset is not None) else None,
        n_market=sample_market,
        n_dataset=sample_dataset,
    )
    if export_question_set is not None:
        exp_path = Path(export_question_set)
        exp_path.parent.mkdir(parents=True, exist_ok=True)
        exp_path.write_text(json.dumps(sampled_qset, indent=2) + "\n", encoding="utf-8")

    chunks = plan_chunks(qs, chunk_size=chunk_size, group_by=group_by)
    norm_block_domains = _normalize_block_domains(block_domains)
    thinking = panel.reasoning_for(model) if model.strip().lower() != "rule_b" else "top"
    mdir = Path(fb.member_dir(str(root_path), model, thinking, "airo-none", search))
    mdir.mkdir(parents=True, exist_ok=True)
    if sample is not None or sample_market is not None or sample_dataset is not None:
        (mdir / "sampled_question_set.json").write_text(
            json.dumps(sampled_qset, indent=2) + "\n", encoding="utf-8"
        )
    chunks_root = mdir / "chunks"
    chunks_root.mkdir(parents=True, exist_ok=True)

    # Dry-run or free service estimate: write specs + seeded preview workspaces, spend $0.
    if dry_run or estimate_only:
        svc_client: ForecastClient | None = None
        if estimate_only:
            if client is not None:
                svc_client = client
            else:
                cfg = load_client_config(env_file)
                svc_client = ForecastClient(
                    api_url or cfg["api_url"],
                    client_id=cfg["client_id"],
                    client_secret=cfg["client_secret"],
                    jwt_assertion=cfg["jwt_assertion"],
                )
        plan_rows: list[dict[str, Any]] = []
        total_est = 0.0
        for chunk in chunks:
            cdir = chunks_root / chunk.chunk_id
            files = build_workspace_files(chunk, sampled_qset)
            fri_workspace.prepare_workspace(
                cdir / "workspace",
                files=files,
                readonly=WORKSPACE_READONLY,
                ensure_dirs=WORKSPACE_ENSURE_DIRS,
                preserve_existing=False,
            )
            idem = f"{idempotency_prefix}-{chunk.chunk_id}" if idempotency_prefix else None
            spec = build_service_job_spec(
                chunk,
                sampled_qset,
                model=model,
                project=project,
                search=search,
                max_turns=max_turns,
                python_timeout_sec=python_timeout,
                max_retries=retries,
                idempotency_key=idem,
                block_domains=norm_block_domains,
            )
            (cdir / "job_spec.json").write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
            if svc_client is not None:
                est = svc_client.estimate(spec)
                est_usd = float(est.get("estimated_cost_usd") or 0.0)
            else:
                panel_sz = panel.PANEL_K if model.strip().lower() == "rule_b" else 1
                est = estimate_job_cost(spec, panel_size=panel_sz)
                est_usd = float(est.get("estimated_cost_usd") or 0.0)
            total_est += est_usd
            plan_rows.append({
                "chunk_id": chunk.chunk_id,
                "group": chunk.group,
                "n_questions": len(chunk.questions),
                "n_cells": chunk.n_cells,
                "estimated_cost_usd": round(est_usd, 4),
                "spec_path": str(cdir / "job_spec.json"),
                "workspace_dir": str(cdir / "workspace"),
            })
        summary = {
            "dry_run": dry_run,
            "estimate_only": estimate_only,
            "question_set": sampled_qset["question_set"],
            "forecast_due_date": sampled_qset["forecast_due_date"],
            "model": model,
            "chunk_size": "all" if parse_chunk_size(chunk_size) is None else parse_chunk_size(chunk_size),
            "group_by": group_by,
            "n_questions": len(qs),
            "n_market": sum(1 for q in qs if fb.is_market(q)),
            "n_dataset": sum(1 for q in qs if not fb.is_market(q)),
            "n_cells": sum(c.n_cells for c in chunks),
            "n_chunks": len(chunks),
            "estimated_total_cost_usd": round(total_est, 2),
            "member_dir": str(mdir),
            "chunks": plan_rows,
        }
        (mdir / "dry_run_plan.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        return summary

    if model.strip().lower() == "rule_b":
        raise SystemExit(
            "Run each Rule B model individually as its own member so results.jsonl stays "
            "1-model-per-member, then combine with `forecastbench build --aggregate eci-weighted`."
        )

    if backend == "local" and workspace_runner is None:
        harness.pi_argv(pi or harness.DEFAULT_PI)
        load_keys()
        missing = [k for k in required_search_keys(search) if not os.environ.get(k)]
        if missing:
            raise SystemExit(f"--search {search} needs {', '.join(missing)} in the keys file")

    svc_client = client
    if backend == "service" and svc_client is None:
        cfg = load_client_config(env_file)
        svc_client = ForecastClient(
            api_url or cfg["api_url"],
            client_id=cfg["client_id"],
            client_secret=cfg["client_secret"],
            jwt_assertion=cfg["jwt_assertion"],
        )

    manifest = workspace_manifest_of(
        sampled_qset,
        model=model,
        thinking=thinking,
        search=search,
        chunk_size=chunk_size,
        group_by=group_by,
        chunks=chunks,
        backend=backend,
        max_turns=max_turns,
        pi=pi if backend == "local" else None,
        sample_seed=sample_seed if (sample is not None or sample_market is not None or sample_dataset is not None) else None,
        n_market=sample_market,
        n_dataset=sample_dataset,
        block_domains=norm_block_domains,
    )
    fb.check_manifest(str(mdir / "manifest.json"), manifest)

    log_path = mdir / "results.jsonl"
    existing_results = fb.read_results(str(log_path))

    run_started_at = datetime.now(timezone.utc).isoformat()
    run_t0 = time.monotonic()
    lock = threading.Lock()
    chunk_telemetries: dict[str, dict[str, Any]] = {}
    todo_chunks: list[WorkspaceChunk] = []

    for chunk in chunks:
        cdir = chunks_root / chunk.chunk_id
        tel_path = cdir / "telemetry.json"
        chunk_complete = all(
            fb.complete(existing_results.get((str(q["source"]), str(q["id"])))) for q in chunk.questions
        )
        if chunk_complete and tel_path.is_file():
            try:
                prev_tel = json.loads(tel_path.read_text(encoding="utf-8"))
                if prev_tel.get("validation_ok") and prev_tel.get("rc") == 0:
                    chunk_telemetries[chunk.chunk_id] = prev_tel
                    continue
            except ValueError:
                pass
        todo_chunks.append(chunk)

    def _exec_chunk(chunk: WorkspaceChunk) -> dict[str, Any]:
        cdir = chunks_root / chunk.chunk_id
        if backend == "local":
            ws_dir, tel = run_chunk_local(
                chunk,
                sampled_qset,
                model=model,
                chunk_dir=cdir,
                search=search,
                max_turns=max_turns,
                python_timeout=python_timeout,
                timeout=timeout,
                retries=retries,
                pi=pi,
                sandbox_backend=sandbox_backend,
                workspace_runner=workspace_runner,
                block_domains=norm_block_domains,
            )
        elif backend == "service":
            assert svc_client is not None
            idem = f"{idempotency_prefix}-{chunk.chunk_id}" if idempotency_prefix else None
            ws_dir, tel = run_chunk_service(
                chunk,
                sampled_qset,
                model=model,
                chunk_dir=cdir,
                client=svc_client,
                project=project,
                search=search,
                max_turns=max_turns,
                python_timeout=python_timeout,
                max_retries=retries,
                idempotency_key=idem,
                on_update=lambda line: print(line, file=sys.stderr, flush=True),
                block_domains=norm_block_domains,
            )
        else:
            raise ValueError(f"unknown backend {backend!r}; expected 'local' or 'service'")

        (cdir / "telemetry.json").write_text(json.dumps(tel, indent=2) + "\n", encoding="utf-8")
        if tel.get("validation_ok") and tel.get("rc") == 0:
            attempt_rel = os.path.relpath(ws_dir, mdir)
            records = export_chunk_results(
                chunk,
                workspace_dir=ws_dir,
                member_dir=mdir,
                chunk_telemetry=tel,
                attempt_rel=attempt_rel,
            )
            with lock:
                with log_path.open("a", encoding="utf-8") as f:
                    for rec in records:
                        f.write(json.dumps(rec) + "\n")
        return tel

    if todo_chunks:
        max_w = max(1, min(int(workers), len(todo_chunks)))
        with ThreadPoolExecutor(max_workers=max_w) as pool:
            futs = {pool.submit(_exec_chunk, c): c for c in todo_chunks}
            for fut in as_completed(futs):
                chunk = futs[fut]
                tel = fut.result()
                chunk_telemetries[chunk.chunk_id] = tel

    run_wall = time.monotonic() - run_t0
    run_completed_at = datetime.now(timezone.utc).isoformat()
    ordered_tels = [chunk_telemetries[c.chunk_id] for c in chunks if c.chunk_id in chunk_telemetries]
    agg_tel = _aggregate_workspace_telemetry(
        ordered_tels,
        model=model,
        backend=backend,
        chunk_size=chunk_size,
        group_by=group_by,
        started_at=run_started_at,
        completed_at=run_completed_at,
        wall_clock_sec=run_wall,
    )
    (mdir / "workspace_telemetry.json").write_text(json.dumps(agg_tel, indent=2) + "\n", encoding="utf-8")

    all_chunks_valid = (
        len(ordered_tels) == len(chunks)
        and all(bool(t.get("validation_ok")) and t.get("rc") == 0 for t in ordered_tels)
    )
    final_results = fb.read_results(str(log_path))
    cov = fb.coverage(sampled_qset, final_results)
    complete_q = sum(1 for q in qs if fb.complete(final_results.get((str(q["source"]), str(q["id"])))))
    return {
        "member_dir": str(mdir),
        "results_jsonl": str(log_path),
        "telemetry_json": str(mdir / "workspace_telemetry.json"),
        "n_questions": len(qs),
        "complete_questions": complete_q,
        "coverage": cov,
        "ready": bool(qs) and all_chunks_valid and complete_q >= 0.95 * len(qs) and not fb.short_kinds(cov),
        "telemetry": agg_tel,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m forecastbench.workspace_adapter",
        description="Run ForecastBench questions in Forecast-in-Environment workspace mode.",
    )
    ap.add_argument("--root", required=True, help="Round/arm folder (holds question_set.json and members/)")
    ap.add_argument("--question-set", default="latest-llm.json", help="File in forecastbench-datasets, URL, or local path")
    ap.add_argument("--model", required=True, help="Direct-API model id (e.g. google/gemini-4-neon) or 'rule_b'")
    ap.add_argument("--backend", choices=("local", "service"), default="service",
                    help="Execution backend: 'service' (fri-forecastd mode=workspace) or 'local' (fri_forecaster.workspace.run)")
    ap.add_argument("--chunk-size", default="50", help="Max questions per workspace chunk, or 'all' for monolithic (Arm B2)")
    ap.add_argument("--group-by", choices=("source", "kind", "none"), default="source",
                    help="Chunk grouping: 'source' (~50q by source), 'kind' (market vs dataset), or 'none'")
    ap.add_argument("--search", choices=BACKENDS, default=DEFAULT_SEARCH, help="Research backend (default: exa)")
    ap.add_argument("--max-turns", type=int, default=DEFAULT_WORKSPACE_MAX_TURNS, help="Max turns per workspace chunk (default: 250)")
    ap.add_argument("--python-timeout", type=float, default=DEFAULT_PYTHON_TIMEOUT, help="Sandboxed Python timeout per call (seconds)")
    ap.add_argument("--timeout", type=float, default=None, help="Optional per-chunk timeout in seconds (local mode only)")
    ap.add_argument("--retries", type=int, default=1, help="Retries per chunk on transient failure")
    ap.add_argument("--workers", type=int, default=2, help="Parallel workspace chunks (default: 2)")
    ap.add_argument("--sample", type=int, default=None, help="Total stratified pilot sample size (50/50 market/dataset)")
    ap.add_argument("--sample-market", type=int, default=None, help="Stratified market sample size (e.g. 50)")
    ap.add_argument("--sample-dataset", type=int, default=None, help="Stratified dataset sample size (e.g. 50)")
    ap.add_argument("--sample-seed", type=int, default=42, help="Deterministic RNG seed for stratified sampling (default: 42)")
    ap.add_argument("--limit", type=int, default=None, help="Take only the first N open questions before sampling")
    ap.add_argument("--export-question-set", default=None, help="Write the exact sampled question_set.json to this path for Arm A parity")
    ap.add_argument("--project", default="forecastbench", help="fri-forecastd project slug (default: forecastbench)")
    ap.add_argument("--idempotency-prefix", default=None, help="Optional idempotency key prefix for fri-forecastd chunks")
    ap.add_argument("--env-file", default=None, help="Path to fri-forecast client env file (service mode)")
    ap.add_argument("--api-url", default=None, help="Override FORECAST_API_URL (service mode)")
    ap.add_argument("--pi", default=harness.DEFAULT_PI, help="Path to pi executable (local mode)")
    ap.add_argument("--dry-run", action="store_true", help="Seed workspaces, validate specs, and estimate cost locally without spending")
    ap.add_argument("--estimate", action="store_true", help="Call fri-forecastd /v1/jobs/estimate on every chunk (free preflight)")
    ap.add_argument(
        "--block-prediction-markets",
        action="store_true",
        help="Exclude canonical prediction-market, aggregator, and mirror domains (fri_forecaster.tools.BLOCKED_DOMAINS)",
    )
    ap.add_argument(
        "--block-domain",
        action="append",
        default=[],
        help="Additional hostname to exclude from research (repeatable)",
    )
    args = ap.parse_args(argv)

    cli_block_domains: list[str] = []
    if args.block_prediction_markets:
        cli_block_domains.extend(fri_tools.BLOCKED_DOMAINS)
    cli_block_domains.extend(args.block_domain or ())

    result = run_workspace_round(
        root=args.root,
        question_set=args.question_set,
        model=args.model,
        chunk_size=args.chunk_size,
        group_by=args.group_by,
        backend=args.backend,
        search=args.search,
        max_turns=args.max_turns,
        python_timeout=args.python_timeout,
        timeout=args.timeout,
        retries=args.retries,
        workers=args.workers,
        sample=args.sample,
        sample_market=args.sample_market,
        sample_dataset=args.sample_dataset,
        sample_seed=args.sample_seed,
        limit=args.limit,
        pi=args.pi,
        project=args.project,
        dry_run=args.dry_run,
        estimate_only=args.estimate,
        export_question_set=args.export_question_set,
        env_file=args.env_file,
        api_url=args.api_url,
        idempotency_prefix=args.idempotency_prefix,
        block_domains=cli_block_domains or None,
    )
    print(json.dumps(result, indent=2))
    if args.dry_run or args.estimate:
        return 0
    return 0 if result.get("ready") else 1


if __name__ == "__main__":
    sys.exit(main())
