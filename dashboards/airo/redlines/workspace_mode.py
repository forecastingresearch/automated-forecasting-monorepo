"""Forecast-in-Environment blind workspace mode for the AIRO dashboard.

In workspace mode, the AIRO survey body, question wording, resolution criteria,
and scenario definitions are NOT dumped into the prompt. Instead, each panel
member works in an isolated workspace directory containing ONLY:

- `README.md` (read-only): short workspace orientation & submission steps
- `survey.md` (read-only): exact AIRO survey wording, criteria, counting windows,
  and (on full-survey / side-only runs) scenario definitions and ECI step
- `survey.json` (read-only): machine-readable survey structure, expected cells,
  required probability keys, horizons, and elicited quantity bounds
- `validate.py` (read-only): stdlib-only validator invoked via sandboxed
  `run_python` and wired into `submit_validator` to gate `submit_forecast`
- `forecast.json` (writable): pre-populated JSON template matching AIRO's exact
  cell and elicited-quantity schema

AIRO workspace mode is STRICTLY BLIND:
- NO prior forecasts, NO prior rationales, and NO `prior_history/` directory are
  ever mounted or referenced.
- Conditions that inject prior forecasts (`prior_baseline`, `prior_self`) or
  private news caches (`news_cache`, `recent_news`) are explicitly refused.
- Coherence across questions, horizons, causes, or severity rungs is NEVER
  stated in prompts/README/survey files and NEVER enforced by `validate.py`:
  coherence remains a post-hoc measurement (`redlines/coherence.py`).
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import date
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import eci as _eci  # noqa: F401  (puts packages/forecaster on sys.path in bare checkouts)
from fri_forecaster import workspace as ws_mod
from fri_forecaster.service import schema as service_schema
from fri_forecaster.variants import DEFAULT_VARIANT, VARIANTS

from .questions import horizon_label, resolves_on

README_FILE = "README.md"
SURVEY_MD_FILE = "survey.md"
SURVEY_JSON_FILE = "survey.json"
VALIDATE_SCRIPT = "validate.py"
FORECAST_FILE = "forecast.json"
UNCONDITIONAL_KEY = "unconditional"

SURVEY_SCHEMA = "airo-workspace-survey-v1"
BASE_READONLY = (README_FILE, SURVEY_MD_FILE, SURVEY_JSON_FILE, VALIDATE_SCRIPT)
MAX_SEED_BYTES = service_schema.MAX_WORKSPACE_SEED_BYTES
DEFAULT_MAX_TURNS = service_schema.DEFAULT_WORKSPACE_MAX_TURNS

WORKSPACE_UNSUPPORTED_FLAGS = ("prior_baseline", "prior_self", "news_cache", "recent_news")

_INLINE_DELIVERY_MARKERS = (
    "Deliver the probabilities with submit_cells,",
    "Research as you see fit. Then call submit_forecast ONCE,",
)


VALIDATOR_SOURCE = '''#!/usr/bin/env python3
"""Standalone stdlib validator for AIRO blind workspace `forecast.json` submissions.

