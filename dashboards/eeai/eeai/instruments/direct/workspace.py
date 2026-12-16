"""Forecast-in-Environment workspace mode for the EEAI survey dashboard.

In workspace mode, neither the EEAI survey body, nor historical FRED series, nor
any optional prior forecasts/rationales are dumped into the prompt. Instead, each
panel member works in an isolated workspace directory containing:

- `README.md` (read-only): short workspace orientation & submission steps
- `survey.md` (read-only): open EEAI survey wording, AI scenarios, questions,
  resolution rules, and historical series
- `survey.json` (read-only): machine-readable survey specification (open Part 1
  items, open questions, horizons, scenarios, required percentiles, and bounds)
- `history.csv` (read-only): historical series table (`series,date,value`) for
  quantitative analysis in `run_python`
- `validate.py` (read-only): stdlib-only validator invoked via sandboxed
  `run_python` and wired into `submit_validator` to gate `submit_forecast`
- `forecast.json` (writable): pre-populated JSON template matching EEAI's exact
  Part 1 + economic question schema
- `prior_history/` (read-only, optional): mounted via `fri_forecaster.prior_history`
  only when `history_scope` is explicitly set to `"ensemble"` or `"self"`
  (absent in default live `"none"` blind runs)
"""
from __future__ import annotations

import csv
from datetime import date
import hashlib
import io
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from fri_forecaster import prior_history, workspace as ws_mod
from fri_forecaster.service import schema as service_schema

from ... import config
from ...outcomes import past_values
from . import instrument, questions as S

README_FILE = "README.md"
SURVEY_MD_FILE = "survey.md"
SURVEY_JSON_FILE = "survey.json"
HISTORY_CSV_FILE = "history.csv"
VALIDATE_SCRIPT = "validate.py"
FORECAST_FILE = "forecast.json"

BASE_READONLY = (
    README_FILE,
    SURVEY_MD_FILE,
    SURVEY_JSON_FILE,
    HISTORY_CSV_FILE,
    VALIDATE_SCRIPT,
)
DEFAULT_MAX_TURNS = 150
DEFAULT_PYTHON_TIMEOUT = ws_mod.DEFAULT_PYTHON_TIMEOUT
MAX_SEED_BYTES = service_schema.MAX_WORKSPACE_SEED_BYTES


