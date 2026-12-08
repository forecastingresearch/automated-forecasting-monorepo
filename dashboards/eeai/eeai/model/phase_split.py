"""Phase-split runner for the EEAI economy model (Phase 1 shared spec + Phase 2 short batches).

Why this exists (2026-12-08 Run 4 diagnosis):
- Running all 21,231 quantile sets in one `flat_context` session caused `pi-ai`'s
  `block_binding: { prefix_mismatch_behavior: "drop_block" }` to pin 220k tokens
  of early reasoning while dropping later thinking blocks on every delayed
  `context_edit`, busting cache tails, triggering late-session Anthropic ToS
  refusals, and causing post-reset `get_cells` amnesia loops.

Architecture:
- Phase 1 (`phase1`): one short session (`flat_context` OFF, web search ON) that
  researches current conditions once, sets `scenario_probabilities`, and writes a
  compact, self-contained model-authored Shared Model Specification (`model_spec`)
  to disk. No forecasting advice is added (faithful to EEAI Baseline).
- Phase 2 (22 short, independent, `flat_context`-free sessions in 4 DAG stages):
  - Stage 1 (parallel): `base.core` (227 sets + why.base), `base.mix_01` (242 sets),
    `base.mix_02` (242 sets).
  - Stage 2 (parallel): `output.01` (11 industries, 891 sets), `output.02` (11 industries, 891 sets).
  - Stage 3 (parallel): `capital` (1,188 sets), `labor` (1,242 sets), `wages` (729 sets),
    `automation.01` (11 occupations, 1,188 sets), `automation.02` (11 occupations, 1,188 sets).
  - Stage 4 (parallel): `checks` (135 sets) + `mix.01`..`mix.11` (2 industries each, 1,188 sets each).
- Each Phase 2 session reads the Phase 1 spec + compact upstream saved medians and
  relevant 2025 baselines directly in its prompt (zero `flat_context`, zero `get_cells`),
  finishes in ~3-12 turns with modest context, checkpoints atomically to disk, supports
  clean `--resume` / `--batches` retry, and assembles the exact same JSONL row format
  that `eeai model simulate`, `detailed`, `export`, and `build` expect.
"""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import json
import os
import tempfile
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .. import config
from . import instrument as I
from . import spec as M

COMPLETE = 0.9
PHASE1_MAX_TURNS = 60
PHASE_MAX_TURNS = 40
PHASE_TIMEOUT = 3 * 3600

DEFAULT_BASE_MIX_PER_BATCH = 11
DEFAULT_OUTPUT_PER_BATCH = 11
DEFAULT_AUTO_PER_BATCH = 11
DEFAULT_MIX_PER_BATCH = 2


# ── Batch planning ───────────────────────────────────────────────────────────

def _chunks(seq: list, size: int) -> list[list]:
    if size <= 0:
        raise ValueError(f"batch chunk size must be positive, got {size}")
    return [seq[i:i + size] for i in range(0, len(seq), size)]


def plan_batches(
    spec: dict,
    *,
    base_mix_per_batch: int = DEFAULT_BASE_MIX_PER_BATCH,
    output_per_batch: int = DEFAULT_OUTPUT_PER_BATCH,
    auto_per_batch: int = DEFAULT_AUTO_PER_BATCH,
    mix_per_batch: int = DEFAULT_MIX_PER_BATCH,
) -> list[dict]:
    """Partition all 1,471 components + 211 rationales (21,231 sets) into short
    Phase 2 batches organized in 4 dependency stages.

    Each batch descriptor has:
      id          stable slug (e.g. 'base.core', 'output.01', 'mix.01', 'checks')
      stage       1..4 (DAG execution order; batches in the same stage may run in parallel)
      deps        list of upstream batch ids (starting from 'phase1')
      kind        'base_core' | 'base_mix' | 'block' | 'mix'
      baseline    bool
      blocks      list of block ids
      scenarios   list of scenario ids
      industries  list of industry ids (or None for all)
      occupations list of occupation ids (or None for all)
      components  list of component ids asked in this batch
      rationales  list of (rationale_id, description) asked in this batch
    """
    scenarios = M.scenario_ids(spec)
    industries = [i["id"] for i in spec["industries"]]
    occupations = [o["id"] for o in spec["occupations"]]
    all_bases = M.baselines(spec)
    all_comps = M.components(spec)

    batches: list[dict] = []

    # Stage 1: 2025 baselines (non-sigma0 core + chunked sigma0 matrix)
    core_base_ids = [c["id"] for c in all_bases if c["symbol"] != "sigma0"]
    batches.append({
        "id": "base.core",
        "stage": 1,
        "deps": ["phase1"],
        "kind": "base_core",
        "baseline": True,
        "blocks": [],
        "scenarios": [],
        "industries": None,
        "occupations": None,
        "components": core_base_ids,
        "rationales": M.baseline_rationale(),
    })
    for idx, ind_chunk in enumerate(_chunks(industries, base_mix_per_batch), start=1):
        ind_set = set(ind_chunk)
        cids = [c["id"] for c in all_bases if c["symbol"] == "sigma0" and c["industry"] in ind_set]
        batches.append({
            "id": f"base.mix_{idx:02d}",
            "stage": 1,
            "deps": ["phase1"],
            "kind": "base_mix",
            "baseline": True,
            "blocks": [],
            "scenarios": [],
            "industries": ind_chunk,
            "occupations": None,
            "components": cids,
            "rationales": [],
        })

    # Stage 2: Output (Q, P, pi) chunked by industry
    output_ids = []
    for idx, ind_chunk in enumerate(_chunks(industries, output_per_batch), start=1):
        ind_set = set(ind_chunk)
        bid = f"output.{idx:02d}"
        output_ids.append(bid)
        cids = [c["id"] for c in all_comps if c["block"] == "output" and c["industry"] in ind_set]
        whys = [
            (g, d)
            for s in scenarios
            for g, d in M.rationale_groups(spec, s)
            if g.split(".")[2] == "output" and g.split(".")[3] in ind_set
        ]
        batches.append({
            "id": bid,
            "stage": 2,
            "deps": ["phase1", "base.core"],
            "kind": "block",
            "baseline": False,
            "blocks": ["output"],
            "scenarios": scenarios,
            "industries": ind_chunk,
            "occupations": None,
            "components": cids,
            "rationales": whys,
        })

    # Stage 3: capital, labor, wages, automation (chunked by occupation)
    stage3_deps = ["phase1", "base.core"] + output_ids
    for block_id in ("capital", "labor", "wages"):
        cids = [c["id"] for c in all_comps if c["block"] == block_id]
        whys = [
            (g, d)
            for s in scenarios
            for g, d in M.rationale_groups(spec, s)
            if g.split(".")[2] == block_id
        ]
        batches.append({
            "id": block_id,
            "stage": 3,
            "deps": list(stage3_deps),
            "kind": "block",
            "baseline": False,
            "blocks": [block_id],
            "scenarios": scenarios,
            "industries": None,
            "occupations": None,
            "components": cids,
            "rationales": whys,
        })

    auto_ids = []
    for idx, occ_chunk in enumerate(_chunks(occupations, auto_per_batch), start=1):
        occ_set = set(occ_chunk)
        bid = f"automation.{idx:02d}"
        auto_ids.append(bid)
        cids = [c["id"] for c in all_comps if c["block"] == "automation" and c["occupation"] in occ_set]
        whys = [
            (g, d)
            for s in scenarios
            for g, d in M.rationale_groups(spec, s)
            if g.split(".")[2] == "automation" and g.split(".")[3] in occ_set
        ]
        batches.append({
            "id": bid,
            "stage": 3,
            "deps": list(stage3_deps),
            "kind": "block",
            "baseline": False,
            "blocks": ["automation"],
            "scenarios": scenarios,
            "industries": None,
            "occupations": occ_chunk,
            "components": cids,
            "rationales": whys,
        })

    # Stage 4: checks + occupation mix (chunked by 2 industries)
    stage4_checks_deps = stage3_deps + ["capital", "labor", "wages"]
    checks_cids = [c["id"] for c in all_comps if c["block"] == "checks"]
    checks_whys = [
        (g, d)
        for s in scenarios
        for g, d in M.rationale_groups(spec, s)
        if g.split(".")[2] == "checks"
    ]
    batches.append({
        "id": "checks",
        "stage": 4,
        "deps": stage4_checks_deps,
        "kind": "block",
        "baseline": False,
        "blocks": ["checks"],
        "scenarios": scenarios,
        "industries": None,
        "occupations": None,
        "components": checks_cids,
        "rationales": checks_whys,
    })

    mix_deps = stage3_deps + ["labor"] + auto_ids
    for idx, ind_chunk in enumerate(_chunks(industries, mix_per_batch), start=1):
        ind_set = set(ind_chunk)
        cids = [c["id"] for c in all_comps if c["block"] == "mix" and c["industry"] in ind_set]
        whys = [
            (g, d)
            for s in scenarios
            for g, d in M.rationale_groups(spec, s)
            if g.split(".")[2] == "mix" and g.split(".")[3] in ind_set
        ]
        batches.append({
            "id": f"mix.{idx:02d}",
            "stage": 4,
            "deps": list(mix_deps),
            "kind": "mix",
            "baseline": False,
            "blocks": ["mix"],
            "scenarios": scenarios,
            "industries": ind_chunk,
            "occupations": None,
            "components": cids,
            "rationales": whys,
        })

    return batches