Checks structural completeness, valid [0, 1] probabilities, rationale presence,
and elicited-quantity quantile bounds/ordering. Intentionally NEVER enforces
cross-question, cross-horizon, or severity-ladder coherence (which AIRO
measures post-hoc).
"""
import json
import math
from pathlib import Path
import sys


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
        return ["forecast.json must be a JSON object"]

    side_only = bool(survey.get("side_only"))
    elicits = survey.get("elicits") or []
    expected_top = {"rationale", "key_sources"} | {str(e["key"]) for e in elicits}
    if not side_only:
        expected_top.add("forecasts")

    extra_top = sorted(set(response) - expected_top)
    if extra_top:
        problems.append(f"unexpected top-level key(s) in forecast.json: {extra_top}")

    rationale = response.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        problems.append("forecast.json 'rationale' must be a non-empty string")

    key_sources = response.get("key_sources")
    if key_sources is not None:
        if not isinstance(key_sources, list) or not all(
            isinstance(u, str) and u.strip() for u in key_sources
        ):
            problems.append("forecast.json 'key_sources' must be a list of non-empty strings")

    if not side_only:
        expected_cells = [
            (str(c["question_id"]), str(c["horizon"]))
            for c in (survey.get("cells") or [])
        ]
        expected_cell_set = set(expected_cells)
        prob_keys = [str(k) for k in (survey.get("probability_keys") or [])]
        prob_key_set = set(prob_keys)

        forecasts = response.get("forecasts")
        if not isinstance(forecasts, list):
            problems.append("forecast.json 'forecasts' must be a JSON array of cell objects")
        else:
            seen_cells: set[tuple[str, str]] = set()
            dup_cells: list[str] = []
            extra_cells: list[str] = []
            prob_errors: list[str] = []
            prob_error_total = 0
            for idx, item in enumerate(forecasts):
                if not isinstance(item, dict):
                    prob_error_total += 1
                    if len(prob_errors) < 30:
                        prob_errors.append(f"forecasts[{idx}]: entry must be a JSON object")
                    continue
                qid = item.get("question_id")
                hor = item.get("horizon")
                if not isinstance(qid, str) or not isinstance(hor, str):
                    prob_error_total += 1
                    if len(prob_errors) < 30:
                        prob_errors.append(f"forecasts[{idx}]: requires string 'question_id' and 'horizon'")
                    continue
                cell = (qid, hor)
                if cell not in expected_cell_set:
                    if len(extra_cells) < 20:
                        extra_cells.append(f"{qid} @ {hor}")
                    continue
                if cell in seen_cells:
                    if len(dup_cells) < 20:
                        dup_cells.append(f"{qid} @ {hor}")
                    continue
                seen_cells.add(cell)

                probs = item.get("probabilities")
                if not isinstance(probs, dict):
                    prob_error_total += 1
                    if len(prob_errors) < 30:
                        prob_errors.append(f"{qid} @ {hor}: 'probabilities' must be a JSON object with keys {prob_keys}")
                    continue
                missing_keys = [k for k in prob_keys if k not in probs]
                extra_keys = sorted(set(probs) - prob_key_set)
                if missing_keys:
                    prob_error_total += 1
                    if len(prob_errors) < 30:
                        prob_errors.append(f"{qid} @ {hor}: missing probability key(s): {missing_keys}")
                if extra_keys:
                    prob_error_total += 1
                    if len(prob_errors) < 30:
                        prob_errors.append(f"{qid} @ {hor}: unexpected probability key(s): {extra_keys}")
                for k in prob_keys:
                    if k not in probs:
                        continue
                    p = probs[k]
                    if not _is_finite_number(p):
                        prob_error_total += 1
                        if len(prob_errors) < 30:
                            prob_errors.append(f"{qid} @ {hor} [{k}]: must be a finite number in [0, 1] (got {p!r})")
                    elif p < 0.0 or p > 1.0:
                        prob_error_total += 1
                        if len(prob_errors) < 30:
                            prob_errors.append(f"{qid} @ {hor} [{k}]: probability {p} is outside [0, 1]")

            if prob_errors:
                problems.extend(prob_errors)
                if prob_error_total > len(prob_errors):
                    problems.append(f"... and {prob_error_total - len(prob_errors)} more probability error(s)")

            if dup_cells:
                problems.append(f"duplicate cell(s) in forecasts: {dup_cells}")
            if extra_cells:
                problems.append(f"unexpected cell(s) in forecasts: {extra_cells}")

            missing_cells = [f"{q} @ {h}" for q, h in expected_cells if (q, h) not in seen_cells]
            if missing_cells:
                sample = missing_cells[:20]
                suffix = f" (and {len(missing_cells) - 20} more)" if len(missing_cells) > 20 else ""
                problems.append(f"missing {len(missing_cells)} cell(s) in forecasts: {sample}{suffix}")

    for elicit in elicits:
        ekey = str(elicit["key"])
        fields = [str(f) for f in elicit["fields"]]
        mono = [str(f) for f in (elicit.get("monotone") or fields)]
        bounds = elicit.get("bounds") or {}
        default_lo = elicit.get("minimum")
        default_hi = elicit.get("maximum")

        val = response.get(ekey)
        if not isinstance(val, dict):
            problems.append(f"{ekey}: must be a JSON object with keys {fields}")
            continue
        if set(val) != set(fields):
            problems.append(f"{ekey}: requires exact keys {fields}, got {sorted(val)}")
            continue
        nums = {}
        bad_field = False
        for fname in fields:
            v = val[fname]
            if not _is_finite_number(v):
                problems.append(f"{ekey}.{fname}: must be a finite number (got {v!r})")
                bad_field = True
                continue
            lo, hi = bounds.get(fname, (default_lo, default_hi))
            if lo is not None and v < lo:
                problems.append(f"{ekey}.{fname}: value {v} is below minimum {lo}")
                bad_field = True
            if hi is not None and v > hi:
                problems.append(f"{ekey}.{fname}: value {v} exceeds maximum {hi}")
                bad_field = True
            nums[fname] = float(v)
        if bad_field:
            continue
        mono_vals = [nums[f] for f in mono]
        if any(b < a for a, b in zip(mono_vals, mono_vals[1:])):
            ordered = {f: nums[f] for f in mono}
            problems.append(
                f"{ekey}: quantile values {mono} must be ordered from lowest to highest ({ordered})"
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


def is_condition_supported(condition: Mapping[str, Any], *, side_only: bool = False) -> bool:
    """Return True if `condition` is compatible with AIRO blind workspace mode."""
    if any(bool(condition.get(flag)) for flag in WORKSPACE_UNSUPPORTED_FLAGS):
        return False
    if not side_only and condition.get("instrument", "standard") != "minimal":
        return False
    return True


def check_condition_supported(condition: Mapping[str, Any], *, side_only: bool = False) -> None:
    """Fail fast if a condition violates AIRO's blind workspace invariants."""
    if condition.get("prior_baseline") or condition.get("prior_self"):
        raise ValueError(
            f"condition {condition.get('id')!r}: AIRO workspace mode is strictly blind "
            "and refuses prior-forecast injection (prior_baseline / prior_self)"
        )
    if condition.get("news_cache") or condition.get("recent_news"):
        raise ValueError(
            f"condition {condition.get('id')!r}: AIRO workspace mode does not support "
            "news-cache shadow conditions (news_cache / recent_news)"
        )
    if not side_only and condition.get("instrument", "standard") != "minimal":
        raise ValueError(
            f"condition {condition.get('id')!r}: AIRO workspace mode requires instrument='minimal', "
            f"got {condition.get('instrument')!r}"
        )