VALIDATOR_SOURCE = '''#!/usr/bin/env python3
"""Standalone stdlib validator for EEAI workspace `forecast.json` submissions."""
import json
import math
from pathlib import Path
import sys

PERCENTILE_ORDER = ("p10", "p50", "p90")


def _is_finite_number(val) -> bool:
    return type(val) in (int, float) and math.isfinite(val)


def validate_workspace(forecast_path: Path, survey_path: Path) -> list[str]:
    problems: list[str] = []
    if not survey_path.is_file():
        return [f"missing read-only survey specification: {survey_path}"]
    try:
        survey = json.loads(survey_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"failed to read {survey_path}: {exc}"]

    if not forecast_path.is_file():
        return [f"missing forecast file: {forecast_path}"]
    try:
        response = json.loads(forecast_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"invalid JSON in {forecast_path}: {exc}"]

    if not isinstance(response, dict):
        return ["forecast.json must be a JSON object with 'part1' and 'questions'"]

    extra_top = sorted(set(response) - {"part1", "questions"})
    if extra_top:
        problems.append(f"unexpected top-level key(s) in forecast.json: {extra_top}")

    part1 = response.get("part1")
    questions = response.get("questions")
    if not isinstance(part1, dict):
        problems.append("forecast.json 'part1' must be a JSON object")
        part1 = {}
    if not isinstance(questions, dict):
        problems.append("forecast.json 'questions' must be a JSON object")
        questions = {}

    # ── Part 1: AI progress ──────────────────────────────────────────────────
    expected_part1 = {str(p["id"]): p for p in (survey.get("part1") or [])}
    missing_p1 = sorted(set(expected_part1) - set(part1))
    extra_p1 = sorted(set(part1) - set(expected_part1))
    if missing_p1:
        problems.append(f"missing part1 item(s): {missing_p1}")
    if extra_p1:
        problems.append(f"unexpected part1 item(s): {extra_p1}")

    for pid, spec in expected_part1.items():
        if pid not in part1:
            continue
        raw = part1[pid]
        kind = spec.get("kind")
        if kind in ("probabilities", "allocation"):
            fields = list(spec.get("fields") or [])
            target_sum = spec.get("sum", 100)
            if not isinstance(raw, dict):
                problems.append(f"part1.{pid}: must be an object with keys {fields}")
                continue
            if set(raw) != set(fields):
                problems.append(f"part1.{pid}: requires exact keys {fields}, got {sorted(raw)}")
                continue
            vals = []
            bad = False
            for fname in fields:
                v = raw[fname]
                if not _is_finite_number(v) or not (0 <= v <= 100):
                    problems.append(f"part1.{pid}.{fname}: must be a number in [0, 100] (got {v!r})")
                    bad = True
                else:
                    vals.append(float(v))
            if not bad and abs(sum(vals) - target_sum) > 1:
                problems.append(f"part1.{pid}: sums to {sum(vals):g}, must sum to {target_sum}")
        else:
            if not _is_finite_number(raw) or not (0 <= raw <= 100):
                problems.append(f"part1.{pid}: must be a number in [0, 100] (got {raw!r})")

    # ── Economic outcomes ────────────────────────────────────────────────────
    scenarios = [str(s) for s in (survey.get("scenarios") or [])]
    expected_qmap = {str(q["id"]): q for q in (survey.get("questions") or [])}
    missing_qids = sorted(set(expected_qmap) - set(questions))
    extra_qids = sorted(set(questions) - set(expected_qmap))
    if missing_qids:
        problems.append(f"missing question(s): {missing_qids}")
    if extra_qids:
        problems.append(f"unexpected question(s): {extra_qids}")

    for qid, qspec in expected_qmap.items():
        if qid not in questions:
            continue
        entry = questions[qid]
        if not isinstance(entry, dict):
            problems.append(f"questions.{qid}: must be an object with 'forecasts' and 'rationale'")
            continue
        extra_entry = sorted(set(entry) - {"forecasts", "rationale"})
        if extra_entry:
            problems.append(f"questions.{qid}: unexpected key(s) {extra_entry}")
        rationale = entry.get("rationale")
        if not isinstance(rationale, str) or not rationale.strip():
            problems.append(f"questions.{qid}: requires a non-empty string rationale")
        forecasts = entry.get("forecasts")
        if not isinstance(forecasts, dict):
            problems.append(f"questions.{qid}: 'forecasts' must be a JSON object")
            continue

        expected_horizons = [str(h) for h in (qspec.get("horizons") or [])]
        missing_h = sorted(set(expected_horizons) - set(forecasts))
        extra_h = sorted(set(forecasts) - set(expected_horizons))
        if missing_h:
            problems.append(f"questions.{qid}: missing horizon(s) {missing_h}")
        if extra_h:
            problems.append(f"questions.{qid}: unexpected horizon(s) {extra_h}")

        lo, hi = qspec["bounds"]
        req_pcts = qspec.get("required_percentiles") or {}

        for h in expected_horizons:
            if h not in forecasts:
                continue
            by_scen = forecasts[h]
            if not isinstance(by_scen, dict):
                problems.append(f"questions.{qid}.{h}: must be an object keyed by scenario {scenarios}")
                continue
            missing_s = sorted(set(scenarios) - set(by_scen))
            extra_s = sorted(set(by_scen) - set(scenarios))
            if missing_s:
                problems.append(f"questions.{qid}.{h}: missing scenario(s) {missing_s}")
            if extra_s:
                problems.append(f"questions.{qid}.{h}: unexpected scenario(s) {extra_s}")

            for s in scenarios:
                if s not in by_scen:
                    continue
                cell = by_scen[s]
                want_p = list(req_pcts.get(s) or ["p50"])
                if not isinstance(cell, dict):
                    problems.append(f"questions.{qid}.{h}.{s}: must be an object with keys {want_p}")
                    continue
                if set(cell) != set(want_p):
                    problems.append(
                        f"questions.{qid}.{h}.{s}: requires exact keys {want_p}, got {sorted(cell)}"
                    )
                    continue
                vals_by_p = {}
                bad_num = False
                for p in want_p:
                    v = cell[p]
                    if not _is_finite_number(v):
                        problems.append(f"questions.{qid}.{h}.{s}.{p}: must be a finite number (got {v!r})")
                        bad_num = True
                    elif not (lo <= v <= hi):
                        problems.append(f"questions.{qid}.{h}.{s}.{p}: {v:g} is outside [{lo:g}, {hi:g}]")
                        bad_num = True
                    else:
                        vals_by_p[p] = float(v)
                if bad_num:
                    continue
                ordered = [vals_by_p[p] for p in PERCENTILE_ORDER if p in vals_by_p]
                if ordered != sorted(ordered):
                    problems.append(
                        f"questions.{qid}.{h}.{s}: percentiles must be non-decreasing ({vals_by_p})"
                    )

    return problems


def main(argv: list[str]) -> int:
    as_json = "--json" in argv
    positional = [a for a in argv if not a.startswith("-")]
    forecast_path = Path(positional[0]) if positional else Path("forecast.json")
    survey_path = Path(positional[1]) if len(positional) > 1 else Path("survey.json")
    problems = validate_workspace(forecast_path, survey_path)
    if as_json:
        print(json.dumps({"ok": not problems, "problems": problems}, ensure_ascii=False))
    elif problems:
        for p in problems:
            print(f"ERROR: {p}")
    else:
        print("OK: forecast.json is complete and valid.")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
'''


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def build_survey_md(survey: Mapping[str, Any], history: Mapping[str, Sequence[tuple[str, float]]], today: date) -> str:
    """Render the complete read-only `survey.md` using the survey's exact wording."""
    sc = survey["scenarios"]
    qs = survey["questions"]
    out = [
        f"Today is {today.isoformat()}.",
        "",
        f"Below are {len(survey['part1'])} questions about AI progress and {len(qs)} forecasting questions "
        "about the U.S. economy, each asked at several dates, unconditionally and under three scenarios "
        "for AI progress. Answer all of them.",
        "",
        "===== AI SCENARIOS =====",
        "",
        sc["preamble"],
        "",
    ]
    for s in sc["items"]:
        out += [f"--- {s['id']}: {s['label']} ---"]
        out += [f"{i['name']}: {i['text']}" for i in s["indicators"]]
        out += [""]
    if sc.get("footnote"):
        out += [f"Note on Level-5 autonomy: {sc['footnote']}", ""]

    out += ["===== AI PROGRESS =====", ""]
    for p in survey["part1"]:
        out += [f"--- {p['id']} ({p['title']}) ---", p["text"]]
        if p.get("details"):
            out += ["", p["details"]]
        if p["kind"] in ("probabilities", "allocation"):
            out += ["", f"Answer: one number of percent for each of {', '.join(p['fields'])}, summing to {p['sum']}."]
        else:
            out += ["", "Answer: a probability in percent, 0 to 100."]
        out += [""]

    if not qs:
        out.append(
            f"Write your AI progress answers into `{FORECAST_FILE}`, validate with `run_python(script=\"{VALIDATE_SCRIPT}\")`, "
            "and then call `submit_forecast` with your summary rationale and key sources."
        )
        return "\n".join(out) + "\n"

    ins = survey["instructions"]
    out += [
        "===== ECONOMIC OUTCOMES =====",
        "",
        ins["percentiles"],
        "",
        ins["conditional"],
        "",
        "Scenario ids: " + ", ".join(S.scenario_ids(survey)) + ". "
        "Give every value in the question's unit; a percentage is a number of percent (4.2 for 4.2%), "
        "not a fraction.",
        "",
        f"Rationale, for each question: {ins['rationale']}",
        "",
    ]
    category = None
    for q in qs:
        if q["category"] != category:
            category = q["category"]
            out += [f"== {category} ==", ""]
        out += [f"--- {q['id']} ({q['title']}) ---"]
        if q.get("preamble"):
            out += [q["preamble"], ""]
        out += [q["stem"]] + [f"- {h['id']}: {h['text']}" for h in S.horizons(q, today)]
        out += [f"Unit: {q['unit']}. {instrument._asks(survey, q)}", "", q["details"], ""]
        if survey["instrument"] in ("eeai-survey-v1", "eeai-survey-v2"):
            history_label = "Historical data (the survey's chart):"
        else:
            out += [S.resolution_text(q["resolution"]), ""]
            history_label = f"Historical data (also in `{HISTORY_CSV_FILE}` under series `{q['history']}`):"
        out += [history_label, instrument._history_lines(history.get(q["history"])), ""]

    out += [
        "=====",
        "",
        f"Write all Part 1 answers and all {len(qs)} economic questions ({S.n_values(survey, today)} numbers in all, "
        f"each with its rationale) into `{FORECAST_FILE}`. Run `run_python(script=\"{VALIDATE_SCRIPT}\")` until it "
        "reports `OK`, then call `submit_forecast` once with a concise overall summary rationale and key sources.",
    ]
    return "\n".join(out) + "\n"