def batch_asked(spec: dict, batch: dict) -> dict[str, list[tuple[str, str]]]:
    """{component_id: [(year, scenario)]} for one Phase 2 batch."""
    if batch["baseline"]:
        return {cid: [(spec["base_year"], M.BASE)] for cid in batch["components"]}
    pairs = [(y, s) for s in batch["scenarios"] for y in spec["years"]]
    return {cid: list(pairs) for cid in batch["components"]}


def batch_n_sets(spec: dict, batch: dict, only: set[str] | None = None) -> int:
    return sum(len(p) for cid, p in batch_asked(spec, batch).items() if only is None or cid in only)


# ── Prompts & Tools ──────────────────────────────────────────────────────────

def _scenario_lines(spec: dict) -> list[str]:
    out = ["===== AI SCENARIOS =====", "", spec["scenarios"]["preamble"], ""]
    for s in spec["scenarios"]["items"]:
        out += [f"--- {s['id']}: {s['label']} ---"] + [f"{i['name']}: {i['text']}" for i in s["indicators"]] + [""]
    if spec["scenarios"].get("footnote"):
        out += [f"Note on Level-5 autonomy: {spec['scenarios']['footnote']}", ""]
    return out


def _taxonomy_lines(spec: dict) -> list[str]:
    return [
        "Industries follow BEA's sector-level industries. Every government employee counts in federal or in "
        "state and local government, whatever the work: a public school teacher is in state and local "
        "government, not educational services. Employment and hours are for civilians only.",
        "",
        "Industry ids: " + "; ".join(f"{i['id']} ({i['name']}, NAICS {i['naics']})" for i in spec["industries"]) + ".",
        "",
        "Occupation ids (SOC major groups, military excluded): "
        + "; ".join(f"{o['id']} ({o['name']}, SOC {o['soc']})" for o in spec["occupations"]) + ".",
        "",
    ]


def _format_record_summary(spec: dict, record: dict, *, include_industries: list[str] | None = None,
                           include_occupations: list[str] | None = None, include_scalars: bool = True) -> list[str]:
    lines: list[str] = []
    totals = [
        f"{k.removeprefix('official.')}: {I._g(v['value'])} ({v['source']})"
        for k, v in record.items()
        if k.startswith("official.")
    ]
    if totals:
        lines.append("Official 2025 totals: " + "; ".join(totals) + ".")
    ind_list = include_industries if include_industries is not None else [i["id"] for i in spec["industries"]]
    if ind_list:
        ind_rows = []
        for iid in ind_list:
            parts = []
            for sym in ("N0", "E0", "H0", "lambda0"):
                cid = f"base.{sym}.{iid}"
                if cid in record:
                    parts.append(f"{sym}={I._g(record[cid]['value'])}")
            if parts:
                ind_rows.append(f"  {iid}: " + ", ".join(parts))
        if ind_rows:
            lines.append("2025 industry baselines (N0 US$B, E0 M workers, H0 M hours, lambda0 share):")
            lines.extend(ind_rows)
    occ_list = include_occupations if include_occupations is not None else [o["id"] for o in spec["occupations"]]
    if occ_list:
        occ_rows = []
        for oid in occ_list:
            parts = []
            for sym in ("u0", "omega0"):
                cid = f"base.{sym}.{oid}"
                if cid in record:
                    parts.append(f"{sym}={I._g(record[cid]['value'])}")
            if parts:
                occ_rows.append(f"  {oid}: " + ", ".join(parts))
        if occ_rows:
            lines.append("2025 occupation baselines (u0 share, omega0 US$/week):")
            lines.extend(occ_rows)
    if include_scalars:
        sc = []
        for sym in ("n0", "Pop0", "p10_0", "p50_0", "p90_0", "ECI0", "C0"):
            cid = f"base.{sym}"
            if cid in record:
                sc.append(f"{sym}={I._g(record[cid]['value'])}")
        if sc:
            lines.append("2025 scalars: " + ", ".join(sc) + ".")
    return lines


def phase1_cell_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "question_id": {
                "type": "string",
                "description": "must be 'model_spec'",
            },
            "spec": {
                "type": "string",
                "description": "compact, self-contained shared model specification for Phase 2 batches",
            },
        },
        "required": ["question_id", "spec"],
    }


def phase1_tools(spec: dict) -> tuple[dict, dict]:
    cells = {
        "type": "array",
        "items": phase1_cell_schema(),
        "maxItems": 1,
        "description": "the single 'model_spec' cell",
    }
    submit_cells = {
        "description": "Save the shared 'model_spec' cell to disk before calling submit_forecast.",
        "parameters": {"type": "object", "properties": {"forecasts": cells}, "required": ["forecasts"]},
    }
    submit_forecast = {
        "description": "Submit your Phase 1 scenario probabilities, short rationale, key sources, and (if not already saved via submit_cells) the 'model_spec' cell.",
        "parameters": {
            "type": "object",
            "properties": {
                "scenario_probabilities": {
                    "type": "object",
                    "description": "percent for each scenario, summing to 100",
                    "properties": {s: {"type": "number", "minimum": 0, "maximum": 100} for s in M.scenario_ids(spec)},
                    "required": M.scenario_ids(spec),
                },
                "rationale": {"type": "string"},
                "key_sources": {"type": "array", "items": {"type": "string"}},
                "forecasts": cells,
            },
            "required": ["scenario_probabilities", "rationale"],
        },
    }
    return submit_cells, submit_forecast


