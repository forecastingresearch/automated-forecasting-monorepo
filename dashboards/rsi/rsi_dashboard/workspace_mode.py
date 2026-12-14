"""Forecast-in-Environment workspace mode for the RSI dashboard.

In workspace mode, NEITHER the RSI survey body NOR any prior forecasts/rationales
are dumped into the prompt. Instead, each panel member works in an isolated
workspace directory containing:

- `README.md` (read-only): short workspace orientation & submission steps
- `survey.md` (read-only): open RSI survey wording, definitions, and resolution criteria
- `survey.json` (read-only): machine-readable survey structure, fields, and numeric bounds
- `validate.py` (read-only): stdlib-only validator invoked via sandboxed `run_python` and
  wired into `submit_validator` to gate `submit_forecast`
- `forecast.json` (writable): pre-populated JSON template matching RSI's exact schema
- `prior_history/` (read-only, optional): mounted via `fri_forecaster.prior_history`
  when `history_scope` is `"ensemble"` or `"self"` (absent in `"none"` blind runs)
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from fri_forecaster import prior_history, workspace as ws_mod
from fri_forecaster.service import schema as service_schema

from . import prior
from .instrument import bounds, fields, parse, selected_sections, survey_prompt, validate

README_FILE = "README.md"
SURVEY_MD_FILE = "survey.md"
SURVEY_JSON_FILE = "survey.json"
VALIDATE_SCRIPT = "validate.py"
FORECAST_FILE = "forecast.json"
PRIOR_HISTORY_FILE = "prior-history.json"
PRIOR_HISTORY_SCHEMA = "rsi-prior-history-v1"

BASE_READONLY = (README_FILE, SURVEY_MD_FILE, SURVEY_JSON_FILE, VALIDATE_SCRIPT)
MAX_SEED_BYTES = service_schema.MAX_WORKSPACE_SEED_BYTES


VALIDATOR_SOURCE = '''#!/usr/bin/env python3
"""Standalone stdlib validator for RSI workspace `forecast.json` submissions."""
import json
import math
from pathlib import Path
import sys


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
        return ["forecast.json must be a JSON object with 'answers' and 'rationales'"]

    extra_top = sorted(set(response) - {"answers", "rationales"})
    if extra_top:
        problems.append(f"unexpected top-level key(s) in forecast.json: {extra_top}")

    answers = response.get("answers")
    reasons = response.get("rationales")
    if not isinstance(answers, dict):
        problems.append("forecast.json 'answers' must be a JSON object")
        answers = {}
    if not isinstance(reasons, dict):
        problems.append("forecast.json 'rationales' must be a JSON object")
        reasons = {}

    sections = survey.get("sections") or []
    expected_sids = [str(s["id"]) for s in sections]
    expected_qmap = {}
    for s in sections:
        for q in s.get("questions") or []:
            expected_qmap[str(q["id"])] = q

    missing_qids = sorted(set(expected_qmap) - set(answers))
    extra_qids = sorted(set(answers) - set(expected_qmap))
    if missing_qids:
        problems.append(f"missing answers for question(s): {missing_qids}")
    if extra_qids:
        problems.append(f"unexpected question(s) in answers: {extra_qids}")

    missing_sids = sorted(set(expected_sids) - set(reasons))
    extra_sids = sorted(set(reasons) - set(expected_sids))
    if missing_sids:
        problems.append(f"missing rationale(s) for section(s): {missing_sids}")
    if extra_sids:
        problems.append(f"unexpected section(s) in rationales: {extra_sids}")

    for sid in expected_sids:
        if sid in reasons:
            r = reasons[sid]
            if not isinstance(r, str) or not r.strip():
                problems.append(f"section {sid!r} requires a non-empty string rationale")

    for qid, q in expected_qmap.items():
        if qid not in answers:
            continue
        values = answers[qid]
        expected_fields = list(q["fields"])
        if not isinstance(values, dict):
            problems.append(f"{qid}: answer must be an object with keys {expected_fields}")
            continue
        if set(values) != set(expected_fields):
            problems.append(f"{qid}: requires exact keys {expected_fields}, got {sorted(values)}")
            continue
        nums = []
        bad_num = False
        for fname in expected_fields:
            val = values[fname]
            if type(val) not in (int, float) or not math.isfinite(val):
                problems.append(f"{qid}.{fname}: must be a finite number (got {val!r})")
                bad_num = True
            else:
                nums.append(val)
        if bad_num:
            continue
        if nums != sorted(nums):
            problems.append(f"{qid}: quantile values must be non-decreasing ({dict(zip(expected_fields, nums))})")
        low = q.get("min")
        high = q.get("max")
        if low is not None and nums[0] < low:
            problems.append(f"{qid}: value {nums[0]} is below minimum {low}")
        if high is not None and nums[-1] > high:
            problems.append(f"{qid}: value {nums[-1]} exceeds maximum {high}")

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


def _save_bytes(path: Path, raw: bytes) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(raw)
    tmp.replace(path)


def build_survey_json(day: str, sections: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Build the read-only machine-readable `survey.json` specification."""
    out_sections = []
    for s in sections:
        out_qs = []
        for q in s["questions"]:
            low, high = bounds(q)
            out_qs.append({
                "id": q["id"],
                "label": q["label"],
                "prompt": q["prompt"],
                "answer": q["answer"],
                "resolution": q["resolution"],
                "fields": list(fields(q)),
                "min": low,
                "max": high,
            })
        out_sections.append({
            "id": s["id"],
            "title": s["title"],
            "intro": s["intro"],
            "questions": out_qs,
        })
    return {
        "schema": "rsi-workspace-survey-v1",
        "date": day,
        "sections": out_sections,
    }