def build_survey_json(survey: Mapping[str, Any], today: date) -> dict[str, Any]:
    """Build the read-only machine-readable `survey.json` specification."""
    scenarios = S.scenario_ids(survey)
    part1_spec = []
    for p in survey["part1"]:
        item: dict[str, Any] = {
            "id": p["id"],
            "title": p["title"],
            "kind": p["kind"],
        }
        if "fields" in p:
            item["fields"] = list(p["fields"])
        if "sum" in p:
            item["sum"] = p["sum"]
        part1_spec.append(item)

    questions_spec = []
    for q in survey["questions"]:
        open_horizons = [h["id"] for h in S.horizons(q, today)]
        questions_spec.append({
            "id": q["id"],
            "title": q["title"],
            "short": q.get("short") or q["title"],
            "category": q["category"],
            "unit": q["unit"],
            "bounds": list(q["bounds"]),
            "uncertainty": bool(q.get("uncertainty")),
            "history": q["history"],
            "horizons": open_horizons,
            "required_percentiles": {s: list(S.percentiles(q, s)) for s in scenarios},
        })

    return {
        "schema": "eeai-workspace-survey-v1",
        "date": today.isoformat(),
        "instrument": survey["instrument"],
        "scenarios": scenarios,
        "part1": part1_spec,
        "questions": questions_spec,
    }