def build_phase1_prompt(spec: dict, record: dict, today: date) -> tuple[str, list[str]]:
    """Build the Phase 1 research + shared-specification prompt. -> (prompt, ['model_spec'])."""
    years = ", ".join(spec["years"])
    scen = ", ".join(M.scenario_ids(spec))
    blocks = ", ".join(f"{b['id']} ({b['name']})" for b in spec["blocks"])
    out = [
        f"Today is {today.isoformat()}.",
        "",
        "This is Phase 1 of a two-phase elicitation for a model of the US economy built from accounting identities "
        "over 22 industries and 22 occupation groups. In Phase 2, separate focused sessions will deliver the numeric "
        "quantile forecasts (q05, q25, q50, q75, q95) for each block and industry batch over the years "
        f"{years} and scenarios ({scen}): {blocks}.",
        "",
        "In THIS session (Phase 1), you do NOT deliver the individual numeric component cells yet. Instead, you:",
        "1. Research current US economic data and AI progress as needed using the search tools.",
        "2. Set your scenario probabilities (slow, moderate, rapid, summing to 100).",
        "3. Write a compact, self-contained Shared Model Specification (cell question_id='model_spec') that records "
        "your complete quantitative view so that every independent Phase 2 session produces mutually consistent "
        "forecasts under the exact same assumptions.",
        "",
    ]
    out += _scenario_lines(spec)
    out += _taxonomy_lines(spec)
    rec_lines = _format_record_summary(spec, record)
    if rec_lines:
        out += ["===== 2025 BASELINE SNAPSHOT =====", ""] + rec_lines + [""]
    out += [
        "===== WHAT TO INCLUDE IN model_spec =====",
        "",
        "Keep model_spec compact (roughly 2,000 to 6,000 words, structured cleanly with tables or concise lists) "
        "and self-contained so a Phase 2 session reading ONLY your model_spec and relevant 2025 baselines can "
        "reproduce your intended numbers consistently across all blocks:",
        "- Macro paths by scenario (slow, moderate, rapid) across 2026-2030, 2035, 2040, 2045, 2050: real GDP "
        "growth, inflation (GDP deflator and PCE), labor productivity, TFP, unemployment, LFPR, population, "
        "hours per worker, aggregate labor share.",
        "- Industry groupings/tiers across the 22 industries: expected trajectories for real value added (Q), "
        "value-added price (P), labor productivity (pi), capital input (K), and labor share (lambda) by scenario.",
        "- Occupation groupings/tiers across the 22 occupations: expected trajectories for unemployment (u), "
        "median weekly earnings (omega) and p10/p50/p90/ECI, automation parameters (sA, sM, rA, rM, plus 2025 "
        "starting values sA0, sM0, rA0, rM0), and how occupation shares (sigma) shift within industries.",
        "- Uncertainty / quantile spread parameters (how q05, q25, q75, q95 relate to q50 by variable type, "
        "horizon, and scenario) so intervals stay strictly increasing and within valid bounds.",
        "- Key sources and data points retrieved during research.",
        "",
        "===== DELIVERY =====",
        "",
        "Deliver one cell {question_id: 'model_spec', spec: '<your full specification>'} (via submit_cells or inside "
        "submit_forecast.forecasts), and call submit_forecast ONCE with your scenario_probabilities (percent for slow, "
        "moderate, rapid summing to 100), a short overall rationale, and the key sources you used.",
    ]
    return "\n".join(out), ["model_spec"]


def _format_upstream_medians(
    spec: dict,
    batch: dict,
    saved_forecasts: dict[str, dict],
) -> list[str]:
    """Summarize compact medians of saved upstream cells relevant to `batch`."""
    if not saved_forecasts or batch["baseline"]:
        return []
    key_years = [y for y in ("2026", "2030", "2040", "2050") if y in spec["years"]]
    scenarios = M.scenario_ids(spec)
    every = M.by_id(spec)

    def _med_str(cid: str) -> str | None:
        f = saved_forecasts.get(cid)
        if not f:
            return None
        parts = []
        for s in scenarios:
            vals = []
            for y in key_years:
                q = (f.get(y) or {}).get(s)
                if q and "q50" in q:
                    vals.append(f"{y}:{I._g(q['q50'])}")
            if vals:
                parts.append(f"{s}[{', '.join(vals)}]")
        return f"  {cid}: " + "; ".join(parts) if parts else None

    selected_cids: list[str] = []
    if batch["kind"] == "mix":
        inds = set(batch.get("industries") or [])
        for sym in ("Q", "pi", "h"):
            for iid in inds:
                cid = f"{sym}.{iid}"
                if cid in saved_forecasts:
                    selected_cids.append(cid)
        for o in spec["occupations"]:
            for sym in ("u", "sA", "sM"):
                cid = f"{sym}.{o['id']}"
                if cid in saved_forecasts:
                    selected_cids.append(cid)
    elif batch["id"] in ("capital", "labor", "wages") or batch["id"].startswith("automation."):
        for i in spec["industries"]:
            for sym in ("Q", "P", "pi"):
                cid = f"{sym}.{i['id']}"
                if cid in saved_forecasts:
                    selected_cids.append(cid)
    elif batch["id"] == "checks":
        # Compact aggregate / scalar / representative upstream anchors for cross-checks.
        for cid in ("n", "Pop", "p10", "p50", "p90", "ECI", "C"):
            if cid in saved_forecasts:
                selected_cids.append(cid)
        for i in spec["industries"]:
            for sym in ("Q", "P", "pi", "K", "lambda", "h"):
                cid = f"{sym}.{i['id']}"
                if cid in saved_forecasts:
                    selected_cids.append(cid)
        for o in spec["occupations"]:
            cid = f"u.{o['id']}"
            if cid in saved_forecasts:
                selected_cids.append(cid)

    lines = []
    for cid in selected_cids:
        if cid not in every:
            continue
        row = _med_str(cid)
        if row:
            lines.append(row)
    return lines