def build_survey_json(
    *,
    today: date | str,
    groups: Sequence[Mapping[str, Any]],
    by_group: Mapping[str, Sequence[Mapping[str, Any]]],
    horizons: Sequence[str],
    spec: Mapping[str, Any],
    scenarios: Sequence[Mapping[str, Any]],
    policies: Mapping[str, Any],
    condition: Mapping[str, Any],
    elicits: Sequence[Mapping[str, Any]] = (),
    side_only: bool = False,
) -> dict[str, Any]:
    """Build the read-only machine-readable `survey.json` specification."""
    day_obj = date.fromisoformat(today) if isinstance(today, str) else today
    day_str = day_obj.isoformat()
    scenario_list = [] if side_only else list(scenarios)
    prob_keys = [] if side_only else [UNCONDITIONAL_KEY, *[str(c["id"]) for c in scenario_list]]

    out_groups = []
    cells = []
    asked_horizons: list[str] = []
    if not side_only:
        for g in groups:
            qs = by_group.get(g["key"]) or ()
            if not qs:
                continue
            out_qs = []
            for q in qs:
                q_horizons = [h for h in horizons if h in q["horizons"]]
                for h in q_horizons:
                    if h not in asked_horizons:
                        asked_horizons.append(h)
                    cells.append({"question_id": q["id"], "horizon": h})
                out_qs.append({
                    "id": q["id"],
                    "text": q["text"],
                    "severity": (q.get("severity") or {}).get("label"),
                    "cause": q.get("cause"),
                    "horizons": q_horizons,
                })
            out_groups.append({
                "key": g["key"],
                "label": g["label"],
                "questions": out_qs,
            })

    hz_list = asked_horizons if (policies.get("scope_only") and asked_horizons) else list(horizons)
    out_horizons = [] if side_only else [
        {
            "id": h,
            "label": horizon_label(h, spec, day_obj, calendar_year_end=False),
            "resolves_on": resolves_on(h, day_obj, spec),
        }
        for h in hz_list
    ]

    out_scenarios = [
        {
            "id": c["id"],
            "label": c["label"],
            **({"group": c["group"]} if c.get("group") else {}),
            **({"leap_id": c["leap_id"]} if c.get("leap_id") else {}),
            "assume": c["assume"],
            **({"description": c["description"]} if c.get("description") else {}),
        }
        for c in scenario_list
    ]

    out_elicits = [
        {
            "key": e["key"],
            "fields": list(e["fields"]),
            "monotone": list(e.get("monotone") or e["fields"]),
            "minimum": e.get("minimum"),
            "maximum": e.get("maximum"),
            "bounds": dict(e.get("bounds") or {}),
            "target_date": e.get("target_date"),
        }
        for e in elicits
    ]

    return {
        "schema": SURVEY_SCHEMA,
        "date": day_str,
        "scope": condition.get("asks") or "full",
        "side_only": bool(side_only),
        "condition_id": condition["id"],
        "variant": condition["variant"],
        "protocol": policies.get("protocol"),
        "scenario_set": policies.get("slug", "leap"),
        "horizons": out_horizons,
        "probability_keys": prob_keys,
        "scenarios": out_scenarios,
        "groups": out_groups,
        "cells": cells,
        "elicits": out_elicits,
    }