def build_history_csv(survey: Mapping[str, Any], history: Mapping[str, Sequence[tuple[str, float]]]) -> str:
    """Serialize the historical series referenced by the open survey questions to CSV."""
    wanted = list(dict.fromkeys(q["history"] for q in survey["questions"]))
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["series", "date", "value"])
    for series_name in wanted:
        for d, v in history.get(series_name) or ():
            writer.writerow([series_name, d, f"{v:g}"])
    return buf.getvalue()


def build_forecast_template(survey: Mapping[str, Any], today: date) -> dict[str, Any]:
    """Build the writable `forecast.json` skeleton matching EEAI's exact validation schema."""
    part1: dict[str, Any] = {}
    for p in survey["part1"]:
        if p["kind"] in ("probabilities", "allocation"):
            part1[p["id"]] = {f: None for f in p["fields"]}
        else:
            part1[p["id"]] = None

    scenarios = S.scenario_ids(survey)
    questions: dict[str, Any] = {}
    for q in survey["questions"]:
        forecasts: dict[str, Any] = {}
        for h in S.horizons(q, today):
            forecasts[h["id"]] = {
                s: {pct: None for pct in S.percentiles(q, s)}
                for s in scenarios
            }
        questions[q["id"]] = {
            "forecasts": forecasts,
            "rationale": "",
        }
    return {"part1": part1, "questions": questions}