def build_batch_prompt(
    spec: dict,
    batch: dict,
    record: dict,
    today: date,
    *,
    phase1_spec: str,
    scenario_probabilities: dict[str, float] | None = None,
    saved_forecasts: dict[str, dict] | None = None,
    only: set[str] | None = None,
) -> tuple[str, list[str]]:
    """Build a self-contained, flat_context-free prompt for one Phase 2 batch.
    -> (prompt, allowed question ids)."""
    want = {cid: p for cid, p in batch_asked(spec, batch).items() if only is None or cid in only}
    why = [(g, d) for g, d in batch["rationales"] if only is None or g in only]
    scen = batch["scenarios"]
    every = M.by_id(spec)
    total_sets = sum(len(p) for p in want.values())

    out = [
        f"Today is {today.isoformat()}.",
        "",
        f"This is Phase 2 batch `{batch['id']}` of the US economy accounting model (22 industries, 22 occupation "
        "groups). You are delivering a focused slice of components consistent with the Shared Model Specification "
        "produced in Phase 1 below. "
        + (f"You are asked for {total_sets} sets of five quantiles across {len(want)} components"
           + (f" and {len(why)} rationales" if why else "")
           + ". Answer every one." if want or why else ""),
    ]
    if only is not None:
        out += ["", "This call completes an earlier attempt of this batch: only the items listed below are still needed."]

    out += ["", "===== SHARED MODEL SPECIFICATION (FROM PHASE 1) =====", ""]
    if scenario_probabilities:
        prob_str = ", ".join(f"{k}: {v:g}%" for k, v in scenario_probabilities.items())
        out += [f"Phase 1 scenario probabilities: {prob_str}.", ""]
    out += [phase1_spec.strip(), ""]

    out += _scenario_lines(spec)
    out += [
        "===== HOW TO ANSWER =====",
        "",
        "Each component is answered with five quantiles: the 5th, 25th, 50th, 75th and 95th percentiles of "
        "your belief (q05, q25, q50, q75, q95), strictly increasing, in the component's unit. "
        "A share is a number between 0 and 1, never 0 or 1 exactly; a percentage is a number of percent.",
        "",
    ]
    if scen:
        out += [
            f"Every future component is asked for each of the years {', '.join(spec['years'])}, and for each "
            f"scenario ({', '.join(scen)}): your forecast assuming that scenario is the one that occurs. "
            "All values are annual: annual totals for output and hours, annual averages of monthly or quarterly "
            "figures for the labor market and wages. An index is relative to the 2025 annual value (1.10 means "
            "10% above 2025).",
            "",
        ]
    if why:
        out += [
            "Each section below ends with its rationale ids. Give a concise rationale (a few sentences) for each, "
            "as a cell {question_id, rationale} in submit_cells, saying what drives your forecasts for that group. "
            "An id names the scenario and the group it covers (e.g. why.slow.mix.retail).",
            "",
        ]
    out += _taxonomy_lines(spec)

    # Relevant 2025 baselines for non-baseline batches
    if not batch["baseline"]:
        ref_lines: list[str] = []
        if batch["kind"] == "mix":
            inds = batch.get("industries") or []
            ref_lines += _format_record_summary(spec, record, include_industries=inds, include_occupations=[], include_scalars=False)
            for iid in inds:
                sig_vals = [
                    f"{o['id']}={I._g(record[f'base.sigma0.{iid}.{o['id']}']['value'])}"
                    for o in spec["occupations"]
                    if f"base.sigma0.{iid}.{o['id']}" in record
                ]
                if sig_vals:
                    ref_lines.append(f"2025 sigma0 for {iid}: " + ", ".join(sig_vals))
        elif batch["id"].startswith("output."):
            ref_lines += _format_record_summary(
                spec, record, include_industries=batch.get("industries") or [], include_occupations=[], include_scalars=False
            )
        elif batch["id"] == "capital":
            ref_lines += _format_record_summary(spec, record, include_occupations=[], include_scalars=False)
        elif batch["id"] == "labor":
            ref_lines += _format_record_summary(spec, record, include_scalars=True)
        elif batch["id"] == "wages":
            ref_lines += _format_record_summary(spec, record, include_industries=[], include_scalars=True)
        elif batch["id"].startswith("automation."):
            ref_lines += _format_record_summary(
                spec, record, include_industries=[], include_occupations=batch.get("occupations") or [], include_scalars=False
            )
        elif batch["id"] == "checks":
            ref_lines += _format_record_summary(spec, record, include_industries=[], include_occupations=[], include_scalars=True)
        if ref_lines:
            out += ["===== RELEVANT 2025 BASELINES =====", ""] + ref_lines + [""]

    upstream_lines = _format_upstream_medians(spec, batch, saved_forecasts or {})
    if upstream_lines:
        out += [
            "===== UPSTREAM SAVED FORECAST MEDIANS (q50) =====",
            "",
            "Medians already saved in earlier Phase 2 batches (keep this batch consistent with them):",
            *upstream_lines,
            "",
        ]

    # Exact components asked in this batch
    if batch["baseline"]:
        out += [
            "===== 2025 BASELINES (THIS BATCH) =====",
            "",
            "Each is asked once, for 2025, under scenario \"base\": forecasts {\"2025\": {\"base\": {q05..q95}}}. "
            "Where an official 2025 figure is published it is given; your quantiles are about the final annual value.",
            "",
        ]
        for t in spec["baselines"]:
            ids = [cid for cid in want if every[cid]["symbol"] == t["symbol"]]
            if not ids:
                continue
            out += [f"--- base.{I._ids(t, spec)}: {t['name']} ---", I._generic(t["text"]), f"Unit: {t['unit']}."]
            given = [f"{cid}: {I._g(record[cid]['value'])}" for cid in ids if cid in record]
            out += (
                ["Official data (" + (record[ids[0]]["source"] if ids[0] in record else "see sources") + "):"] + given
                if given else ["Official data: not offered."]
            )
            out += ["Components in this batch: " + ", ".join(ids), ""]
        totals = [
            f"{k.removeprefix('official.')}: {I._g(v['value'])} ({v['source']})"
            for k, v in record.items()
            if k.startswith("official.")
        ]
        if totals:
            out += ["Official 2025 totals, for reference: " + "; ".join(totals) + ".", ""]
        out += I._rationale_ids([g for g, _ in why if g == "why.base"])
    else:
        for b in spec["blocks"]:
            if b["id"] not in batch["blocks"]:
                continue
            temps = [t for t in spec["components"] if t["block"] == b["id"]]
            ids_b = [cid for cid in want if not cid.startswith("base.") and every[cid]["block"] == b["id"]]
            why_b = [g for g, _ in why if g != "why.base" and g.split(".")[2] == b["id"]]
            if not ids_b and not why_b:
                continue
            out += [f"===== {b['name'].upper()} (THIS BATCH) =====", ""]
            for t in temps:
                ids = [cid for cid in ids_b if every[cid]["symbol"] == t["symbol"]]
                if not ids:
                    continue
                out += [
                    f"--- {I._ids(t, spec)}: {t['name']} ---",
                    I._generic(t["text"]),
                    f"Unit: {t['unit']}. Resolves on: {t['source']}.",
                    "Components in this batch: " + ", ".join(ids),
                    "",
                ]
            if b["id"] == "mix":
                out += ["The occupation shares of one industry should sum to about 1; they are rescaled to sum to 1 exactly.", ""]
            if b["id"] == "automation":
                out += [
                    "The share done by a human alone is 1 minus the two shares; if the two shares sum above 1 they are "
                    "scaled down to sum to 1.",
                    "",
                ]
            out += I._rationale_ids(why_b)

    per_cell = max((len(p) for p in want.values()), default=1)
    out += [
        "===== DELIVERY =====",
        "",
        f"Deliver with submit_cells in small pieces: at most {I.MAX_CELLS_PER_CALL} cells (components or rationales) "
        f"per call, and about {I.SETS_PER_CALL} sets of quantiles"
        + (f", which is {max(1, I.SETS_PER_CALL // per_cell)} components that have {per_cell} sets each" if per_cell > 1 else "")
        + f". A call with more than {I.MAX_CELLS_PER_CALL} cells is refused whole, and a reply that runs past the "
        "output limit is cut off and nothing in it is received, so keep each call well within these sizes. "
        "Do not precompute the entire batch before your first submit_cells call: work out and deliver one small "
        "piece (a few components) per reply so your reasoning and tool call stay well under the per-reply output limit. "
        "Each component comes with every year and scenario it asks for; a later cell for a component replaces "
        "the earlier one. submit_cells saves accepted cells to disk and replies with how many have been received "
        "and what is still missing. Saved cells need not be sent again. "
        "Phase 1 already gathered shared research in the specification above, so only use search tools if you need "
        "a specific fact not covered there. "
        "When nothing is missing for this batch, call submit_forecast ONCE with a short rationale and key sources.",
    ]
    return "\n".join(out), list(want) + [g for g, _ in why]