def build_forecast_template(survey_spec: Mapping[str, Any]) -> dict[str, Any]:
    """Build the writable `forecast.json` skeleton matching AIRO's exact schema."""
    side_only = bool(survey_spec.get("side_only"))
    out: dict[str, Any] = {}
    if not side_only:
        prob_keys = list(survey_spec.get("probability_keys") or [])
        out["forecasts"] = [
            {
                "question_id": cell["question_id"],
                "horizon": cell["horizon"],
                "probabilities": {k: None for k in prob_keys},
            }
            for cell in (survey_spec.get("cells") or [])
        ]
    for elicit in survey_spec.get("elicits") or []:
        out[elicit["key"]] = {f: None for f in elicit["fields"]}
    out["rationale"] = ""
    out["key_sources"] = []
    return out


def build_survey_md(
    inline_prompt: str,
    survey_spec: Mapping[str, Any],
) -> str:
    """Convert AIRO's canonical rendered prompt into read-only `survey.md`.

    Preserves every question, resolution criterion, counting window, scenario
    block, Epoch ECI history, and variant instruction verbatim, replacing only
    the trailing inline `submit_cells`/`submit_forecast` delivery paragraph with
    workspace file submission instructions.
    """
    body = inline_prompt
    replaced = False
    for marker in _INLINE_DELIVERY_MARKERS:
        idx = body.find(marker)
        if idx != -1:
            body = body[:idx].rstrip()
            replaced = True
            break
    if not replaced:
        raise ValueError("inline prompt is missing expected delivery marker")

    side_only = bool(survey_spec.get("side_only"))
    elicits = survey_spec.get("elicits") or []
    elicit_keys = [e["key"] for e in elicits]
    prob_keys = survey_spec.get("probability_keys") or []
    n_cells = len(survey_spec.get("cells") or [])

    if side_only:
        keys_str = ", ".join(f"`{k}`" for k in elicit_keys)
        delivery = (
            f"Write your complete answers ({keys_str}, `rationale`, and `key_sources`) "
            f"into the writable file `{FORECAST_FILE}`. "
            f"Validate `{FORECAST_FILE}` by running `run_python` with `script=\"{VALIDATE_SCRIPT}\"` "
            "until it reports OK with zero errors, then call `submit_forecast` ONCE."
        )
    else:
        elicit_clause = (
            ", plus " + ", ".join(f"`{k}`" for k in elicit_keys)
            if elicit_keys
            else ""
        )
        key_clause = (
            f'keyed "{prob_keys[0]}"'
            if len(prob_keys) == 1
            else f"under each of the {len(prob_keys)} condition keys ({', '.join(prob_keys)})"
        )
        delivery = (
            f"Write your complete answers into the writable file `{FORECAST_FILE}`, which is "
            f"pre-populated with all {n_cells} question x horizon cells ({key_clause}){elicit_clause}, "
            "along with a short `rationale` and `key_sources` (URLs you consulted). "
            f"Validate `{FORECAST_FILE}` by running `run_python` with `script=\"{VALIDATE_SCRIPT}\"` "
            "until it reports OK with zero errors, then call `submit_forecast` ONCE."
        )

    return f"{body}\n\n{delivery}\n"