def build_readme(
    survey: Mapping[str, Any],
    today: date,
    *,
    history_scope: str = "none",
    history_dir: str = prior_history.DEFAULT_HISTORY_DIR,
) -> str:
    """Build the neutral, Baseline-faithful read-only `README.md` placed in each workspace."""
    n_p1 = len(survey["part1"])
    n_q = len(survey["questions"])
    n_vals = S.n_values(survey, today)
    lines = [
        "# FRI Economic Effects of AI (EEAI) Forecasting Workspace",
        "",
        f"Forecast date: `{today.isoformat()}`",
        f"Instrument: `{survey['instrument']}`",
        f"Scope: {n_p1} Part 1 AI progress item(s), {n_q} economic question(s) ({n_vals} numeric values + per-question rationales).",
        "",
        "## Files",
        "",
        f"- `{SURVEY_MD_FILE}` (read-only): full EEAI survey wording, AI scenario definitions, questions, resolution criteria, and historical series.",
        f"- `{SURVEY_JSON_FILE}` (read-only): machine-readable JSON listing every open Part 1 item, open question, horizon, scenario, required percentile set, and numeric bounds.",
        f"- `{HISTORY_CSV_FILE}` (read-only): historical series table (`series,date,value`) for analysis with `run_python`.",
        f"- `{FORECAST_FILE}` (writable): JSON template where you must write all Part 1 answers, economic quantile forecasts, and per-question rationales.",
        f"- `{VALIDATE_SCRIPT}` (read-only): standalone validator checking `{FORECAST_FILE}` against `{SURVEY_JSON_FILE}`.",
    ]
    if history_scope == "ensemble":
        hdir = prior_history._normalize_history_dir(history_dir)
        lines.append(
            f"- `{hdir}/` (read-only): prior EEAI rounds including ensemble aggregates and individual model forecasts + rationales (start with `{hdir}/README.md` and `{hdir}/index.json`)."
        )
    elif history_scope == "self":
        hdir = prior_history._normalize_history_dir(history_dir)
        lines.append(
            f"- `{hdir}/` (read-only): your own prior EEAI forecasts and rationales (start with `{hdir}/README.md` and `{hdir}/index.json`)."
        )

    lines.extend([
        "",
        "## Workflow",
        "",
        f"1. Read `{SURVEY_MD_FILE}` (and `{SURVEY_JSON_FILE}` / `{HISTORY_CSV_FILE}` as needed) using `read`, `grep`, or `run_python`.",
    ])
    step = 2
    if history_scope in ("ensemble", "self"):
        hdir = prior_history._normalize_history_dir(history_dir)
        lines.append(
            f"{step}. Inspect `{hdir}/README.md` and `{hdir}/index.json` to review prior forecasts and rationales."
        )
        step += 1
    lines.extend([
        f"{step}. Use `web_search` and `read_page` for current evidence, and `run_python` for calculations or data analysis.",
        f"{step + 1}. Write your complete Part 1 answers, economic forecasts, and per-question rationales into `{FORECAST_FILE}`.",
        f"{step + 2}. Run `run_python` with `script=\"{VALIDATE_SCRIPT}\"` until it reports `OK` with zero errors.",
        f"{step + 3}. Call `submit_forecast` once validation passes (submission is gated by `{VALIDATE_SCRIPT}`).",
    ])
    return "\n".join(lines) + "\n"