def build_forecast_template(sections: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Build the writable `forecast.json` skeleton matching RSI's exact validation schema."""
    answers: dict[str, dict[str, Any]] = {}
    for s in sections:
        for q in s["questions"]:
            answers[q["id"]] = {name: None for name in fields(q)}
    rationales = {s["id"]: "" for s in sections}
    return {"answers": answers, "rationales": rationales}


def build_readme(
    *,
    day: str,
    history_scope: str = "none",
    history_dir: str = prior_history.DEFAULT_HISTORY_DIR,
) -> str:
    """Build the read-only `README.md` guide placed in each model's workspace."""
    lines = [
        "# FRI Recursive Self-Improvement (RSI) Forecasting Workspace",
        "",
        f"Forecast date: `{day}`",
        "",
        "## Files",
        "",
        f"- `{SURVEY_MD_FILE}` (read-only): full RSI survey instructions, section definitions, questions, and resolution criteria.",
        f"- `{SURVEY_JSON_FILE}` (read-only): structured JSON listing every open question, required field names, and numeric bounds.",
        f"- `{FORECAST_FILE}` (writable): JSON template where you must write all question answers and section rationales.",
        f"- `{VALIDATE_SCRIPT}` (read-only): validator script that checks `{FORECAST_FILE}` against `{SURVEY_JSON_FILE}`.",
    ]
    if history_scope == "ensemble":
        lines.append(
            f"- `{history_dir}/` (read-only): prior RSI rounds including ensemble aggregates and individual model forecasts + full rationales (start with `{history_dir}/README.md` and `{history_dir}/index.json`)."
        )
    elif history_scope == "self":
        lines.append(
            f"- `{history_dir}/` (read-only): your own prior RSI forecasts and full rationales (start with `{history_dir}/README.md` and `{history_dir}/index.json`)."
        )

    lines.extend([
        "",
        "## Workflow",
        "",
        f"1. Read `{SURVEY_MD_FILE}` (and `{SURVEY_JSON_FILE}` as needed) using `read` or `grep`.",
    ])
    step = 2
    if history_scope in ("ensemble", "self"):
        lines.append(
            f"{step}. Inspect `{history_dir}/README.md` and `{history_dir}/index.json` (with `read`, `grep`, or `run_python`) "
            "to review prior forecasts and rationales."
        )
        step += 1
    lines.extend([
        f"{step}. Use `web_search` and `read_page` for current evidence, and `run_python` for calculations or data analysis.",
        f"{step + 1}. Write your complete answers and per-section rationales to `{FORECAST_FILE}`.",
        f"{step + 2}. Run `run_python` with `script=\"{VALIDATE_SCRIPT}\"` until it reports `OK` with zero errors.",
        f"{step + 3}. Call `submit_forecast` once validation passes (submission is gated by `{VALIDATE_SCRIPT}`).",
    ])
    return "\n".join(lines) + "\n"


def build_workspace_prompt(
    day: str,
    *,
    history_scope: str = "none",
    history_dir: str = prior_history.DEFAULT_HISTORY_DIR,
) -> str:
    """Build the short in-environment workspace prompt.

    Strictly points the model to workspace files; NEVER inlines the survey body,
    question wording, or prior forecasts/rationales.
    """
    if history_scope not in prior_history.SCOPES:
        raise ValueError(f"history_scope must be one of {sorted(prior_history.SCOPES)}, got {history_scope!r}")

    lines = [
        f"Today is {day}.",
        "",
        "Complete the Forecasting Research Institute (FRI) Recursive Self-Improvement (RSI) forecasting survey inside your workspace:",
        "",
        f"1. Read `{README_FILE}` and the read-only survey files `{SURVEY_MD_FILE}` and `{SURVEY_JSON_FILE}`.",
    ]
    step = 2
    if history_scope == "ensemble":
        hdir = prior_history._normalize_history_dir(history_dir)
        lines.append(
            f"{step}. Prior RSI forecast history (ensemble aggregates and individual model forecasts with full rationales) "
            f"is mounted read-only under `{hdir}/` (start with `{hdir}/README.md` and `{hdir}/index.json`). "
            "In your section rationales, explain which new evidence mattered and why you moved away from or kept prior forecasts."
        )
        step += 1
    elif history_scope == "self":
        hdir = prior_history._normalize_history_dir(history_dir)
        lines.append(
            f"{step}. Your own prior RSI forecast history (your previous forecasts and full rationales) "
            f"is mounted read-only under `{hdir}/` (start with `{hdir}/README.md` and `{hdir}/index.json`). "
            "In your section rationales, explain which new evidence mattered and why you moved away from or kept your prior forecasts."
        )
        step += 1

    lines.extend([
        f"{step}. Use `web_search` and `read_page` to research current evidence, and `run_python` for any quantitative analysis.",
        f"{step + 1}. Write your complete answers and per-section rationales into the writable file `{FORECAST_FILE}`.",
        f"{step + 2}. Validate `{FORECAST_FILE}` with `run_python` (`script=\"{VALIDATE_SCRIPT}\"`) until it passes with zero problems.",
        f"{step + 3}. Once validation passes, call `submit_forecast` with a concise overall summary rationale and key sources.",
    ])
    return "\n".join(lines)


def build_workspace_files(
    day: str,
    survey: str,
    sections: Sequence[Mapping[str, Any]],
    *,
    excluded: Sequence[str] = (),
    history_scope: str = "none",
    history_dir: str = prior_history.DEFAULT_HISTORY_DIR,
) -> dict[str, str]:
    """Build the core RSI workspace seed files (excluding `prior_history/`)."""
    open_sections = selected_sections(sections, excluded) if excluded else list(sections)
    return {
        README_FILE: build_readme(day=day, history_scope=history_scope, history_dir=history_dir),
        SURVEY_MD_FILE: survey_prompt(survey, excluded) + "\n",
        SURVEY_JSON_FILE: _canonical_json(build_survey_json(day, open_sections)),
        VALIDATE_SCRIPT: VALIDATOR_SOURCE,
        FORECAST_FILE: _canonical_json(build_forecast_template(open_sections)),
    }


def workspace_readonly(
    *,
    history_scope: str = "none",
    history_dir: str = prior_history.DEFAULT_HISTORY_DIR,
) -> tuple[str, ...]:
    """Return read-only workspace paths for an RSI workspace run."""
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
    """Keep all prior rounds (or latest `max_rounds`) that fit within `max_bytes` (default 6 MiB).

    Drops oldest rounds first when needed so BOTH the serialized `prior_history` config
    (for `fri-forecastd` seed-size limits) AND materialized `prior_history/` files stay
    under `max_bytes`. Returns `(kept_rounds, trimmed_count)`.
    """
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
        # Also verify worst-case materialized size (ensemble materializes all models).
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


def freeze_prior_history(
    results_dir: str | Path,
    out_dir: str | Path,
    survey: str,
    sections: Sequence[Mapping[str, Any]],
    *,
    scope: str = "ensemble",
    excluded: Sequence[str] = (),
    exclude_run_id: str | None = None,
    max_rounds: int | None = None,
    base_files: Mapping[str, str | bytes] | None = None,
    history_dir: str = prior_history.DEFAULT_HISTORY_DIR,
    max_bytes: int = MAX_SEED_BYTES,
    rounds_data: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Freeze scoped RSI prior history into `<out_dir>/prior-history.json`.

    Returns `(public_metadata, prior_history_config)`. When `scope == "none"` or no
    prior completed runs exist, returns `(None, empty_config)`.
    """
    if scope not in prior_history.SCOPES:
        raise ValueError(f"history_scope must be one of {sorted(prior_history.SCOPES)}, got {scope!r}")
    if scope == "none":
        return None, prior_history.make_config([], scope="none", history_dir=history_dir, append_prompt=False)

    all_rounds = (
        [dict(r) for r in rounds_data]
        if rounds_data is not None
        else prior.load_workspace_history(
            results_dir,
            survey,
            sections,
            excluded=excluded,
            exclude_run_id=exclude_run_id,
        )
    )
    if not all_rounds:
        return None, prior_history.make_config([], scope=scope, history_dir=history_dir, append_prompt=False)

    kept_rounds, trimmed = fit_rounds_to_budget(
        all_rounds,
        base_files=base_files or {},
        scope=scope,
        history_dir=history_dir,
        max_rounds=max_rounds,
        max_bytes=max_bytes,
    )
    if not kept_rounds:
        raise ValueError(
            f"Prior RSI history exceeds the {max_bytes}-byte workspace seed budget even for a single round"
        )

    cfg = prior_history.make_config(
        kept_rounds,
        scope=scope,
        history_dir=history_dir,
        max_rounds=max_rounds,
        append_prompt=False,
    )
    payload = {
        "schema": PRIOR_HISTORY_SCHEMA,
        "prior_history": cfg,
    }
    raw = _canonical_json(payload).encode("utf-8")
    sha = hashlib.sha256(raw).hexdigest()
    target = Path(out_dir) / PRIOR_HISTORY_FILE
    _save_bytes(target, raw)

    latest = kept_rounds[-1]
    meta: dict[str, Any] = {
        "file": PRIOR_HISTORY_FILE,
        "sha256": sha,
        "scope": scope,
        "dir": cfg["dir"],
        "rounds": len(kept_rounds),
        "rounds_available": len(all_rounds),
        "rounds_trimmed_for_budget": trimmed,
        "latest_date": latest["date"],
        "latest_run_id": latest["run_id"],
        "source_runs": [r["run_id"] for r in kept_rounds],
    }
    return meta, cfg


def verify_frozen_history(run_dir: str | Path, prior_meta: Mapping[str, Any]) -> tuple[Path, dict[str, Any]]:
    """Verify the pinned `prior-history.json` inside `run_dir` and return `(resolved_path, config)`."""
    if not isinstance(prior_meta, Mapping):
        raise ValueError("prior_history metadata must be an object")
    filename = prior_meta.get("file")
    expected_sha = prior_meta.get("sha256")
    if (
        not isinstance(filename, str)
        or not filename
        or Path(filename).name != filename
        or not isinstance(expected_sha, str)
        or len(expected_sha) != 64
    ):
        raise ValueError("Invalid prior_history metadata")
    path = Path(run_dir) / filename
    if not path.is_file():
        raise ValueError(f"Missing frozen prior history file: {filename}")
    raw = path.read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != expected_sha:
        raise ValueError(f"Frozen prior history hash mismatch: {filename}")
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, Mapping) or parsed.get("schema") != PRIOR_HISTORY_SCHEMA:
        raise ValueError(f"Unrecognized prior history schema in {filename}")
    cfg = prior_history.validate_config(parsed.get("prior_history"))
    if cfg["scope"] != prior_meta.get("scope") or cfg["dir"] != prior_meta.get("dir"):
        raise ValueError("Frozen prior history config disagrees with plan metadata")
    return path.resolve(), cfg


def load_workspace_forecast(workspace_dir: str | Path, sections: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Read and validate `<workspace_dir>/forecast.json` against RSI's canonical schema."""
    path = Path(workspace_dir) / FORECAST_FILE
    if not path.is_file():
        raise ValueError(f"Missing {FORECAST_FILE} in workspace")
    try:
        response = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in {FORECAST_FILE}: {exc}") from exc
    if not isinstance(response, dict):
        raise ValueError(f"{FORECAST_FILE} must contain a JSON object")
    extra_top = set(response) - {"answers", "rationales"}
    if extra_top:
        raise ValueError(f"Unexpected top-level key(s) in {FORECAST_FILE}: {sorted(extra_top)}")
    validate(sections, response)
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
    """Submission tool schema for RSI workspace mode (answers live in `forecast.json`)."""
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
                    "description": "Concise summary of your overall RSI outlook and key drivers.",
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
    day: str,
    survey: str,
    sections: Sequence[Mapping[str, Any]] | None = None,
    excluded: Sequence[str] = (),
    prior_rounds: Sequence[Mapping[str, Any]] = (),
    history_scope: str = "ensemble",
    max_history_rounds: int | None = None,
    history_dir: str = prior_history.DEFAULT_HISTORY_DIR,
    ensemble: Mapping[str, Any] | None = None,
    research_backend: str = "exa",
    block_domains: Sequence[str] = (),
    title: str | None = None,
    idempotency_key: str | None = None,
    max_turns: int = service_schema.DEFAULT_WORKSPACE_MAX_TURNS,
) -> dict[str, Any]:
    """Build a validated `ForecastJobSpec v1` (`mode='workspace'`) for running RSI on `fri-forecastd`."""
    parsed_sections = list(sections) if sections is not None else parse(survey)
    effective_scope = history_scope
    base_files = build_workspace_files(
        day,
        survey,
        parsed_sections,
        excluded=excluded,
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
    prompt = build_workspace_prompt(day, history_scope=effective_scope, history_dir=history_dir)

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
        "project": "rsi",
        "title": title or f"RSI workspace forecast ({day}, scope={effective_scope})",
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