def build_readme(survey_spec: Mapping[str, Any]) -> str:
    """Build the read-only `README.md` guide placed in each model's workspace."""
    day = survey_spec["date"]
    side_only = bool(survey_spec.get("side_only"))
    elicits = survey_spec.get("elicits") or []
    n_cells = len(survey_spec.get("cells") or [])
    prob_keys = survey_spec.get("probability_keys") or []

    schema_parts: list[str] = []
    if not side_only:
        schema_parts.append(
            f"`forecasts` ({n_cells} question x horizon cells, each with {len(prob_keys)} probability key(s))"
        )
    for e in elicits:
        schema_parts.append(f"`{e['key']}` ({', '.join(e['fields'])})")
    schema_parts.extend(["`rationale` (non-empty string)", "`key_sources` (list of URLs consulted)"])

    lines = [
        "# AIRO Forecasting Workspace",
        "",
        f"Forecast date: `{day}`",
        "",
        "## Files",
        "",
        f"- `{SURVEY_MD_FILE}` (read-only): full AIRO survey instructions, questions, resolution criteria, and (when applicable) conditioning scenarios.",
        f"- `{SURVEY_JSON_FILE}` (read-only): structured JSON listing every question, horizon, required probability key, and elicited quantity.",
        f"- `{FORECAST_FILE}` (writable): pre-populated JSON template containing {', '.join(schema_parts)}.",
        f"- `{VALIDATE_SCRIPT}` (read-only): validator script that checks `{FORECAST_FILE}` against `{SURVEY_JSON_FILE}`.",
        "",
        "## Workflow",
        "",
        f"1. Read `{SURVEY_MD_FILE}` (and `{SURVEY_JSON_FILE}` as needed) using `read` or `grep`.",
        "2. Use `web_search` and `read_page` for current evidence, and `run_python` for calculations or writing structured JSON.",
        f"3. Populate `{FORECAST_FILE}` completely (every probability in [0, 1], any required elicited quantities, a concise `rationale`, and `key_sources`).",
        f"4. Run `run_python` with `script=\"{VALIDATE_SCRIPT}\"` until it reports `OK` with zero errors.",
        f"5. Call `submit_forecast` once validation passes (submission is gated by `{VALIDATE_SCRIPT}`).",
    ]
    return "\n".join(lines) + "\n"


def build_workspace_prompt(
    today: date | str,
    *,
    variant: str = DEFAULT_VARIANT,
    elicit_keys: Sequence[str] = (),
    side_only: bool = False,
) -> str:
    """Build the concise in-environment workspace pointer prompt.

    Strictly points the model to workspace files; NEVER inlines the survey body,
    question wording, scenarios, or any prior forecasts/rationales.
    """
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant {variant!r}; choose from {sorted(VARIANTS)}")
    day_str = today.isoformat() if isinstance(today, date) else str(today)

    if side_only:
        elicit_note = ", ".join(f"`{k}`" for k in elicit_keys)
        answer_desc = f"required forecast values ({elicit_note}), rationale, and key sources"
    elif elicit_keys:
        elicit_note = ", ".join(f"`{k}`" for k in elicit_keys)
        answer_desc = f"probabilities, {elicit_note}, rationale, and key sources"
    else:
        answer_desc = "probabilities, rationale, and key sources"

    lines = [
        f"Today is {day_str}.",
        "",
        "Complete the AIRO forecasting survey inside your workspace:",
        "",
        f"1. Read `{README_FILE}` and the read-only survey files `{SURVEY_MD_FILE}` and `{SURVEY_JSON_FILE}`.",
        "2. Use `web_search` and `read_page` to research current evidence, and `run_python` for any quantitative analysis.",
        f"3. Write your complete answers ({answer_desc}) into the writable file `{FORECAST_FILE}`.",
        f"4. Validate `{FORECAST_FILE}` with `run_python` (`script=\"{VALIDATE_SCRIPT}\"`) until it passes with zero problems.",
        "5. Once validation passes, call `submit_forecast` with a concise overall summary rationale and key sources.",
    ]
    variant_text = VARIANTS[variant]
    if variant_text:
        lines.extend(["", variant_text])
    return "\n".join(lines)