def build_workspace_prompt(
    survey: Mapping[str, Any],
    today: date,
    *,
    history_scope: str = "none",
    history_dir: str = prior_history.DEFAULT_HISTORY_DIR,
) -> str:
    """Build the short pointer-only in-environment prompt.

    Strictly points the model to workspace files; NEVER inlines survey questions,
    scenario text, historical series, or prior forecasts/rationales.
    """
    if history_scope not in prior_history.SCOPES:
        raise ValueError(f"history_scope must be one of {sorted(prior_history.SCOPES)}, got {history_scope!r}")

    lines = [
        f"Today is {today.isoformat()}.",
        "",
        "Complete the Forecasting Research Institute (FRI) Economic Effects of AI (EEAI) survey inside your workspace:",
        "",
        f"1. Read `{README_FILE}` and the read-only survey files `{SURVEY_MD_FILE}`, `{SURVEY_JSON_FILE}`, and `{HISTORY_CSV_FILE}`.",
    ]
    step = 2
    if history_scope == "ensemble":
        hdir = prior_history._normalize_history_dir(history_dir)
        lines.append(
            f"{step}. Prior EEAI forecast history (ensemble aggregates and individual model forecasts with rationales) "
            f"is mounted read-only under `{hdir}/` (start with `{hdir}/README.md` and `{hdir}/index.json`)."
        )
        step += 1
    elif history_scope == "self":
        hdir = prior_history._normalize_history_dir(history_dir)
        lines.append(
            f"{step}. Your own prior EEAI forecast history (your previous forecasts and rationales) "
            f"is mounted read-only under `{hdir}/` (start with `{hdir}/README.md` and `{hdir}/index.json`)."
        )
        step += 1

    lines.extend([
        f"{step}. Use `web_search` and `read_page` to research current evidence, and `run_python` for any quantitative analysis.",
        f"{step + 1}. Write all Part 1 answers, economic quantile forecasts, and per-question rationales into the writable file `{FORECAST_FILE}`.",
        f"{step + 2}. Validate `{FORECAST_FILE}` with `run_python` (`script=\"{VALIDATE_SCRIPT}\"`) until it passes with zero problems.",
        f"{step + 3}. Once validation passes, call `submit_forecast` with a concise overall summary rationale and key sources.",
    ])
    return "\n".join(lines)


def build_workspace_files(
    survey: Mapping[str, Any],
    history: Mapping[str, Sequence[tuple[str, float]]],
    today: date,
    *,
    history_scope: str = "none",
    history_dir: str = prior_history.DEFAULT_HISTORY_DIR,
) -> dict[str, str]:
    """Build the core EEAI workspace seed files (excluding `prior_history/`)."""
    return {
        README_FILE: build_readme(survey, today, history_scope=history_scope, history_dir=history_dir),
        SURVEY_MD_FILE: build_survey_md(survey, history, today),
        SURVEY_JSON_FILE: _canonical_json(build_survey_json(survey, today)),
        HISTORY_CSV_FILE: build_history_csv(survey, history),
        VALIDATE_SCRIPT: VALIDATOR_SOURCE,
        FORECAST_FILE: _canonical_json(build_forecast_template(survey, today)),
    }


def readonly_files_sha256(files: Mapping[str, str | bytes]) -> str:
    """Compute a deterministic SHA-256 over the read-only EEAI seed files."""
    h = hashlib.sha256()
    for name in BASE_READONLY:
        val = files[name]
        raw = val if isinstance(val, (bytes, bytearray)) else val.encode("utf-8")
        h.update(name.encode("utf-8") + b"\0" + str(len(raw)).encode("ascii") + b"\0" + raw)
    return h.hexdigest()