# ── Atomic Checkpoint Store ──────────────────────────────────────────────────

def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class CheckpointStore:
    """Per-model atomic checkpoint directory for Phase 1 + Phase 2 batches."""

    def __init__(self, root: str | Path, run_id: str, model_key: str):
        self.root = Path(root)
        self.run_id = run_id
        self.model_key = model_key
        self.dir = self.root / run_id / model_key
        self.batches_dir = self.dir / "batches"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.batches_dir.mkdir(parents=True, exist_ok=True)

    @property
    def manifest_path(self) -> Path:
        return self.dir / "manifest.json"

    @property
    def phase1_path(self) -> Path:
        return self.dir / "phase1.json"

    @property
    def spec_md_path(self) -> Path:
        return self.dir / "shared_spec.md"

    def batch_path(self, batch_id: str) -> Path:
        return self.batches_dir / f"{batch_id}.json"

    def write_manifest(self, data: dict) -> None:
        _write_json_atomic(self.manifest_path, data)

    def load_phase1(self) -> dict | None:
        if not self.phase1_path.is_file():
            return None
        try:
            data = json.loads(self.phase1_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def save_phase1(self, data: dict) -> None:
        _write_json_atomic(self.phase1_path, data)
        spec_text = data.get("model_spec")
        if isinstance(spec_text, str) and spec_text.strip():
            tmp = self.spec_md_path.with_suffix(".md.tmp")
            tmp.write_text(spec_text.strip() + "\n", encoding="utf-8")
            os.replace(tmp, self.spec_md_path)

    def load_batch(self, batch_id: str) -> dict | None:
        p = self.batch_path(batch_id)
        if not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def save_batch(self, batch_id: str, data: dict) -> None:
        _write_json_atomic(self.batch_path(batch_id), data)


# ── Forecastd Backend Adapter ────────────────────────────────────────────────

def make_forecastd_runner(
    *,
    client=None,
    project: str = "eeai",
    confirm_over_budget: bool = True,
    explicit_model: bool = True,
    poll_interval: float = 5.0,
    max_poll_interval: float = 30.0,
    trace_dir: str | Path | None = None,
):
    """Return a callable matching `baseline.run(...)` that executes each call
    on `forecast-prod` via `fri-forecastd` (`mode='raw_prompt'`).

    Never touches local API keys or runs forecasts locally.
    """
    from fri_forecaster import harness
    from fri_forecaster.service.client import ForecastClient, load_client_config
    from fri_forecaster.tool_cli import SEARCH_ENV
    from fri_forecaster.tools import BLOCK_ENV

    if client is None:
        cfg = load_client_config()
        client = ForecastClient(
            cfg["api_url"],
            client_id=cfg["client_id"],
            client_secret=cfg["client_secret"],
            jwt_assertion=cfg["jwt_assertion"],
        )

    def _runner(
        model: str,
        prompt: str,
        *,
        workdir: str,
        cell_schema: dict,
        key_fields: list[str],
        allowed_keys: list[str],
        submit_cells: dict | None = None,
        submit_forecast: dict | None = None,
        env: dict | None = None,
        harness_run=None,
        max_turns: int = PHASE_MAX_TURNS,
        timeout: int = PHASE_TIMEOUT,
        flat_context=None,
        **_extra,
    ) -> dict:
        call_tag = os.path.basename(workdir.rstrip("/")) or f"call-{time.time_ns()}"
        search_backend = (env or {}).get(SEARCH_ENV) or "exa"
        blocked_raw = (env or {}).get(BLOCK_ENV) or ""
        blocked_patterns = [p.strip() for p in blocked_raw.replace(",", "\n").splitlines() if p.strip()]

        ensemble: dict[str, Any] = {"rule": "explicit", "models": [model], "require_all_keys": True} if explicit_model else {
            "rule": "rule_b", "k": 1, "require_all_keys": False,
        }
        job_spec: dict[str, Any] = {
            "schema_version": "1",
            "project": project,
            "title": f"EEAI phase-split {call_tag}"[:300],
            "mode": "raw_prompt",
            "ensemble": ensemble,
            "research": {
                "backend": search_backend,
                "min_research": 0,
                "block_url_patterns": blocked_patterns,
            },
            "execution": {
                "batch_mode": "batched",
                "max_turns": int(max_turns),
                "per_call_timeout_sec": int(timeout),
                "max_retries": 1,
                "confirm_over_budget": bool(confirm_over_budget),
            },
            "prompt": prompt,
            "cell_schema": cell_schema,
            "key_fields": list(key_fields),
            "allowed_keys": list(allowed_keys),
            "submit_forecast": submit_forecast,
            **({"submit_cells": submit_cells} if submit_cells is not None else {}),
            **({"flat_context": flat_context} if flat_context is not None else {}),
        }

        submitted = client.submit(job_spec, confirm_over_budget=confirm_over_budget)
        job_id = submitted["job_id"]
        info = client.wait_for_job(job_id, poll_interval=poll_interval, max_poll_interval=max_poll_interval)
        result = client.result(job_id)

        out_dir = Path(trace_dir or workdir)
        out_dir.mkdir(parents=True, exist_ok=True)
        events_text = ""
        try:
            raw_events = client.artifact(job_id, "events.jsonl")
            events_text = raw_events.decode("utf-8", errors="replace")
            (out_dir / f"{job_id}.events.jsonl").write_text(events_text, encoding="utf-8")
        except Exception:
            pass

        evidence_list: list[dict] = []
        try:
            raw_ev = client.artifact(job_id, "evidence.json")
            ev_json = json.loads(raw_ev.decode("utf-8"))
            if isinstance(ev_json, list):
                evidence_list = ev_json
            elif isinstance(ev_json, dict):
                for v in ev_json.values():
                    if isinstance(v, list):
                        evidence_list.extend(v)
        except Exception:
            pass

        model_entries = result.get("models") or []
        if isinstance(model_entries, dict):
            model_entry = next(iter(model_entries.values()), {})
        else:
            model_entry = model_entries[0] if model_entries else {}

        cells = model_entry.get("cells") or {}
        answer = model_entry.get("answer") or {}
        usage = dict(model_entry.get("usage") or {})
        if events_text:
            parsed_ev, parsed_usage = harness.parse_events(events_text.splitlines())
            if not evidence_list and parsed_ev:
                evidence_list = parsed_ev
            for k in ("turns", "input_tokens", "output_tokens", "cached_tokens", "cost_usd", "api_error",
                      "refusals", "refused", "refusal_details", "input_transformations",
                      "research_ok", "research_failed"):
                if k in parsed_usage and (k not in usage or usage[k] in (None, 0, 0.0, False)):
                    usage[k] = parsed_usage[k]
        if "cost_usd" not in usage or not usage["cost_usd"]:
            usage["cost_usd"] = float(model_entry.get("cost_usd") or info.get("total_cost_usd") or 0.0)
        if "research_cost_usd" not in usage or not usage["research_cost_usd"]:
            usage["research_cost_usd"] = float(model_entry.get("research_cost_usd") or 0.0)
        usage["forecastd_job_id"] = job_id
        usage["forecastd_status"] = info.get("status")
        fatal = model_entry.get("error") if model_entry.get("status") not in ("succeeded", None) else None
        if fatal:
            usage["fatal"] = fatal
        return {
            "rc": 0 if info.get("status") == "succeeded" else 1,
            "cells": cells,
            "answer": answer,
            "evidence": evidence_list,
            "usage": usage,
            "delivery": {"forecastd_job_id": job_id, "cells_received": len(cells)},
            "fatal": fatal,
            "trace": str(out_dir / f"{job_id}.events.jsonl") if events_text else None,
        }

    return _runner


# ── Phase 1 + Phase 2 Execution ──────────────────────────────────────────────

def _default_call_runner(
    model: str,
    prompt: str,
    *,
    workdir: str,
    cell_schema: dict,
    key_fields: list[str],
    allowed_keys: list[str],
    submit_cells: dict | None = None,
    submit_forecast: dict | None = None,
    env: dict | None = None,
    harness_run=None,
    max_turns: int = PHASE_MAX_TURNS,
    timeout: int = PHASE_TIMEOUT,
    flat_context=None,
) -> dict:
    from fri_forecaster import baseline
    return baseline.run(
        model,
        prompt,
        workdir=workdir,
        cell_schema=cell_schema,
        key_fields=key_fields,
        allowed_keys=allowed_keys,
        submit_cells=submit_cells,
        submit_forecast=submit_forecast,
        env=env,
        harness_run=harness_run,
        max_turns=max_turns,
        timeout=timeout,
        flat_context=flat_context,
    )


def _extract_refusal_details(usage: dict, batch_id: str, attempt: int) -> list[dict]:
    out = []
    for item in usage.get("refusal_details") or []:
        if isinstance(item, dict):
            out.append({"batch": batch_id, "attempt": attempt, **item})
    return out


def run_phase1(
    member: dict,
    spec: dict,
    record: dict,
    today: date,
    ckpt: CheckpointStore,
    *,
    base_workdir: str,
    env: dict | None = None,
    retries: int = 1,
    harness_run=None,
    call_runner=None,
    force: bool = False,
) -> dict:
    """Run (or resume from checkpoint) Phase 1: research + shared model spec + scenario probabilities."""
    if not force:
        existing = ckpt.load_phase1()
        if existing and existing.get("status") == "complete" and existing.get("model_spec") and existing.get("scenario_probabilities"):
            return existing

    runner = call_runner or _default_call_runner
    submit_cells, submit_forecast = phase1_tools(spec)
    prompt, keys = build_phase1_prompt(spec, record, today)
    prompts, usage, evidence, answers, refusal_details = [], [], [], [], []
    probabilities, prob_problems, model_spec = None, [], ""
    attempts = 0

    while True:
        attempts += 1
        prompts.append({
            "call": "phase1",
            "attempt": attempts,
            "prompt": prompt,
            "sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        })
        res = runner(
            member["model"],
            prompt,
            workdir=os.path.join(base_workdir, f"{member['key']}-phase1-{time.time_ns()}"),
            cell_schema=phase1_cell_schema(),
            key_fields=["question_id"],
            allowed_keys=keys,
            submit_cells=submit_cells,
            submit_forecast=submit_forecast,
            env=env,
            harness_run=harness_run,
            max_turns=PHASE1_MAX_TURNS,
            timeout=PHASE_TIMEOUT,
            flat_context=None,
        )
        u = res.get("usage") or {}
        usage.append(u)
        refusal_details.extend(_extract_refusal_details(u, "phase1", attempts))
        evidence += [{k: e.get(k) for k in ("tool", "args", "result")} for e in res.get("evidence") or []]
        answer = res.get("answer") or {}
        answers.append({
            "call": "phase1",
            "rationale": answer.get("rationale"),
            "key_sources": answer.get("key_sources"),
            "delivery": res.get("delivery"),
        })
        if probabilities is None:
            probabilities, prob_problems = I.clean_probabilities(spec, answer)
        cells = res.get("cells") or {}
        spec_cell = cells.get("model_spec") or {}
        candidate_spec = spec_cell.get("spec") if isinstance(spec_cell, dict) else None
        if not (isinstance(candidate_spec, str) and candidate_spec.strip()):
            # Fallback if a model delivered the spec inside rationale when no cell arrived.
            r_text = answer.get("rationale")
            if isinstance(r_text, str) and len(r_text.strip()) >= 100:
                candidate_spec = r_text.strip()
        if isinstance(candidate_spec, str) and candidate_spec.strip():
            model_spec = candidate_spec.strip()

        if (probabilities is not None and model_spec) or attempts > retries:
            break
        print(f"  retry {member['label']:16} phase1 attempt {attempts}: "
              f"probs={'ok' if probabilities else 'missing'}, spec={len(model_spec)} chars", flush=True)

    complete = bool(probabilities is not None and model_spec)
    state = {
        "batch_id": "phase1",
        "status": "complete" if complete else "incomplete",
        "scenario_probabilities": probabilities,
        "probability_problems": prob_problems,
        "model_spec": model_spec,
        "answers": answers,
        "prompts": prompts,
        "usage": usage,
        "evidence": evidence,
        "refusal_details": refusal_details,
        "cost_usd": round(sum(float(u.get("cost_usd") or 0.0) for u in usage), 6),
        "research_cost_usd": round(sum(float(u.get("research_cost_usd") or 0.0) for u in usage), 6),
        "attempts": attempts,
        "completed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    ckpt.save_phase1(state)
    if not complete:
        raise RuntimeError(
            f"phase1 incomplete after {attempts} attempt(s): "
            f"probabilities={'ok' if probabilities else prob_problems}, spec_chars={len(model_spec)}"
        )
    return state


def run_batch(
    member: dict,
    spec: dict,
    batch: dict,
    record: dict,
    today: date,
    ckpt: CheckpointStore,
    *,
    phase1_spec: str,
    scenario_probabilities: dict[str, float] | None,
    saved_forecasts: dict[str, dict],
    base_workdir: str,
    env: dict | None = None,
    retries: int = 1,
    harness_run=None,
    call_runner=None,
    force: bool = False,
) -> dict:
    """Run (or resume from checkpoint) one Phase 2 batch with flat_context OFF."""
    bid = batch["id"]
    pairs = batch_asked(spec, batch)
    want = sum(len(p) for p in pairs.values())
    if not force:
        existing = ckpt.load_batch(bid)
        if existing and existing.get("status") == "complete":
            return existing

    runner = call_runner or _default_call_runner
    every = M.by_id(spec)
    call_like = {"probabilities": False}
    submit_cells, submit_forecast = I.tools(spec, call_like)

    # Carry forward any partial progress from a prior incomplete checkpoint of this batch!
    prior = None if force else ckpt.load_batch(bid)
    forecasts: dict[str, dict] = dict((prior or {}).get("forecasts") or {})
    why: dict[str, str] = dict((prior or {}).get("rationales") or {})
    problems: dict[str, list[str]] = dict((prior or {}).get("problems") or {})
    prompts: list[dict] = list((prior or {}).get("prompts") or [])
    usage: list[dict] = list((prior or {}).get("usage") or [])
    evidence: list[dict] = list((prior or {}).get("evidence") or [])
    answers: list[dict] = list((prior or {}).get("answers") or [])
    refusal_details: list[dict] = list((prior or {}).get("refusal_details") or [])

    def _missing_state():
        have = {
            cid: sum(1 for y, s in pairs[cid] if s in (forecasts.get(cid, {}).get(y) or {}))
            for cid in pairs
        }
        got_n = sum(have.values())
        miss_cids = [cid for cid in pairs if have[cid] < len(pairs[cid])]
        miss_why = [g for g, _ in batch["rationales"] if g not in why]
        return got_n, miss_cids, miss_why

    got_n, miss_cids, miss_why = _missing_state()
    only: set[str] | None = (set(miss_cids) | set(miss_why)) if (prior and (got_n > 0 or why)) else None
    attempts = 0

    while True:
        attempts += 1
        prompt, keys = build_batch_prompt(
            spec,
            batch,
            record,
            today,
            phase1_spec=phase1_spec,
            scenario_probabilities=scenario_probabilities,
            saved_forecasts=saved_forecasts,
            only=only,
        )
        prompts.append({
            "call": bid,
            "attempt": attempts,
            "prompt": prompt,
            "sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        })
        res = runner(
            member["model"],
            prompt,
            workdir=os.path.join(base_workdir, f"{member['key']}-{bid}-{time.time_ns()}"),
            cell_schema=I.cell_schema(spec),
            key_fields=["question_id"],
            allowed_keys=keys,
            submit_cells=submit_cells,
            submit_forecast=submit_forecast,
            env=env,
            harness_run=harness_run,
            max_turns=PHASE_MAX_TURNS,
            timeout=PHASE_TIMEOUT,
            flat_context=None,
        )
        u = res.get("usage") or {}
        usage.append(u)
        refusal_details.extend(_extract_refusal_details(u, bid, attempts))
        if res.get("fatal"):
            print(f"  stopped {member['label']:16} {bid} attempt {attempts}: {str(res['fatal'])[:300]}", flush=True)
        evidence += [{k: e.get(k) for k in ("tool", "args", "result")} for e in res.get("evidence") or []]
        cells = res.get("cells") or {}
        for cid in keys:
            if cid.startswith("why."):
                text = (cells.get(cid) or {}).get("rationale")
                if isinstance(text, str) and text.strip():
                    why[cid] = text.strip()
                continue
            if cid not in cells:
                problems.setdefault(cid, ["not delivered"])
                continue
            got, probs = I.clean_cell(spec, every[cid], cells[cid], pairs[cid])
            for y, by_s in got.items():
                forecasts.setdefault(cid, {}).setdefault(y, {}).update(by_s)
            problems[cid] = probs
        answer = res.get("answer") or {}
        answers.append({
            "call": bid,
            "rationale": answer.get("rationale"),
            "key_sources": answer.get("key_sources"),
            "delivery": res.get("delivery"),
        })

        got_n, miss_cids, miss_why = _missing_state()
        complete = got_n >= COMPLETE * want and not miss_why

        # Checkpoint after every attempt so partial progress is never lost!
        state = {
            "batch_id": bid,
            "stage": batch["stage"],
            "status": "complete" if complete else "incomplete",
            "values": got_n,
            "values_asked": want,
            "missing_components": miss_cids,
            "missing_rationales": miss_why,
            "forecasts": forecasts,
            "rationales": why,
            "problems": problems,
            "answers": answers,
            "prompts": prompts,
            "usage": usage,
            "evidence": evidence,
            "refusal_details": refusal_details,
            "cost_usd": round(sum(float(x.get("cost_usd") or 0.0) for x in usage), 6),
            "research_cost_usd": round(sum(float(x.get("research_cost_usd") or 0.0) for x in usage), 6),
            "attempts": (prior or {}).get("attempts", 0) + attempts,
            "completed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        ckpt.save_batch(bid, state)

        if complete or attempts > retries or not (miss_cids or miss_why):
            return state
        print(f"  retry {member['label']:16} {bid} attempt {attempts}: {got_n}/{want} sets, "
              f"{len(miss_cids)} missing components, {len(miss_why)} missing rationales", flush=True)
        only = set(miss_cids) | set(miss_why)


def assemble_rows(
    member: dict,
    spec: dict,
    record: dict,
    today: date,
    run_id: str,
    phase1: dict,
    batch_results: list[dict],
    *,
    search: str,
    blocked: list[str],
    panel: dict | None = None,
    synthetic: bool = False,
) -> list[dict]:
    """Assemble Phase 1 + Phase 2 batch checkpoints into the exact JSONL row format
    expected by `eeai model simulate`, `detailed`, `export`, and `build`."""
    from fri_forecaster import baseline

    every = M.by_id(spec)
    forecasts: dict[str, dict] = {}
    problems: dict[str, list[str]] = {}
    why: dict[str, str] = {}
    answers = list(phase1.get("answers") or [])
    prompts = list(phase1.get("prompts") or [])
    usage = list(phase1.get("usage") or [])
    evidence = list(phase1.get("evidence") or [])
    refusal_details = list(phase1.get("refusal_details") or [])
    attempts_by: dict[str, int] = {"phase1": int(phase1.get("attempts") or 1)}

    for bres in batch_results:
        bid = bres["batch_id"]
        attempts_by[bid] = int(bres.get("attempts") or 1)
        for cid, by_y in (bres.get("forecasts") or {}).items():
            for y, by_s in by_y.items():
                forecasts.setdefault(cid, {}).setdefault(y, {}).update(by_s)
        for cid, probs in (bres.get("problems") or {}).items():
            problems[cid] = probs
        why.update(bres.get("rationales") or {})
        answers.extend(bres.get("answers") or [])
        prompts.extend(bres.get("prompts") or [])
        usage.extend(bres.get("usage") or [])
        evidence.extend(bres.get("evidence") or [])
        refusal_details.extend(bres.get("refusal_details") or [])

    values = sum(len(ps) for f in forecasts.values() for ps in f.values())
    if not values:
        raise RuntimeError(f"no forecasts after {sum(attempts_by.values())} phase-split call(s)")
    hits = sum(len((e.get("result") or {}).get("results") or []) for e in evidence if e.get("tool") == "web_search")
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    call: dict[str, Any] = {
        "search": search,
        "scenario_probabilities": phase1.get("scenario_probabilities"),
        "probability_problems": phase1.get("probability_problems") or [],
        "rationales": why,
        "answers": answers,
        "evidence": evidence,
        "search_hits": hits,
        "grounded": hits > 0,
        "usage": usage,
        "cost_usd": round(sum(float(u.get("cost_usd") or 0.0) for u in usage), 6),
        "research_cost_usd": round(sum(float(u.get("research_cost_usd") or 0.0) for u in usage), 6),
        "attempts": attempts_by,
        "values": values,
        "values_asked": M.n_sets(spec),
        "split": "phase",
        "prompts": prompts,
        "system_prompt": baseline.SYSTEM,
        "reasoning": member.get("reasoning"),
        "blocked_urls": list(blocked),
        "max_turns": PHASE_MAX_TURNS,
        "timeout": PHASE_TIMEOUT,
        "record": "placeholder" if any("PLACEHOLDER" in v["source"] for v in record.values()) else "data/model/baselines.csv",
        "phase1_spec": phase1.get("model_spec"),
        **({"refusal_details": refusal_details} if refusal_details else {}),
    }
    rows = []
    for i, cid in enumerate(every):
        rows.append({
            "run_id": run_id,
            "run_date": today.isoformat(),
            "elicited_at": stamp,
            "experiment": config.MODEL_EXPERIMENT,
            "condition": config.CONDITION,
            "instrument": spec["instrument"],
            "model": member["model"],
            "key": member["key"],
            "label": member["label"],
            "question_id": cid,
            "forecasts": forecasts.get(cid, {}),
            "problems": problems.get(cid, []),
            "panel": panel,
            "call_id": f"{run_id}:{member['key']}",
            **({"synthetic": True} if synthetic else {}),
            "call": call if i == 0 else None,
        })
    return rows


def ask_phase_split(
    member: dict,
    spec: dict,
    record: dict,
    today: date,
    run_id: str,
    *,
    panel: dict | None = None,
    retries: int = 1,
    harness_run=None,
    call_runner=None,
    env: dict | None = None,
    synthetic: bool = False,
    checkpoint_dir: str | Path | None = None,
    batch_workers: int = 4,
    only_batches: list[str] | None = None,
    force: bool = False,
) -> list[dict]:
    """Run the full Phase 1 -> Phase 2 staged pipeline for one model with atomic
    per-batch checkpointing and clean resume.

    If `only_batches` is specified (e.g. ['phase1', 'output.01', 'mix.01'] for a
    smoke test), runs only Phase 1 plus the requested Phase 2 batches (in stage order),
    checkpointing each, and returns assembled rows covering what was completed.
    """
    from fri_forecaster.tool_cli import SEARCH_ENV, search_name
    from . import run as mrun

    search = (env or {}).get(SEARCH_ENV) or search_name()
    full_env, blocked = mrun._blocked(dict(env or {}, **{SEARCH_ENV: search}))
    base = os.environ.get("EEAI_PI_DIR") or os.path.join(tempfile.gettempdir(), "eeai-pi")
    ckpt_root = Path(checkpoint_dir) if checkpoint_dir else Path(base) / "checkpoints"
    ckpt = CheckpointStore(ckpt_root, run_id, member["key"])

    batches = plan_batches(spec)
    valid_ids = {"phase1"} | {b["id"] for b in batches}
    if only_batches is not None:
        unknown = [b for b in only_batches if b not in valid_ids]
        if unknown:
            raise ValueError(f"unknown batch id(s): {unknown}; valid: {sorted(valid_ids)}")
        selected_set = set(only_batches)
        selected_batches = [b for b in batches if b["id"] in selected_set]
    else:
        selected_batches = batches

    ckpt.write_manifest({
        "run_id": run_id,
        "run_date": today.isoformat(),
        "instrument": spec["instrument"],
        "model": member["model"],
        "key": member["key"],
        "label": member["label"],
        "split": "phase",
        "batches": [b["id"] for b in batches],
        "selected_batches": [b["id"] for b in selected_batches],
    })

    # Phase 1
    phase1 = run_phase1(
        member,
        spec,
        record,
        today,
        ckpt,
        base_workdir=base,
        env=full_env,
        retries=retries,
        harness_run=harness_run,
        call_runner=call_runner,
        force=force,
    )

    # Preload any already-checkpointed upstream forecasts so subset / resume runs
    # always see upstream medians.
    saved_forecasts: dict[str, dict] = {}
    for b in batches:
        prev = ckpt.load_batch(b["id"])
        if prev and prev.get("forecasts"):
            for cid, by_y in prev["forecasts"].items():
                for y, by_s in by_y.items():
                    saved_forecasts.setdefault(cid, {}).setdefault(y, {}).update(by_s)

    # Phase 2: execute stage by stage, parallelizing independent batches within each stage.
    results_by_id: dict[str, dict] = {}
    stages = sorted({b["stage"] for b in selected_batches})
    for stage in stages:
        stage_batches = [b for b in selected_batches if b["stage"] == stage]
        snapshot_forecasts = {k: dict(v) for k, v in saved_forecasts.items()}
        max_w = max(1, min(int(batch_workers or 1), len(stage_batches)))

        def _exec(b):
            return run_batch(
                member,
                spec,
                b,
                record,
                today,
                ckpt,
                phase1_spec=phase1["model_spec"],
                scenario_probabilities=phase1.get("scenario_probabilities"),
                saved_forecasts=snapshot_forecasts,
                base_workdir=base,
                env=full_env,
                retries=retries,
                harness_run=harness_run,
                call_runner=call_runner,
                force=force,
            )

        if max_w == 1:
            stage_res = [_exec(b) for b in stage_batches]
        else:
            stage_res = []
            with cf.ThreadPoolExecutor(max_workers=max_w) as pool:
                futs = {pool.submit(_exec, b): b for b in stage_batches}
                for fut in cf.as_completed(futs):
                    stage_res.append(fut.result())

        for bres in stage_res:
            results_by_id[bres["batch_id"]] = bres
            for cid, by_y in (bres.get("forecasts") or {}).items():
                for y, by_s in by_y.items():
                    saved_forecasts.setdefault(cid, {}).setdefault(y, {}).update(by_s)

    # Include all checkpointed batches (preserving canonical batch order) when assembling rows.
    ordered_results: list[dict] = []
    for b in batches:
        if b["id"] in results_by_id:
            ordered_results.append(results_by_id[b["id"]])
        elif only_batches is None:
            prev = ckpt.load_batch(b["id"])
            if prev:
                ordered_results.append(prev)

    if not ordered_results:
        # Phase-1-only run: return metadata row with empty forecasts instead of raising.
        return [{
            "run_id": run_id,
            "run_date": today.isoformat(),
            "elicited_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "experiment": config.MODEL_EXPERIMENT,
            "condition": config.CONDITION,
            "instrument": spec["instrument"],
            "model": member["model"],
            "key": member["key"],
            "label": member["label"],
            "question_id": "phase1",
            "forecasts": {},
            "problems": [],
            "panel": panel,
            "call_id": f"{run_id}:{member['key']}",
            **({"synthetic": True} if synthetic else {}),
            "call": {
                "search": search,
                "scenario_probabilities": phase1.get("scenario_probabilities"),
                "probability_problems": phase1.get("probability_problems") or [],
                "rationales": {},
                "answers": phase1.get("answers") or [],
                "evidence": phase1.get("evidence") or [],
                "search_hits": sum(
                    len((e.get("result") or {}).get("results") or [])
                    for e in phase1.get("evidence") or []
                    if e.get("tool") == "web_search"
                ),
                "grounded": True,
                "usage": phase1.get("usage") or [],
                "cost_usd": phase1.get("cost_usd") or 0.0,
                "attempts": {"phase1": int(phase1.get("attempts") or 1)},
                "values": 0,
                "values_asked": M.n_sets(spec),
                "split": "phase",
                "prompts": phase1.get("prompts") or [],
                "phase1_spec": phase1.get("model_spec"),
            },
        }]

    return assemble_rows(
        member,
        spec,
        record,
        today,
        run_id,
        phase1,
        ordered_results,
        search=search,
        blocked=blocked,
        panel=panel,
        synthetic=synthetic,
    )