def build_workspace_files(
    *,
    today: date | str,
    inline_prompt: str,
    groups: Sequence[Mapping[str, Any]],
    by_group: Mapping[str, Sequence[Mapping[str, Any]]],
    horizons: Sequence[str],
    spec: Mapping[str, Any],
    scenarios: Sequence[Mapping[str, Any]],
    policies: Mapping[str, Any],
    condition: Mapping[str, Any],
    elicits: Sequence[Mapping[str, Any]] = (),
    side_only: bool = False,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Build the strictly blind AIRO workspace seed files and parsed `survey_spec`.

    Returns `(files_dict, survey_spec)`. Never includes any `prior_history/` files.
    """
    check_condition_supported(condition, side_only=side_only)
    survey_spec = build_survey_json(
        today=today,
        groups=groups,
        by_group=by_group,
        horizons=horizons,
        spec=spec,
        scenarios=scenarios,
        policies=policies,
        condition=condition,
        elicits=elicits,
        side_only=side_only,
    )
    files = {
        README_FILE: build_readme(survey_spec),
        SURVEY_MD_FILE: build_survey_md(inline_prompt, survey_spec),
        SURVEY_JSON_FILE: _canonical_json(survey_spec),
        VALIDATE_SCRIPT: VALIDATOR_SOURCE,
        FORECAST_FILE: _canonical_json(build_forecast_template(survey_spec)),
    }
    total_bytes = sum(len(v.encode("utf-8")) for v in files.values())
    if total_bytes > MAX_SEED_BYTES:
        raise ValueError(
            f"AIRO workspace seed files ({total_bytes} bytes) exceed MAX_SEED_BYTES ({MAX_SEED_BYTES})"
        )
    return files, survey_spec


def readonly_files_sha256(files: Mapping[str, str]) -> dict[str, str]:
    """Deterministic SHA-256 manifest of all read-only AIRO workspace seed files."""
    return {
        name: hashlib.sha256(files[name].encode("utf-8")).hexdigest()
        for name in BASE_READONLY
    }


def validate_workspace_forecast(
    response: Any,
    survey_spec: Mapping[str, Any],
) -> list[str]:
    """Host-side validation of parsed `forecast.json` matching `VALIDATOR_SOURCE`."""
    problems: list[str] = []
    if not isinstance(response, dict):
        return ["forecast.json must be a JSON object"]

    side_only = bool(survey_spec.get("side_only"))
    elicits = survey_spec.get("elicits") or []
    expected_top = {"rationale", "key_sources"} | {str(e["key"]) for e in elicits}
    if not side_only:
        expected_top.add("forecasts")

    extra_top = sorted(set(response) - expected_top)
    if extra_top:
        problems.append(f"unexpected top-level key(s) in forecast.json: {extra_top}")

    rationale = response.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        problems.append("forecast.json 'rationale' must be a non-empty string")

    key_sources = response.get("key_sources")
    if key_sources is not None:
        if not isinstance(key_sources, list) or not all(
            isinstance(u, str) and u.strip() for u in key_sources
        ):
            problems.append("forecast.json 'key_sources' must be a list of non-empty strings")

    if not side_only:
        expected_cells = [
            (str(c["question_id"]), str(c["horizon"]))
            for c in (survey_spec.get("cells") or [])
        ]
        expected_cell_set = set(expected_cells)
        prob_keys = [str(k) for k in (survey_spec.get("probability_keys") or [])]
        prob_key_set = set(prob_keys)

        forecasts = response.get("forecasts")
        if not isinstance(forecasts, list):
            problems.append("forecast.json 'forecasts' must be a JSON array of cell objects")
        else:
            seen_cells: set[tuple[str, str]] = set()
            dup_cells: list[str] = []
            extra_cells: list[str] = []
            prob_errors: list[str] = []
            prob_error_total = 0
            for idx, item in enumerate(forecasts):
                if not isinstance(item, dict):
                    prob_error_total += 1
                    if len(prob_errors) < 30:
                        prob_errors.append(f"forecasts[{idx}]: entry must be a JSON object")
                    continue
                qid = item.get("question_id")
                hor = item.get("horizon")
                if not isinstance(qid, str) or not isinstance(hor, str):
                    prob_error_total += 1
                    if len(prob_errors) < 30:
                        prob_errors.append(f"forecasts[{idx}]: requires string 'question_id' and 'horizon'")
                    continue
                cell = (qid, hor)
                if cell not in expected_cell_set:
                    if len(extra_cells) < 20:
                        extra_cells.append(f"{qid} @ {hor}")
                    continue
                if cell in seen_cells:
                    if len(dup_cells) < 20:
                        dup_cells.append(f"{qid} @ {hor}")
                    continue
                seen_cells.add(cell)

                probs = item.get("probabilities")
                if not isinstance(probs, dict):
                    prob_error_total += 1
                    if len(prob_errors) < 30:
                        prob_errors.append(f"{qid} @ {hor}: 'probabilities' must be a JSON object with keys {prob_keys}")
                    continue
                missing_keys = [k for k in prob_keys if k not in probs]
                extra_keys = sorted(set(probs) - prob_key_set)
                if missing_keys:
                    prob_error_total += 1
                    if len(prob_errors) < 30:
                        prob_errors.append(f"{qid} @ {hor}: missing probability key(s): {missing_keys}")
                if extra_keys:
                    prob_error_total += 1
                    if len(prob_errors) < 30:
                        prob_errors.append(f"{qid} @ {hor}: unexpected probability key(s): {extra_keys}")
                for k in prob_keys:
                    if k not in probs:
                        continue
                    p = probs[k]
                    if type(p) not in (int, float) or not math.isfinite(p):
                        prob_error_total += 1
                        if len(prob_errors) < 30:
                            prob_errors.append(f"{qid} @ {hor} [{k}]: must be a finite number in [0, 1] (got {p!r})")
                    elif p < 0.0 or p > 1.0:
                        prob_error_total += 1
                        if len(prob_errors) < 30:
                            prob_errors.append(f"{qid} @ {hor} [{k}]: probability {p} is outside [0, 1]")

            if prob_errors:
                problems.extend(prob_errors)
                if prob_error_total > len(prob_errors):
                    problems.append(f"... and {prob_error_total - len(prob_errors)} more probability error(s)")

            if dup_cells:
                problems.append(f"duplicate cell(s) in forecasts: {dup_cells}")
            if extra_cells:
                problems.append(f"unexpected cell(s) in forecasts: {extra_cells}")

            missing_cells = [f"{q} @ {h}" for q, h in expected_cells if (q, h) not in seen_cells]
            if missing_cells:
                sample = missing_cells[:20]
                suffix = f" (and {len(missing_cells) - 20} more)" if len(missing_cells) > 20 else ""
                problems.append(f"missing {len(missing_cells)} cell(s) in forecasts: {sample}{suffix}")

    for elicit in elicits:
        ekey = str(elicit["key"])
        fields = [str(f) for f in elicit["fields"]]
        mono = [str(f) for f in (elicit.get("monotone") or fields)]
        bounds = elicit.get("bounds") or {}
        default_lo = elicit.get("minimum")
        default_hi = elicit.get("maximum")

        val = response.get(ekey)
        if not isinstance(val, dict):
            problems.append(f"{ekey}: must be a JSON object with keys {fields}")
            continue
        if set(val) != set(fields):
            problems.append(f"{ekey}: requires exact keys {fields}, got {sorted(val)}")
            continue
        nums: dict[str, float] = {}
        bad_field = False
        for fname in fields:
            v = val[fname]
            if type(v) not in (int, float) or not math.isfinite(v):
                problems.append(f"{ekey}.{fname}: must be a finite number (got {v!r})")
                bad_field = True
                continue
            lo, hi = bounds.get(fname, (default_lo, default_hi))
            if lo is not None and v < lo:
                problems.append(f"{ekey}.{fname}: value {v} is below minimum {lo}")
                bad_field = True
            if hi is not None and v > hi:
                problems.append(f"{ekey}.{fname}: value {v} exceeds maximum {hi}")
                bad_field = True
            nums[fname] = float(v)
        if bad_field:
            continue
        mono_vals = [nums[f] for f in mono]
        if any(b < a for a, b in zip(mono_vals, mono_vals[1:])):
            ordered = {f: nums[f] for f in mono}
            problems.append(
                f"{ekey}: quantile values {mono} must be ordered from lowest to highest ({ordered})"
            )

    return problems


def load_workspace_forecast(
    workspace_dir: str | Path,
    survey_spec: Mapping[str, Any],
) -> dict[str, Any]:
    """Read and validate `<workspace_dir>/forecast.json` on the host."""
    path = Path(workspace_dir) / FORECAST_FILE
    if not path.is_file():
        raise ValueError(f"Missing {FORECAST_FILE} in workspace")
    try:
        response = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in {FORECAST_FILE}: {exc}") from exc
    problems = validate_workspace_forecast(response, survey_spec)
    if problems:
        raise ValueError(f"Invalid {FORECAST_FILE}: {'; '.join(problems[:10])}")
    return response


def build_submit_validator(
    workspace_dir: str | Path,
    *,
    readonly: Sequence[str] = BASE_READONLY,
    sandbox_backend: str | None = "bwrap",
    timeout_seconds: float = ws_mod.DEFAULT_PYTHON_TIMEOUT,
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
    """Submission tool schema for AIRO workspace mode (answers live in `forecast.json`)."""
    return {
        "description": (
            f"Call ONCE after `{FORECAST_FILE}` is complete and passes `{VALIDATE_SCRIPT}` with zero errors. "
            "Provide a concise overall summary rationale and the key sources you consulted."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "rationale": {
                    "type": "string",
                    "description": "Concise summary of your overall forecast rationale and key drivers.",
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


def _split_block_patterns(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [p.strip() for p in raw.replace("\n", ",").split(",") if p.strip()]


def build_service_job_spec(
    *,
    today: date | str,
    inline_prompt: str,
    groups: Sequence[Mapping[str, Any]],
    by_group: Mapping[str, Sequence[Mapping[str, Any]]],
    horizons: Sequence[str],
    spec: Mapping[str, Any],
    scenarios: Sequence[Mapping[str, Any]],
    policies: Mapping[str, Any],
    condition: Mapping[str, Any],
    elicits: Sequence[Mapping[str, Any]] = (),
    side_only: bool = False,
    ensemble: Mapping[str, Any] | None = None,
    research_backend: str | None = None,
    title: str | None = None,
    idempotency_key: str | None = None,
    max_turns: int = DEFAULT_MAX_TURNS,
) -> dict[str, Any]:
    """Build a validated strictly-blind `ForecastJobSpec v1` (`mode='workspace'`) for `fri-forecastd`."""
    files, survey_spec = build_workspace_files(
        today=today,
        inline_prompt=inline_prompt,
        groups=groups,
        by_group=by_group,
        horizons=horizons,
        spec=spec,
        scenarios=scenarios,
        policies=policies,
        condition=condition,
        elicits=elicits,
        side_only=side_only,
    )
    prompt = build_workspace_prompt(
        today,
        variant=condition["variant"],
        elicit_keys=[e["key"] for e in elicits],
        side_only=side_only,
    )
    backend = research_backend or condition.get("search") or "exa"
    block_patterns = _split_block_patterns(condition.get("url_block_patterns"))

    ws_block: dict[str, Any] = {
        "files": files,
        "readonly": list(BASE_READONLY),
        "allow_python": True,
        "validate_script": VALIDATE_SCRIPT,
        "validate_args": ["--json"],
    }

    job_spec: dict[str, Any] = {
        "schema_version": service_schema.SCHEMA_VERSION,
        "project": "airo",
        "title": title or f"AIRO blind workspace forecast ({survey_spec['date']}, {condition['id']}, scope={survey_spec['scope']})",
        "mode": "workspace",
        "ensemble": dict(ensemble) if ensemble is not None else {"rule": "rule_b"},
        "research": {
            "backend": backend,
            "block_url_patterns": block_patterns,
        },
        "execution": {
            "max_turns": int(max_turns),
        },
        "prompt": prompt,
        "submit_forecast": workspace_submission_tool(),
        "workspace": ws_block,
    }
    if idempotency_key is not None:
        job_spec["idempotency_key"] = idempotency_key
    return service_schema.validate_job_spec(job_spec)