def workspace_readonly(
    *,
    history_scope: str = "none",
    history_dir: str = prior_history.DEFAULT_HISTORY_DIR,
) -> tuple[str, ...]:
    """Return read-only workspace paths for an EEAI workspace run."""
    if history_scope == "none":
        return BASE_READONLY
    return (*BASE_READONLY, prior_history._normalize_history_dir(history_dir))


def _seed_bytes(files: Mapping[str, str | bytes]) -> int:
    total = 0
    for val in files.values():
        total += len(val) if isinstance(val, (bytes, bytearray)) else len(val.encode("utf-8"))
    return total


def fit_rounds_to_budget(
    rounds: Sequence[Mapping[str, Any]],
    *,
    base_files: Mapping[str, str | bytes],
    scope: str = "ensemble",
    history_dir: str = prior_history.DEFAULT_HISTORY_DIR,
    max_rounds: int | None = None,
    max_bytes: int = MAX_SEED_BYTES,
) -> tuple[list[dict[str, Any]], int]:
    """Keep all prior rounds (or latest `max_rounds`) that fit within `max_bytes` (default 6 MiB)."""
    candidates = [dict(r) for r in rounds]
    if max_rounds is not None and len(candidates) > max_rounds:
        candidates = candidates[-max_rounds:]
    if not candidates or scope == "none":
        return candidates, 0

    base_bytes = _seed_bytes(base_files)
    kept = list(candidates)
    trimmed = 0
    while kept:
        cfg = prior_history.make_config(
            kept,
            scope=scope,
            history_dir=history_dir,
            append_prompt=False,
        )
        cfg_bytes = len(json.dumps(cfg, ensure_ascii=False, allow_nan=False).encode("utf-8"))
        bundle = prior_history.build_workspace_files(
            kept,
            scope="ensemble",
            history_dir=history_dir,
            append_prompt=False,
        )
        mat_bytes = _seed_bytes(bundle.files)
        if base_bytes + max(cfg_bytes, mat_bytes) <= max_bytes:
            return kept, trimmed
        kept.pop(0)
        trimmed += 1
    return [], trimmed


def read_workspace_forecast(workspace_dir: str | Path) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Read `<workspace_dir>/forecast.json` safely -> `(part1, questions, parse_errors)`.

    Missing or malformed files return empty dicts and descriptive errors so the caller
    can still apply EEAI's canonical `clean_cell` / `clean_part1` and retry logic.
    """
    path = Path(workspace_dir) / FORECAST_FILE
    if not path.is_file():
        return {}, {}, [f"missing {FORECAST_FILE} in workspace"]
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return {}, {}, [f"invalid JSON in {FORECAST_FILE}: {exc}"]
    if not isinstance(parsed, dict):
        return {}, {}, [f"{FORECAST_FILE} must contain a JSON object"]

    errors: list[str] = []
    part1 = parsed.get("part1")
    if part1 is None:
        part1 = {}
    elif not isinstance(part1, dict):
        errors.append(f"{FORECAST_FILE}: 'part1' must be a JSON object")
        part1 = {}

    questions = parsed.get("questions")
    if questions is None:
        questions = {}
    elif not isinstance(questions, dict):
        errors.append(f"{FORECAST_FILE}: 'questions' must be a JSON object")
        questions = {}

    return part1, questions, errors


def build_submit_validator(
    workspace_dir: str | Path,
    *,
    readonly: Sequence[str] = BASE_READONLY,
    sandbox_backend: str | None = "bwrap",
    timeout_seconds: float = DEFAULT_PYTHON_TIMEOUT,
) -> dict[str, Any]:
    """Build a `submit_validator` spec gating `submit_forecast` on sandboxed `validate.py --json`."""
    ws_real = str(Path(workspace_dir).resolve())
    kwargs: dict[str, Any] = {
        "workspace_dir": ws_real,
        "script": VALIDATE_SCRIPT,
        "args": ["--json"],
        "readonly": list(readonly),
        "timeout_seconds": float(timeout_seconds),
    }
    if sandbox_backend is not None:
        kwargs["sandbox_backend"] = sandbox_backend
    return {
        "module": "fri_forecaster.workspace",
        "function": "validate_workspace_script",
        "kwargs": kwargs,
    }


def workspace_submission_tool() -> dict[str, Any]:
    """Submission tool schema for EEAI workspace mode (answers live in `forecast.json`)."""
    return {
        "description": (
            f"Call ONCE after `{FORECAST_FILE}` is complete and passes `{VALIDATE_SCRIPT}` with zero errors. "
            "Provide a concise overall summary rationale (covering AI progress and economic outcomes) "
            "and the key sources you consulted."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "rationale": {
                    "type": "string",
                    "description": "Concise summary of your overall AI progress and economic forecast rationale.",
                },
                "key_sources": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Key sources or URLs consulted during research.",
                },
            },
            "required": ["rationale"],
        },
    }


def build_service_job_spec(
    *,
    survey: Mapping[str, Any] | None = None,
    history: Mapping[str, Sequence[tuple[str, float]]] | None = None,
    today: date | None = None,
    prior_rounds: Sequence[Mapping[str, Any]] = (),
    history_scope: str = "none",
    max_history_rounds: int | None = None,
    history_dir: str = prior_history.DEFAULT_HISTORY_DIR,
    ensemble: Mapping[str, Any] | None = None,
    research_backend: str = "exa",
    block_domains: Sequence[str] = ("forecastingresearch.org", "forecastingresearch.substack.com"),
    title: str | None = None,
    idempotency_key: str | None = None,
    max_turns: int = DEFAULT_MAX_TURNS,
) -> dict[str, Any]:
    """Build a validated `ForecastJobSpec v1` (`mode='workspace'`) for running EEAI on `fri-forecastd`."""
    from datetime import datetime, timezone

    survey = survey or S.load()
    history = history if history is not None else past_values.history()
    today = today or datetime.now(timezone.utc).date()
    effective_scope = history_scope

    base_files = build_workspace_files(
        survey,
        history,
        today,
        history_scope=effective_scope,
        history_dir=history_dir,
    )
    kept_rounds, _ = fit_rounds_to_budget(
        prior_rounds,
        base_files=base_files,
        scope=effective_scope,
        history_dir=history_dir,
        max_rounds=max_history_rounds,
    )
    prompt = build_workspace_prompt(survey, today, history_scope=effective_scope, history_dir=history_dir)

    ws_block: dict[str, Any] = {
        "files": base_files,
        "readonly": list(BASE_READONLY),
        "allow_python": True,
        "validate_script": VALIDATE_SCRIPT,
        "validate_args": ["--json"],
    }
    if effective_scope != "none":
        ws_block["prior_history"] = prior_history.make_config(
            kept_rounds,
            scope=effective_scope,
            history_dir=history_dir,
            max_rounds=max_history_rounds,
            append_prompt=False,
        )
    else:
        ws_block["prior_history"] = prior_history.make_config(
            [],
            scope="none",
            history_dir=history_dir,
            append_prompt=False,
        )

    spec: dict[str, Any] = {
        "schema_version": service_schema.SCHEMA_VERSION,
        "project": config.EXPERIMENT,
        "title": title or f"EEAI workspace forecast ({today.isoformat()}, scope={effective_scope})",
        "mode": "workspace",
        "ensemble": dict(ensemble) if ensemble is not None else {"rule": "rule_b"},
        "research": {
            "backend": research_backend,
            "block_domains": list(block_domains),
        },
        "execution": {
            "max_turns": int(max_turns),
        },
        "prompt": prompt,
        "submit_forecast": workspace_submission_tool(),
        "workspace": ws_block,
    }
    if idempotency_key is not None:
        spec["idempotency_key"] = idempotency_key
    return service_schema.validate_job_spec(spec)
