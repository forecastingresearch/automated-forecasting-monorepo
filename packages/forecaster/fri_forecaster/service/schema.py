"""Canonical ForecastJobSpec v1 validation, cost estimation, prompt compilation, and aggregation."""
from __future__ import annotations

import base64
import csv
import io
import json
import math
import os
from pathlib import Path
import re
import tarfile
import threading
from typing import Any
import zipfile

from fri_forecaster import prior_history as prior_history_mod, quorum_browser as quorum_mod, workspace as ws_mod

from .panel_resolver import (
    ECI_WEIGHT_HALF_LIFE,
    PANEL_K,
    eci_weights,
    validate_explicit_model_spec,
    weighted_mean,
)

SCHEMA_VERSION = "1"
ALLOWED_MODES = frozenset({"questions", "raw_prompt", "workspace", "quorum"})
ALLOWED_ANSWER_TYPES = frozenset({"binary", "percentile", "numeric", "categorical"})
ALLOWED_RESEARCH_BACKENDS = frozenset({"exa", "exa-lite", "tavily", "keenable", "perplexity-fast"})
ALLOWED_BATCH_MODES = frozenset({"batched", "per_question"})
ALLOWED_ENSEMBLE_RULES = frozenset({"rule_b", "explicit"})

DEFAULT_QUANTILES = (0.1, 0.25, 0.5, 0.75, 0.9)
# Empirical turn-count baselines used only for preflight cost estimation when
# `execution.max_turns` is unlimited (None) or explicitly raised above typical usage.
# All four service modes default to unlimited steps (`max_turns = None`).
# Based on forecast-prod history (0/1,291 attempts hit a turn limit; observed maxima:
# questions=30, raw_prompt=38, quorum=83, workspace=126).
ESTIMATE_REFERENCE_TURNS = 100
ESTIMATE_WORKSPACE_REFERENCE_TURNS = 150
ESTIMATE_QUORUM_REFERENCE_TURNS = 120
# Backward-compatible alias retained for dashboard callers (AIRO/RSI) that pass
# an explicit workspace turn limit; not used as a default by the job service.
DEFAULT_WORKSPACE_MAX_TURNS = ESTIMATE_WORKSPACE_REFERENCE_TURNS
DEFAULT_PER_CALL_TIMEOUT_SEC = 10800  # 3 hours (never impose short arbitrary timeouts)
DEFAULT_MAX_RETRIES = 2

MAX_WORKSPACE_SEED_FILES = 200
MAX_WORKSPACE_SEED_BYTES = 6 * 1024 * 1024  # 6 MiB decoded seed payload (fits within 10 MiB request limit even base64-encoded)
MAX_WORKSPACE_VALIDATE_ARGS = 32
_QUORUM_ALLOWED_KEYS = frozenset({
    "url",
    "dry_run",
    "participant_prefix",
    "instructions",
    "include_screenshots",
    "max_pages",
})
_WORKSPACE_ALLOWED_KEYS = frozenset({
    "files",
    "readonly",
    "ensure_dirs",
    "allow_python",
    "python_timeout_sec",
    "validate_script",
    "validate_args",
    "prior_history",
})
_ATTEMPT_ARCHIVE_ALLOWLIST = frozenset({
    "events.jsonl",
    "stderr.txt",
    "prompt.txt",
    "system.txt",
    "final.json",
    "model.json",
    "fatal.json",
    "spec.json",
    "stream_diagnostics.jsonl",
})

_PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_QID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")
_QUANTILE_NUM_RE = re.compile(r"^(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")

# Conservative preflight cost heuristic (USD) when no calibrated history is supplied.
DEFAULT_BASE_COST_PER_MODEL_CALL_USD = 0.85
DEFAULT_COST_PER_ITEM_PER_MODEL_USD = 0.20
DEFAULT_EXA_COST_PER_MODEL_CALL_USD = 0.15
DEFAULT_WORKSPACE_COST_PER_MODEL_USD = 8.00
DEFAULT_WORKSPACE_RESEARCH_COST_USD = 0.30
DEFAULT_QUORUM_COST_PER_MODEL_USD = 6.00
DEFAULT_QUORUM_RESEARCH_COST_USD = 0.75


class SpecValidationError(ValueError):
    """Raised when a ForecastJobSpec v1 payload fails schema validation."""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_finite_num(v: Any) -> bool:
    return _is_num(v) and math.isfinite(float(v))


def parse_quantile_key(raw_key: Any) -> float | None:
    """Parse a percentile/quantile map key into a canonical float strictly in (0, 1).

    Defensively strips surrounding whitespace and matching outer single/double quote pairs
    (e.g. ``'"0.5"'``, ``"'0.9'"``, ``' "0.25" '``) before float parsing so models that emit
    quoted JSON object keys are handled cleanly, while rejecting mismatched quotes,
    non-numeric labels, booleans, underscores, NaN/Inf, and values outside ``(0, 1)``.
    """
    if isinstance(raw_key, bool):
        return None
    if isinstance(raw_key, (int, float)):
        val = float(raw_key)
    elif isinstance(raw_key, str):
        s = raw_key.strip()
        while len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
            s = s[1:-1].strip()
        if not s or not _QUANTILE_NUM_RE.fullmatch(s):
            return None
        try:
            val = float(s)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(val) or not (0.0 < val < 1.0):
        return None
    rounded = round(val, 6)
    if not (0.0 < rounded < 1.0):
        return None
    return rounded


def normalize_quantile_key(raw_key: Any) -> str | None:
    """Return the canonical string form (e.g. ``'0.5'``) of a valid quantile key, else ``None``."""
    qv = parse_quantile_key(raw_key)
    return str(qv) if qv is not None else None


def normalize_percentile_map(raw_pcts: Any, *, keep_invalid: bool = True) -> dict[str, Any]:
    """Normalize quoted/padded/equivalent quantile keys in a ``percentiles`` mapping.

    - Exact canonical keys (e.g. ``'0.5'``) take precedence over quoted or non-canonical
      variants (e.g. ``'"0.5"'``, ``"'0.50'"``) regardless of insertion order.
    - Non-canonical valid quantile keys are normalized to ``str(round(q, 6))``.
    - When ``keep_invalid=True`` (default), keys that fail ``parse_quantile_key`` are
      preserved verbatim rather than silently dropped or coerced.
      When ``keep_invalid=False``, only valid quantile keys are included.
    """
    if not isinstance(raw_pcts, dict):
        return {}
    exact_keys = {
        k
        for k in raw_pcts
        if isinstance(k, str) and normalize_quantile_key(k) == k
    }
    normalized: dict[str, Any] = {}
    for raw_k, raw_v in raw_pcts.items():
        canon = normalize_quantile_key(raw_k)
        if canon is not None:
            if isinstance(raw_k, str) and raw_k == canon:
                normalized[canon] = raw_v
            elif canon not in exact_keys and canon not in normalized:
                normalized[canon] = raw_v
        elif keep_invalid:
            key_str = raw_k if isinstance(raw_k, str) else str(raw_k)
            if key_str not in exact_keys and key_str not in normalized:
                normalized[key_str] = raw_v
    return normalized


def normalize_question_cells(spec: dict, cells: Any) -> dict:
    """Return a copy of ``cells`` with percentile map keys normalized for percentile questions."""
    if not isinstance(cells, dict):
        return {}
    if spec.get("mode") != "questions":
        return dict(cells)
    pct_qids = {
        q["id"]
        for q in (spec.get("questions") or [])
        if isinstance(q, dict) and q.get("answer_type") == "percentile" and q.get("id")
    }
    if not pct_qids:
        return dict(cells)
    out: dict = {}
    for cell_key, cell in cells.items():
        if isinstance(cell, dict):
            qid = cell.get("question_id") or (
                cell_key.split("|", 1)[0] if isinstance(cell_key, str) and "|" in cell_key else cell_key
            )
            raw_pcts = cell.get("percentiles")
            if qid in pct_qids and isinstance(raw_pcts, dict):
                norm_pcts = normalize_percentile_map(raw_pcts, keep_invalid=True)
                out[cell_key] = {**cell, "percentiles": norm_pcts} if norm_pcts != raw_pcts else cell
                continue
        out[cell_key] = cell
    return out


def normalize_quorum_answer(answer: Any) -> dict:
    """Return a copy of a Quorum ``answer`` dict with percentile map keys normalized."""
    if not isinstance(answer, dict):
        return {}
    answers_list = answer.get("answers")
    if not isinstance(answers_list, list):
        return dict(answer)
    changed = False
    norm_answers: list[Any] = []
    for item in answers_list:
        if (
            isinstance(item, dict)
            and item.get("answer_type") == "percentile"
            and isinstance(item.get("percentiles"), dict)
        ):
            raw_pcts = item["percentiles"]
            norm_pcts = normalize_percentile_map(raw_pcts, keep_invalid=True)
            if norm_pcts != raw_pcts:
                norm_answers.append({**item, "percentiles": norm_pcts})
                changed = True
                continue
        norm_answers.append(item)
    return {**answer, "answers": norm_answers} if changed else dict(answer)


def validate_job_spec(raw: Any) -> dict:
    """Validate and normalize a canonical ForecastJobSpec v1 dict.

    Returns a normalized deep-copied dict, or raises SpecValidationError.
    """
    errors: list[str] = []
    if not isinstance(raw, dict):
        raise SpecValidationError(["request body must be a JSON object"])

    schema_version = str(raw.get("schema_version", "")).strip()
    if schema_version != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION!r}")

    idempotency_key = raw.get("idempotency_key")
    if idempotency_key is not None:
        if not isinstance(idempotency_key, str) or not _IDEMPOTENCY_RE.fullmatch(idempotency_key.strip()):
            errors.append("idempotency_key must match [A-Za-z0-9._:-]{1,128}")
        else:
            idempotency_key = idempotency_key.strip()

    project = raw.get("project")
    if not isinstance(project, str) or not _PROJECT_RE.fullmatch(project.strip()):
        errors.append("project must be a lowercase slug matching [a-z0-9][a-z0-9_-]{0,63}")
    else:
        project = project.strip()

    title = raw.get("title")
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 300:
        errors.append("title must be a non-empty string (<= 300 chars)")
    else:
        title = title.strip()

    mode = raw.get("mode")
    if mode not in ALLOWED_MODES:
        errors.append(f"mode must be one of {sorted(ALLOWED_MODES)}")

    # Ensemble settings
    ens_raw = raw.get("ensemble") if raw.get("ensemble") is not None else {}
    if not isinstance(ens_raw, dict):
        errors.append("ensemble must be an object")
        ens_raw = {}
    rule = ens_raw.get("rule", "rule_b")
    if rule not in ALLOWED_ENSEMBLE_RULES:
        errors.append(f"ensemble.rule must be one of {sorted(ALLOWED_ENSEMBLE_RULES)}")
    default_require_all_keys = rule == "explicit"
    require_all_keys = ens_raw.get("require_all_keys", default_require_all_keys)
    if not isinstance(require_all_keys, bool):
        errors.append("ensemble.require_all_keys must be a boolean")
    k = ens_raw.get("k", PANEL_K)
    if not _is_int(k) or k < 1 or k > 8:
        errors.append("ensemble.k must be an integer between 1 and 8")
    if ens_raw.get("allow_openrouter") or ens_raw.get("provider") == "openrouter":
        errors.append("OpenRouter routing is disallowed; direct lab APIs only")
    ensemble: dict[str, Any] = {
        "rule": rule,
        "require_all_keys": bool(require_all_keys) if isinstance(require_all_keys, bool) else default_require_all_keys,
        "k": int(k) if _is_int(k) else PANEL_K,
    }
    if rule == "explicit":
        raw_models = ens_raw.get("models")
        norm_models: list[str] = []
        if not isinstance(raw_models, list) or not raw_models or len(raw_models) > 8:
            errors.append("ensemble.models must be a non-empty list of 1..8 'provider/model' strings when rule='explicit'")
        else:
            for idx, raw_m in enumerate(raw_models):
                try:
                    m = validate_explicit_model_spec(raw_m)
                except ValueError as exc:
                    errors.append(f"ensemble.models[{idx}]: {exc}")
                    continue
                prov = m.split("/", 1)[0].strip().lower()
                if prov == "openrouter":
                    errors.append(f"ensemble.models[{idx}] ({m!r}): OpenRouter routing is disallowed; direct lab APIs only")
                    continue
                norm_models.append(m)
        ensemble["models"] = norm_models
        ensemble["k"] = len(norm_models) or 1

    # Research settings
    res_raw = raw.get("research") if raw.get("research") is not None else {}
    if not isinstance(res_raw, dict):
        errors.append("research must be an object")
        res_raw = {}
    backend = res_raw.get("backend", "exa")
    if backend not in ALLOWED_RESEARCH_BACKENDS:
        errors.append(f"research.backend must be one of {sorted(ALLOWED_RESEARCH_BACKENDS)}")
    min_research = res_raw.get("min_research", 0)
    if not _is_int(min_research) or min_research != 0:
        errors.append("research.min_research must be 0 in Phase 1 (baseline condition does not enforce a research floor)")
    block_patterns_raw = res_raw.get("block_url_patterns", [])
    block_patterns: list[str] = []
    if not isinstance(block_patterns_raw, list) or not all(isinstance(p, str) for p in block_patterns_raw):
        errors.append("research.block_url_patterns must be a list of regex strings")
    else:
        for idx, pat in enumerate(block_patterns_raw):
            p = pat.strip()
            if not p:
                continue
            if "," in p or "\n" in p:
                errors.append(f"research.block_url_patterns[{idx}] must not contain commas or newlines")
                continue
            try:
                re.compile(p, re.I)
            except re.error as exc:
                errors.append(f"research.block_url_patterns[{idx}] invalid regex: {exc}")
            else:
                block_patterns.append(p)
    block_domains_raw = res_raw.get("block_domains", [])
    block_domains: list[str] = []
    if not isinstance(block_domains_raw, list) or not all(isinstance(d, str) for d in block_domains_raw):
        errors.append("research.block_domains must be a list of hostnames")
    else:
        for idx, dom in enumerate(block_domains_raw):
            d = dom.strip().lower()
            if not d:
                continue
            if not _DOMAIN_RE.fullmatch(d):
                errors.append(f"research.block_domains[{idx}] invalid hostname {dom!r}")
            else:
                block_domains.append(d)
    research = {
        "backend": backend,
        "min_research": int(min_research) if _is_int(min_research) else 0,
        "block_url_patterns": block_patterns,
        "block_domains": block_domains,
    }

    # Execution settings
    exec_raw = raw.get("execution") if raw.get("execution") is not None else {}
    if not isinstance(exec_raw, dict):
        errors.append("execution must be an object")
        exec_raw = {}
    batch_mode = exec_raw.get("batch_mode", "batched")
    if batch_mode not in ALLOWED_BATCH_MODES:
        errors.append(f"execution.batch_mode must be one of {sorted(ALLOWED_BATCH_MODES)}")
    raw_max_turns = exec_raw.get("max_turns", None)
    if raw_max_turns is None or (_is_int(raw_max_turns) and raw_max_turns == 0):
        max_turns: int | None = None
    elif _is_int(raw_max_turns) and raw_max_turns >= 1:
        max_turns = int(raw_max_turns)
    else:
        errors.append("execution.max_turns must be null, 0 (unlimited), or a positive integer")
        max_turns = None
    if mode == "workspace":
        per_call_timeout_sec = exec_raw.get("per_call_timeout_sec", None)
        if per_call_timeout_sec is not None and (not _is_int(per_call_timeout_sec) or per_call_timeout_sec < 60):
            errors.append("execution.per_call_timeout_sec must be null (no arbitrary timeout) or an integer >= 60")
    else:
        per_call_timeout_sec = exec_raw.get("per_call_timeout_sec", DEFAULT_PER_CALL_TIMEOUT_SEC)
        if not _is_int(per_call_timeout_sec) or per_call_timeout_sec < 60:
            errors.append("execution.per_call_timeout_sec must be an integer >= 60")
    max_retries = exec_raw.get("max_retries", DEFAULT_MAX_RETRIES)
    if not _is_int(max_retries) or max_retries < 0 or max_retries > 5:
        errors.append("execution.max_retries must be an integer between 0 and 5")
    if "confirm_over_budget" in exec_raw:
        errors.append(
            "execution.confirm_over_budget is no longer supported; "
            "jobs exceeding auto_approve_usd require browser approval"
        )
    execution = {
        "batch_mode": batch_mode,
        "max_turns": max_turns,
        "per_call_timeout_sec": (
            int(per_call_timeout_sec)
            if _is_int(per_call_timeout_sec)
            else (None if mode == "workspace" else DEFAULT_PER_CALL_TIMEOUT_SEC)
        ),
        "max_retries": int(max_retries) if _is_int(max_retries) else DEFAULT_MAX_RETRIES,
    }

    normalized: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "idempotency_key": idempotency_key,
        "project": project,
        "title": title,
        "mode": mode,
        "ensemble": ensemble,
        "research": research,
        "execution": execution,
    }

    if mode == "questions":
        questions_raw = raw.get("questions")
        if not isinstance(questions_raw, list) or not questions_raw:
            errors.append("questions must be a non-empty list when mode='questions'")
        elif len(questions_raw) > 200:
            errors.append("questions list cannot exceed 200 items per job")
        else:
            seen_ids: set[str] = set()
            norm_questions: list[dict] = []
            for idx, q in enumerate(questions_raw):
                prefix = f"questions[{idx}]"
                if not isinstance(q, dict):
                    errors.append(f"{prefix} must be an object")
                    continue
                qid = q.get("id")
                if not isinstance(qid, str) or not _QID_RE.fullmatch(qid.strip()):
                    errors.append(f"{prefix}.id must match [A-Za-z0-9._-]{{1,128}}")
                    continue
                qid = qid.strip()
                if qid in seen_ids:
                    errors.append(f"{prefix}.id {qid!r} is duplicated")
                    continue
                seen_ids.add(qid)

                qtext = q.get("question")
                if not isinstance(qtext, str) or not qtext.strip():
                    errors.append(f"{prefix}.question must be a non-empty string")
                    continue
                res_crit = q.get("resolution_criteria", "")
                if not isinstance(res_crit, str):
                    errors.append(f"{prefix}.resolution_criteria must be a string")
                    res_crit = ""
                bg = q.get("background", "")
                if not isinstance(bg, str):
                    errors.append(f"{prefix}.background must be a string")
                    bg = ""

                atype = q.get("answer_type")
                if atype not in ALLOWED_ANSWER_TYPES:
                    errors.append(f"{prefix}.answer_type must be one of {sorted(ALLOWED_ANSWER_TYPES)}")
                    continue

                horizons_raw = q.get("horizons")
                if horizons_raw is None:
                    horizons = ["default"]
                elif (
                    isinstance(horizons_raw, list)
                    and horizons_raw
                    and all(isinstance(h, str) and h.strip() and "|" not in h for h in horizons_raw)
                ):
                    horizons = [h.strip() for h in horizons_raw]
                    if len(set(horizons)) != len(horizons):
                        errors.append(f"{prefix}.horizons must not contain duplicates")
                else:
                    errors.append(f"{prefix}.horizons must be a non-empty list of strings without '|'")
                    horizons = ["default"]

                nq: dict[str, Any] = {
                    "id": qid,
                    "question": qtext.strip(),
                    "resolution_criteria": res_crit.strip(),
                    "background": bg.strip(),
                    "answer_type": atype,
                    "horizons": horizons,
                }

                if atype == "percentile":
                    qs = q.get("quantiles", list(DEFAULT_QUANTILES))
                    if (
                        not isinstance(qs, list)
                        or len(qs) < 2
                        or not all(_is_num(x) and 0.0 < float(x) < 1.0 for x in qs)
                    ):
                        errors.append(f"{prefix}.quantiles must be a list of >=2 numbers strictly between 0 and 1")
                    else:
                        qfloats = [round(float(x), 6) for x in qs]
                        if qfloats != sorted(set(qfloats)):
                            errors.append(f"{prefix}.quantiles must be strictly increasing")
                        nq["quantiles"] = qfloats
                    if q.get("unit") is not None:
                        nq["unit"] = str(q["unit"])
                    for bound in ("min_value", "max_value"):
                        if q.get(bound) is not None:
                            if not _is_num(q[bound]):
                                errors.append(f"{prefix}.{bound} must be a number")
                            else:
                                nq[bound] = float(q[bound])

                elif atype == "numeric":
                    if q.get("unit") is not None:
                        nq["unit"] = str(q["unit"])
                    for bound in ("min_value", "max_value"):
                        if q.get(bound) is not None:
                            if not _is_num(q[bound]):
                                errors.append(f"{prefix}.{bound} must be a number")
                            else:
                                nq[bound] = float(q[bound])

                elif atype == "categorical":
                    opts = q.get("options")
                    if (
                        not isinstance(opts, list)
                        or len(opts) < 2
                        or not all(isinstance(o, str) and o.strip() for o in opts)
                    ):
                        errors.append(f"{prefix}.options must be a list of >=2 non-empty strings for categorical")
                    else:
                        cleaned_opts = [o.strip() for o in opts]
                        if len(set(cleaned_opts)) != len(cleaned_opts):
                            errors.append(f"{prefix}.options must be distinct")
                        nq["options"] = cleaned_opts

                norm_questions.append(nq)
            normalized["questions"] = norm_questions

    elif mode == "raw_prompt":
        prompt = raw.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            errors.append("prompt must be a non-empty string when mode='raw_prompt'")
        cell_schema = raw.get("cell_schema")
        if not isinstance(cell_schema, dict) or not cell_schema:
            errors.append("cell_schema must be a non-empty JSON schema object when mode='raw_prompt'")
        key_fields = raw.get("key_fields")
        if not isinstance(key_fields, list) or not key_fields or not all(isinstance(k, str) and k.strip() for k in key_fields):
            errors.append("key_fields must be a non-empty list of strings when mode='raw_prompt'")
        allowed_keys = raw.get("allowed_keys")
        if not isinstance(allowed_keys, list) or not allowed_keys or not all(isinstance(k, str) and k.strip() for k in allowed_keys):
            errors.append("allowed_keys must be a non-empty list of strings when mode='raw_prompt'")
        submit_forecast = raw.get("submit_forecast")
        if submit_forecast is not None and (not isinstance(submit_forecast, dict) or not isinstance(submit_forecast.get("description"), str)):
            errors.append("submit_forecast, if provided, must be an object with a string 'description'")
        submit_cells = raw.get("submit_cells")
        if submit_cells is not None and (not isinstance(submit_cells, dict) or not isinstance(submit_cells.get("description"), str)):
            errors.append("submit_cells, if provided, must be an object with a string 'description'")
        flat_context = raw.get("flat_context")
        if flat_context is not None and not isinstance(flat_context, (bool, dict)):
            errors.append("flat_context, if provided, must be a boolean or object")

        normalized["prompt"] = prompt if isinstance(prompt, str) else ""
        normalized["cell_schema"] = cell_schema if isinstance(cell_schema, dict) else {}
        normalized["key_fields"] = list(key_fields) if isinstance(key_fields, list) else []
        normalized["allowed_keys"] = list(allowed_keys) if isinstance(allowed_keys, list) else []
        if submit_forecast is not None:
            normalized["submit_forecast"] = submit_forecast
        if submit_cells is not None:
            normalized["submit_cells"] = submit_cells
        if flat_context is not None:
            normalized["flat_context"] = flat_context

    elif mode == "workspace":
        prompt = raw.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            errors.append("prompt must be a non-empty string when mode='workspace'")

        submit_forecast = raw.get("submit_forecast")
        if submit_forecast is not None:
            if not isinstance(submit_forecast, dict) or not isinstance(submit_forecast.get("description"), str) or not submit_forecast["description"].strip():
                errors.append("submit_forecast, if provided, must be an object with a non-empty string 'description'")
            elif "parameters" in submit_forecast:
                sf_params = submit_forecast["parameters"]
                if not isinstance(sf_params, dict) or sf_params.get("type") != "object":
                    errors.append("submit_forecast.parameters, if provided, must be a JSON Schema object with type='object'")

        ws_raw = raw.get("workspace") if raw.get("workspace") is not None else {}
        if not isinstance(ws_raw, dict):
            errors.append("workspace must be an object when mode='workspace'")
            ws_raw = {}
        unknown_ws = sorted(set(ws_raw) - _WORKSPACE_ALLOWED_KEYS)
        if unknown_ws:
            errors.append(f"workspace contains unsupported key(s): {unknown_ws}")

        files_raw = ws_raw.get("files") if ws_raw.get("files") is not None else {}
        norm_files: dict[str, Any] = {}
        total_seed_bytes = 0
        if not isinstance(files_raw, dict):
            errors.append("workspace.files must be an object mapping relative path -> text or {encoding, content}")
        elif len(files_raw) > MAX_WORKSPACE_SEED_FILES:
            errors.append(f"workspace.files cannot exceed {MAX_WORKSPACE_SEED_FILES} files")
        else:
            for raw_path, val in files_raw.items():
                try:
                    norm_p = ws_mod._normalize_rel_posix(str(raw_path))
                    if norm_p == ".":
                        raise ValueError("file path cannot be '.'")
                except (ValueError, PermissionError) as exc:
                    errors.append(f"workspace.files[{raw_path!r}]: {exc}")
                    continue
                if norm_p in norm_files:
                    errors.append(f"workspace.files[{raw_path!r}]: duplicate normalized path {norm_p!r}")
                    continue
                if isinstance(val, str):
                    encoded_len = len(val.encode("utf-8"))
                    total_seed_bytes += encoded_len
                    norm_files[norm_p] = val
                elif isinstance(val, dict):
                    enc = val.get("encoding", "utf-8")
                    content = val.get("content")
                    if enc not in ("utf-8", "base64") or not isinstance(content, str):
                        errors.append(f"workspace.files[{raw_path!r}]: object entry must have encoding in ('utf-8', 'base64') and string content")
                        continue
                    if enc == "base64":
                        try:
                            decoded = base64.b64decode(content.encode("ascii"), validate=True)
                        except Exception as exc:
                            errors.append(f"workspace.files[{raw_path!r}]: invalid base64 content ({exc})")
                            continue
                        total_seed_bytes += len(decoded)
                        norm_files[norm_p] = {"encoding": "base64", "content": content}
                    else:
                        total_seed_bytes += len(content.encode("utf-8"))
                        norm_files[norm_p] = content
                else:
                    errors.append(f"workspace.files[{raw_path!r}]: value must be a string or {{encoding, content}} object")
            if total_seed_bytes > MAX_WORKSPACE_SEED_BYTES:
                errors.append(f"workspace.files total decoded size ({total_seed_bytes} bytes) exceeds limit ({MAX_WORKSPACE_SEED_BYTES} bytes)")

        def _norm_rel_list(field_name: str, val: Any) -> list[str]:
            if val is None:
                return []
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                errors.append(f"workspace.{field_name} must be a list of relative path strings")
                return []
            out: list[str] = []
            for idx, item in enumerate(val):
                try:
                    np = ws_mod._normalize_rel_posix(item)
                    if np == ".":
                        raise ValueError("path cannot be '.'")
                except (ValueError, PermissionError) as exc:
                    errors.append(f"workspace.{field_name}[{idx}] ({item!r}): {exc}")
                    continue
                if np not in out:
                    out.append(np)
            return out

        norm_readonly = _norm_rel_list("readonly", ws_raw.get("readonly"))
        norm_ensure_dirs = _norm_rel_list("ensure_dirs", ws_raw.get("ensure_dirs"))

        allow_python = ws_raw.get("allow_python", True)
        if not isinstance(allow_python, bool):
            errors.append("workspace.allow_python must be a boolean")
            allow_python = True

        python_timeout_sec = ws_raw.get("python_timeout_sec", ws_mod.DEFAULT_PYTHON_TIMEOUT)
        if (
            not _is_num(python_timeout_sec)
            or not math.isfinite(float(python_timeout_sec))
            or float(python_timeout_sec) < 1.0
            or float(python_timeout_sec) > ws_mod.MAX_PYTHON_TIMEOUT
        ):
            errors.append(f"workspace.python_timeout_sec must be a number between 1 and {int(ws_mod.MAX_PYTHON_TIMEOUT)}")
            python_timeout_sec = ws_mod.DEFAULT_PYTHON_TIMEOUT

        validate_script_raw = ws_raw.get("validate_script")
        validate_script: str | None = None
        if validate_script_raw is not None:
            if not isinstance(validate_script_raw, str) or not validate_script_raw.strip():
                errors.append("workspace.validate_script must be a non-empty relative path string")
            else:
                try:
                    vs = ws_mod._normalize_rel_posix(validate_script_raw)
                    if vs == ".":
                        raise ValueError("validate_script cannot be '.'")
                    validate_script = vs
                except (ValueError, PermissionError) as exc:
                    errors.append(f"workspace.validate_script ({validate_script_raw!r}): {exc}")
                else:
                    if validate_script not in norm_files:
                        errors.append(f"workspace.validate_script {validate_script!r} must be provided in workspace.files")
                    elif validate_script not in norm_readonly:
                        norm_readonly.append(validate_script)

        validate_args_raw = ws_raw.get("validate_args", [])
        validate_args: list[str] = []
        if validate_args_raw is None:
            validate_args_raw = []
        if not isinstance(validate_args_raw, list) or len(validate_args_raw) > MAX_WORKSPACE_VALIDATE_ARGS:
            errors.append(f"workspace.validate_args must be a list of at most {MAX_WORKSPACE_VALIDATE_ARGS} strings")
        else:
            for idx, arg in enumerate(validate_args_raw):
                if not isinstance(arg, str) or "\x00" in arg:
                    errors.append(f"workspace.validate_args[{idx}] must be a string without NUL bytes")
                else:
                    validate_args.append(arg)

        prior_history_raw = ws_raw.get("prior_history")
        norm_prior_history: dict[str, Any] | None = None
        if prior_history_raw is not None:
            try:
                norm_prior_history = prior_history_mod.validate_config(prior_history_raw)
            except (ValueError, PermissionError) as exc:
                errors.append(f"workspace.{exc}")
            else:
                if norm_prior_history["scope"] != "none":
                    try:
                        prior_history_mod.check_no_path_collisions(norm_files, norm_prior_history["dir"])
                    except (ValueError, PermissionError) as exc:
                        errors.append(f"workspace.{exc}")
                    else:
                        ph_bytes = len(json.dumps(norm_prior_history, ensure_ascii=False, allow_nan=False).encode("utf-8"))
                        if total_seed_bytes + ph_bytes > MAX_WORKSPACE_SEED_BYTES:
                            errors.append(
                                f"workspace.files + workspace.prior_history total size "
                                f"({total_seed_bytes + ph_bytes} bytes) exceeds limit ({MAX_WORKSPACE_SEED_BYTES} bytes)"
                            )
                        if norm_prior_history["dir"] not in norm_readonly:
                            norm_readonly.append(norm_prior_history["dir"])

        normalized["prompt"] = prompt if isinstance(prompt, str) else ""
        if submit_forecast is not None:
            normalized["submit_forecast"] = submit_forecast
        ws_norm_obj: dict[str, Any] = {
            "files": norm_files,
            "readonly": norm_readonly,
            "ensure_dirs": norm_ensure_dirs,
            "allow_python": bool(allow_python),
            "python_timeout_sec": float(python_timeout_sec),
            "validate_script": validate_script,
            "validate_args": validate_args,
        }
        if norm_prior_history is not None:
            ws_norm_obj["prior_history"] = norm_prior_history
        normalized["workspace"] = ws_norm_obj

    elif mode == "quorum":
        q_raw = raw.get("quorum")
        if not isinstance(q_raw, dict):
            errors.append("quorum must be an object when mode='quorum'")
            q_raw = {}
        unknown_q = sorted(set(q_raw) - _QUORUM_ALLOWED_KEYS)
        if unknown_q:
            errors.append(f"quorum contains unsupported key(s): {unknown_q}")

        raw_url = q_raw.get("url")
        norm_url = ""
        try:
            norm_url = quorum_mod.validate_quorum_url(raw_url)
        except ValueError as exc:
            errors.append(f"quorum.url: {exc}")

        dry_run = q_raw.get("dry_run", True)
        if not isinstance(dry_run, bool):
            errors.append("quorum.dry_run must be a boolean (defaults to true)")
            dry_run = True

        include_screenshots = q_raw.get("include_screenshots", True)
        if not isinstance(include_screenshots, bool):
            errors.append("quorum.include_screenshots must be a boolean")
            include_screenshots = True

        participant_prefix = q_raw.get("participant_prefix", "fri-forecaster")
        if not isinstance(participant_prefix, str) or not participant_prefix.strip():
            errors.append("quorum.participant_prefix must be a non-empty string")
            participant_prefix = "fri-forecaster"
        else:
            participant_prefix = re.sub(r"[^A-Za-z0-9._-]", "-", participant_prefix.strip())[:48]
            if not participant_prefix:
                errors.append("quorum.participant_prefix must contain alphanumeric characters")
                participant_prefix = "fri-forecaster"

        instructions = q_raw.get("instructions", "")
        if not isinstance(instructions, str):
            errors.append("quorum.instructions must be a string")
            instructions = ""
        elif len(instructions) > 20_000:
            errors.append("quorum.instructions exceeds 20,000 characters")

        max_pages = q_raw.get("max_pages", 25)
        if not _is_int(max_pages) or max_pages < 1 or max_pages > 100:
            errors.append("quorum.max_pages must be an integer between 1 and 100")
            max_pages = 25

        normalized["quorum"] = {
            "url": norm_url,
            "dry_run": bool(dry_run),
            "participant_prefix": participant_prefix,
            "instructions": instructions.strip(),
            "include_screenshots": bool(include_screenshots),
            "max_pages": int(max_pages),
        }

    if errors:
        raise SpecValidationError(errors)
    return normalized


def decode_workspace_files(ws_cfg: dict) -> dict[str, bytes]:
    """Decode normalized `workspace.files` entries into raw bytes for `workspace.prepare_workspace`."""
    decoded: dict[str, bytes] = {}
    for rel_path, val in (ws_cfg.get("files") or {}).items():
        if isinstance(val, str):
            decoded[rel_path] = val.encode("utf-8")
        elif isinstance(val, dict) and val.get("encoding") == "base64":
            decoded[rel_path] = base64.b64decode(val["content"].encode("ascii"), validate=True)
        elif isinstance(val, dict):
            decoded[rel_path] = str(val.get("content") or "").encode("utf-8")
    return decoded


def count_job_items(spec: dict) -> tuple[int, int]:
    """Return (calls_per_model, total_cells) for cost estimation."""
    if spec["mode"] in ("workspace", "quorum"):
        return 1, 0
    if spec["mode"] == "raw_prompt":
        return 1, len(spec["allowed_keys"])
    questions = spec["questions"]
    total_cells = sum(len(q["horizons"]) for q in questions)
    if spec["execution"]["batch_mode"] == "per_question":
        return len(questions), total_cells
    return 1, total_cells


def _workspace_seed_total_bytes(spec: dict) -> int:
    ws = spec.get("workspace") or {}
    files = ws.get("files") or {}
    total = 0
    for val in files.values():
        if isinstance(val, str):
            total += len(val.encode("utf-8"))
        elif isinstance(val, dict):
            content = val.get("content") or ""
            if val.get("encoding") == "base64":
                total += (len(content) * 3) // 4
            else:
                total += len(str(content).encode("utf-8"))
    ph = ws.get("prior_history")
    if isinstance(ph, dict) and ph.get("scope") != "none":
        total += len(json.dumps(ph, ensure_ascii=False).encode("utf-8"))
    return total


def estimate_job_cost(
    spec: dict,
    panel_size: int = PANEL_K,
    *,
    historical_cost_per_call_usd: float | None = None,
) -> dict:
    """Free deterministic USD preflight cost estimate.

    When `execution.max_turns` is unset (`None` or `0`, the unlimited default in
    every mode), estimates at `turn_scale = 1.0` using the mode's empirically
    grounded reference turn baseline (100 for questions/raw_prompt, 120 for
    quorum, 150 for workspace — covering 100% of observed forecast-prod runs
    without inflating normal jobs over the $50 approval threshold). Scales upward
    when callers explicitly request `execution.max_turns` above that baseline,
    raise `execution.max_retries` above the default, or pass oversized raw
    prompts / workspace seeds.
    """
    calls_per_model, total_cells = count_job_items(spec)
    n_models = max(1, int(panel_size))
    exec_cfg = spec.get("execution") or {}
    reference_turns = (
        ESTIMATE_WORKSPACE_REFERENCE_TURNS
        if spec["mode"] == "workspace"
        else (ESTIMATE_QUORUM_REFERENCE_TURNS if spec["mode"] == "quorum" else ESTIMATE_REFERENCE_TURNS)
    )
    raw_max_turns = exec_cfg.get("max_turns")
    max_turns: int | None = (
        int(raw_max_turns)
        if (_is_int(raw_max_turns) and raw_max_turns >= 1)
        else None
    )
    max_retries = int(exec_cfg.get("max_retries", DEFAULT_MAX_RETRIES))
    turn_scale = max(1.0, float(max_turns) / float(reference_turns)) if max_turns is not None else 1.0
    retry_scale = max(1.0, float(1 + max_retries) / float(1 + DEFAULT_MAX_RETRIES))
    effort_scale = turn_scale * retry_scale

    if spec["mode"] == "workspace":
        seed_bytes = _workspace_seed_total_bytes(spec)
        seed_extra = max(0.0, (seed_bytes - 100_000) / 100_000.0) * 0.50
        model_cost_each = (DEFAULT_WORKSPACE_COST_PER_MODEL_USD + seed_extra) * effort_scale
        research_per_model = DEFAULT_WORKSPACE_RESEARCH_COST_USD * effort_scale
        calibrated = False
    elif spec["mode"] == "quorum":
        q_cfg = spec.get("quorum") or {}
        vision_mult = 1.0 if q_cfg.get("include_screenshots", True) else 0.6
        model_cost_each = DEFAULT_QUORUM_COST_PER_MODEL_USD * vision_mult * effort_scale
        research_per_model = DEFAULT_QUORUM_RESEARCH_COST_USD * effort_scale
        calibrated = False
    else:
        base_per_call = (
            float(historical_cost_per_call_usd)
            if historical_cost_per_call_usd is not None and historical_cost_per_call_usd > 0
            else DEFAULT_BASE_COST_PER_MODEL_CALL_USD
        )
        if exec_cfg.get("batch_mode") == "per_question" and spec["mode"] == "questions":
            model_cost_each = calls_per_model * base_per_call + max(0, total_cells - calls_per_model) * DEFAULT_COST_PER_ITEM_PER_MODEL_USD
        else:
            model_cost_each = base_per_call + total_cells * DEFAULT_COST_PER_ITEM_PER_MODEL_USD
        if spec["mode"] == "raw_prompt":
            prompt_chars = len(spec.get("prompt") or "")
            if prompt_chars > 20_000:
                model_cost_each += ((prompt_chars - 20_000) / 10_000.0) * 0.15
        model_cost_each *= effort_scale
        research_per_model = calls_per_model * DEFAULT_EXA_COST_PER_MODEL_CALL_USD * effort_scale
        calibrated = historical_cost_per_call_usd is not None and historical_cost_per_call_usd > 0

    per_model_total = round(model_cost_each + research_per_model, 4)
    total_usd = round(per_model_total * n_models, 2)
    return {
        "estimated_cost_usd": total_usd,
        "breakdown": {
            "models": n_models,
            "calls_per_model": calls_per_model,
            "total_cells": total_cells,
            "max_turns": max_turns,
            "reference_turns": reference_turns,
            "max_retries": max_retries,
            "turn_scale": round(turn_scale, 4),
            "retry_scale": round(retry_scale, 4),
            "per_model_llm_usd": round(model_cost_each, 4),
            "per_model_research_usd": round(research_per_model, 4),
            "per_model_total_usd": per_model_total,
            "calibrated_from_history": calibrated,
        },
    }


def compile_job_call(spec: dict, *, question_subset: list[dict] | None = None) -> dict:
    """Compile a validated ForecastJobSpec into arguments for `fri_forecaster.baseline.run()`."""
    if spec["mode"] == "quorum":
        q_cfg = spec["quorum"]
        prompt = quorum_mod.build_quorum_prompt(
            title=spec["title"],
            study_url=q_cfg["url"],
            dry_run=bool(q_cfg.get("dry_run", True)),
            instructions=q_cfg.get("instructions") or "",
        )
        return {
            "prompt": prompt,
            "cell_schema": {"type": "object"},
            "key_fields": ["question_id"],
            "allowed_keys": [],
            "submit_forecast": quorum_mod.QUORUM_SUBMIT_FORECAST_SPEC,
            "submit_cells": None,
            "flat_context": {"keep_last": 1},
            "quorum": q_cfg,
        }

    if spec["mode"] == "workspace":
        submit_forecast = spec.get("submit_forecast") or {
            "description": (
                "Call ONCE when all workspace output files are written and pass validation. "
                "Provide a concise overall rationale and the key sources you consulted."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "rationale": {"type": "string", "description": "Summary of modeling approach and key drivers"},
                    "key_sources": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Key sources or URLs consulted",
                    },
                },
                "required": ["rationale"],
            },
        }
        return {
            "prompt": spec["prompt"],
            "cell_schema": {"type": "object"},
            "key_fields": ["id"],
            "allowed_keys": [],
            "submit_forecast": submit_forecast,
            "submit_cells": None,
            "flat_context": None,
            "workspace": spec["workspace"],
        }

    if spec["mode"] == "raw_prompt":
        submit_forecast = spec.get("submit_forecast") or {
            "description": "Submit the final forecast cells and overall rationale.",
        }
        return {
            "prompt": spec["prompt"],
            "cell_schema": spec["cell_schema"],
            "key_fields": list(spec["key_fields"]),
            "allowed_keys": list(spec["allowed_keys"]),
            "submit_forecast": submit_forecast,
            "submit_cells": spec.get("submit_cells"),
            "flat_context": spec.get("flat_context"),
        }

    questions = question_subset if question_subset is not None else spec["questions"]
    allowed_keys: list[str] = []
    lines = [
        f"# Forecasting Task: {spec['title']}",
        "",
        "Forecast each question and horizon listed below. Use web_search and read_page when helpful.",
        "Deliver every required cell via submit_forecast (and submit_cells for intermediate progress when there are many items).",
        "",
    ]
    for q in questions:
        lines.append(f"## Question `{q['id']}` ({q['answer_type']})")
        lines.append(q["question"])
        if q.get("background"):
            lines.append(f"Background: {q['background']}")
        if q.get("resolution_criteria"):
            lines.append(f"Resolution criteria: {q['resolution_criteria']}")
        if q["answer_type"] == "binary":
            lines.append("Answer format: set `probability` to a float in [0.0, 1.0].")
        elif q["answer_type"] == "numeric":
            unit = f" (unit: {q['unit']})" if q.get("unit") else ""
            lines.append(f"Answer format: set `value` to a numeric point estimate{unit}.")
        elif q["answer_type"] == "percentile":
            unit = f" (unit: {q['unit']})" if q.get("unit") else ""
            qs = ", ".join(str(x) for x in q["quantiles"])
            lines.append(f"Answer format: set `percentiles` to an object mapping quantile string ({qs}) to numeric values{unit}.")
        elif q["answer_type"] == "categorical":
            opts = ", ".join(q["options"])
            lines.append(f"Answer format: set `probabilities` to an object mapping each option ({opts}) to a probability summing to 1.0.")
        lines.append(f"Required horizons: {', '.join(q['horizons'])}")
        lines.append("")
        for h in q["horizons"]:
            allowed_keys.append(f"{q['id']}|{h}")

    cell_schema = {
        "type": "object",
        "properties": {
            "question_id": {"type": "string"},
            "horizon": {"type": "string"},
            "probability": {"type": "number", "minimum": 0.0, "maximum": 1.0},
            "value": {"type": "number"},
            "percentiles": {"type": "object", "additionalProperties": {"type": "number"}},
            "probabilities": {"type": "object", "additionalProperties": {"type": "number", "minimum": 0.0, "maximum": 1.0}},
            "rationale": {"type": "string"},
        },
        "required": ["question_id", "horizon"],
    }
    submit_forecast = {
        "description": "Submit the final forecasts for all required question_id|horizon cells along with a concise summary rationale.",
    }
    submit_cells = (
        {"description": "Submit a batch of completed forecast cells before finishing."}
        if len(allowed_keys) > 4
        else None
    )
    return {
        "prompt": "\n".join(lines),
        "cell_schema": cell_schema,
        "key_fields": ["question_id", "horizon"],
        "allowed_keys": allowed_keys,
        "submit_forecast": submit_forecast,
        "submit_cells": submit_cells,
        "flat_context": None,
    }


def aggregate_job_results(spec: dict, panel_info: dict, model_receipts: list[dict]) -> dict:
    """Aggregate per-model receipts into canonical result.json using Rule B H=5 ECI-gap weights."""
    succeeded = [r for r in model_receipts if r.get("status") == "succeeded"]
    by_key = {r["model_key"]: r for r in model_receipts}
    members = panel_info.get("members") or []
    ordered_members = [m for m in members if m["key"] in by_key]
    if not ordered_members:
        ordered_members = [
            {"key": r["model_key"], "label": r.get("label", r["model_key"]), "lab": r.get("lab"),
             "eci": r.get("eci"), "weight": r.get("weight")}
            for r in model_receipts
        ]

    # Compute normalized weights from ECI scores (exact H=5 formula)
    ecis = [m.get("eci") for m in ordered_members]
    if ordered_members and all(e is not None for e in ecis):
        norm_weights = eci_weights(ecis, half_life=panel_info.get("half_life", ECI_WEIGHT_HALF_LIFE))
    else:
        raw_ws = [m.get("weight") for m in ordered_members]
        if ordered_members and all(w is not None for w in raw_ws) and sum(raw_ws) > 0:
            total_w = sum(raw_ws)
            norm_weights = [float(w) / total_w for w in raw_ws]
        else:
            norm_weights = [1.0 / len(ordered_members)] * len(ordered_members) if ordered_members else []

    weight_by_key = {m["key"]: round(w, 6) for m, w in zip(ordered_members, norm_weights)}

    aggregated_items: list[dict] = []
    if spec["mode"] == "questions":
        for q in spec["questions"]:
            qid = q["id"]
            atype = q["answer_type"]
            for horizon in q["horizons"]:
                cell_key = f"{qid}|{horizon}"
                per_model_cells: dict[str, dict] = {}
                for r in succeeded:
                    cell = (r.get("cells") or {}).get(cell_key)
                    if isinstance(cell, dict):
                        per_model_cells[r["model_key"]] = cell

                entry: dict[str, Any] = {
                    "question_id": qid,
                    "horizon": horizon,
                    "answer_type": atype,
                    "models_reporting": sorted(per_model_cells),
                    "per_model": per_model_cells,
                }
                if atype == "binary":
                    vals = [
                        float(per_model_cells[m["key"]]["probability"])
                        if m["key"] in per_model_cells and _is_num(per_model_cells[m["key"]].get("probability"))
                        else None
                        for m in ordered_members
                    ]
                    agg = weighted_mean(vals, weights=norm_weights)
                    entry["aggregate"] = {"probability": round(agg, 6) if agg is not None else None}

                elif atype == "numeric":
                    vals = [
                        float(per_model_cells[m["key"]]["value"])
                        if m["key"] in per_model_cells and _is_num(per_model_cells[m["key"]].get("value"))
                        else None
                        for m in ordered_members
                    ]
                    agg = weighted_mean(vals, weights=norm_weights)
                    entry["aggregate"] = {"value": round(agg, 6) if agg is not None else None}

                elif atype == "percentile":
                    norm_pcts_by_model: dict[str, dict[str, Any]] = {}
                    for mk, cell in list(per_model_cells.items()):
                        raw_pcts = cell.get("percentiles")
                        if isinstance(raw_pcts, dict):
                            norm_pcts = normalize_percentile_map(raw_pcts, keep_invalid=True)
                            if norm_pcts != raw_pcts:
                                per_model_cells[mk] = {**cell, "percentiles": norm_pcts}
                            norm_pcts_by_model[mk] = normalize_percentile_map(raw_pcts, keep_invalid=False)
                        else:
                            norm_pcts_by_model[mk] = {}
                    agg_pcts: dict[str, float | None] = {}
                    for qv in q["quantiles"]:
                        qstr = str(qv)
                        qkey = normalize_quantile_key(qv) or qstr
                        vals = []
                        for m in ordered_members:
                            pcts = norm_pcts_by_model.get(m["key"]) or {}
                            raw_v = pcts.get(qkey)
                            vals.append(float(raw_v) if _is_finite_num(raw_v) else None)
                        agg = weighted_mean(vals, weights=norm_weights)
                        agg_pcts[qstr] = round(agg, 6) if agg is not None else None
                    entry["aggregate"] = {"percentiles": agg_pcts}

                elif atype == "categorical":
                    agg_probs: dict[str, float | None] = {}
                    for opt in q["options"]:
                        vals = []
                        for m in ordered_members:
                            probs = (per_model_cells.get(m["key"]) or {}).get("probabilities") or {}
                            raw_v = probs.get(opt)
                            vals.append(float(raw_v) if _is_num(raw_v) else None)
                        agg = weighted_mean(vals, weights=norm_weights)
                        agg_probs[opt] = agg
                    present_sum = sum(v for v in agg_probs.values() if v is not None)
                    if present_sum > 0:
                        agg_probs = {k: (round(v / present_sum, 6) if v is not None else None) for k, v in agg_probs.items()}
                    else:
                        agg_probs = {k: None for k in agg_probs}
                    entry["aggregate"] = {"probabilities": agg_probs}

                aggregated_items.append(entry)
    elif spec["mode"] == "quorum":
        # Collect structured answers across models by question_id and compute ECI-weighted
        # ensemble aggregates for numeric/binary/percentile items.
        ordered_qids: list[str] = []
        q_meta: dict[str, dict[str, Any]] = {}
        by_qid_model: dict[str, dict[str, dict[str, Any]]] = {}
        for r in succeeded:
            ans_obj = r.get("answer") or {}
            answers_list = ans_obj.get("answers") if isinstance(ans_obj, dict) else None
            if not isinstance(answers_list, list):
                continue
            for a in answers_list:
                if not isinstance(a, dict):
                    continue
                qid = str(a.get("question_id") or "").strip()
                if not qid:
                    continue
                if qid not in by_qid_model:
                    ordered_qids.append(qid)
                    by_qid_model[qid] = {}
                    q_meta[qid] = {
                        "page": a.get("page") or "",
                        "question": a.get("question") or "",
                        "answer_type": a.get("answer_type") or "open_response",
                        "optional": bool(a.get("optional", False)),
                    }
                by_qid_model[qid][r["model_key"]] = a

        for qid in ordered_qids:
            pm = by_qid_model[qid]
            meta = q_meta[qid]
            atype = meta["answer_type"]
            entry: dict[str, Any] = {
                "question_id": qid,
                "page": meta["page"],
                "question": meta["question"],
                "answer_type": atype,
                "optional": meta["optional"],
                "models_reporting": sorted(pm),
                "per_model": pm,
            }
            if atype == "binary":
                vals = [
                    float(pm[m["key"]]["probability"])
                    if m["key"] in pm and _is_num(pm[m["key"]].get("probability"))
                    else None
                    for m in ordered_members
                ]
                agg = weighted_mean(vals, weights=norm_weights)
                entry["aggregate"] = {"probability": round(agg, 6) if agg is not None else None}
            elif atype == "numeric":
                vals = [
                    float(pm[m["key"]]["value"])
                    if m["key"] in pm and _is_num(pm[m["key"]].get("value"))
                    else None
                    for m in ordered_members
                ]
                agg = weighted_mean(vals, weights=norm_weights)
                entry["aggregate"] = {"value": round(agg, 6) if agg is not None else None}
            elif atype == "percentile":
                norm_pcts_by_model: dict[str, dict[str, Any]] = {}
                all_qs: list[str] = []
                for mk, a in list(pm.items()):
                    raw_pcts = a.get("percentiles")
                    if isinstance(raw_pcts, dict):
                        norm_pcts = normalize_percentile_map(raw_pcts, keep_invalid=True)
                        if norm_pcts != raw_pcts:
                            pm[mk] = {**a, "percentiles": norm_pcts}
                        norm_pcts_by_model[mk] = norm_pcts
                        for qk in norm_pcts:
                            if qk not in all_qs:
                                all_qs.append(qk)
                    else:
                        norm_pcts_by_model[mk] = {}
                agg_pcts: dict[str, float | None] = {}
                for qstr in sorted(
                    all_qs,
                    key=lambda x: (0, parsed) if (parsed := parse_quantile_key(x)) is not None else (1, x),
                ):
                    vals = [
                        float(norm_pcts_by_model[m["key"]][qstr])
                        if m["key"] in norm_pcts_by_model
                        and _is_finite_num(norm_pcts_by_model[m["key"]].get(qstr))
                        else None
                        for m in ordered_members
                    ]
                    agg = weighted_mean(vals, weights=norm_weights)
                    agg_pcts[qstr] = round(agg, 6) if agg is not None else None
                entry["aggregate"] = {"percentiles": agg_pcts}
            else:
                entry["aggregate"] = None
            aggregated_items.append(entry)
    elif spec["mode"] == "workspace":
        for r in model_receipts:
            u = r.get("usage") or {}
            aggregated_items.append({
                "model_key": r["model_key"],
                "status": r.get("status"),
                "validation_ok": r.get("validation_ok"),
                "workspace_artifacts": r.get("workspace_artifacts") or [],
                "turns": int(u.get("turns") or 0),
                "compactions": int(u.get("compactions") or 0),
                "refusals": int(u.get("refusals") or 0),
                "answer": r.get("answer") or {},
            })
    else:
        for cell_key in spec["allowed_keys"]:
            per_model_cells = {
                r["model_key"]: (r.get("cells") or {})[cell_key]
                for r in succeeded
                if cell_key in (r.get("cells") or {})
            }
            aggregated_items.append({
                "cell_key": cell_key,
                "models_reporting": sorted(per_model_cells),
                "per_model": per_model_cells,
            })

    total_llm_cost = round(sum(float(r.get("cost_usd") or 0.0) for r in model_receipts), 6)
    total_research_cost = round(sum(float(r.get("research_cost_usd") or 0.0) for r in model_receipts), 6)
    total_cost = round(total_llm_cost + total_research_cost, 6)

    return {
        "schema_version": SCHEMA_VERSION,
        "project": spec["project"],
        "title": spec["title"],
        "mode": spec["mode"],
        "aggregation": {
            "method": "eci_weighted_mean",
            "rule": panel_info.get("rule", "one_per_lab"),
            "set": panel_info.get("set", "eci_top4_1perlab"),
            "half_life": panel_info.get("half_life", ECI_WEIGHT_HALF_LIFE),
            "weights": weight_by_key,
        },
        "provenance": {
            "snapshot": panel_info.get("snapshot"),
            "snapshot_date": panel_info.get("snapshot_date"),
            "members": [
                {
                    "key": m["key"],
                    "label": m.get("label"),
                    "epoch_name": m.get("epoch_name"),
                    "lab": m.get("lab"),
                    "pi_model": m.get("pi_model"),
                    "eci": m.get("eci"),
                    "weight": weight_by_key.get(m["key"]),
                }
                for m in ordered_members
            ],
        },
        "items": aggregated_items,
        "models": [
            {
                "model_key": r["model_key"],
                "epoch_name": r.get("epoch_name"),
                "lab": r.get("lab"),
                "pi_model": r.get("pi_model"),
                "status": r.get("status"),
                "elapsed_sec": r.get("elapsed_sec", 0.0),
                "cost_usd": r.get("cost_usd", 0.0),
                "research_cost_usd": r.get("research_cost_usd", 0.0),
                "usage": r.get("usage") or {},
                "answer": (
                    normalize_quorum_answer(r.get("answer") or {})
                    if spec["mode"] == "quorum"
                    else (r.get("answer") or {})
                ),
                "cells": (
                    normalize_question_cells(spec, r.get("cells") or {})
                    if spec["mode"] == "questions"
                    else (r.get("cells") or {})
                ),
                **(
                    {
                        "workspace_artifacts": r.get("workspace_artifacts") or [],
                        "validation_ok": r.get("validation_ok"),
                        "validation_problems": r.get("validation_problems") or [],
                        **({"prior_history": r["prior_history"]} if r.get("prior_history") is not None else {}),
                    }
                    if spec["mode"] == "workspace"
                    else (
                        {
                            "quorum_dry_run": r.get("quorum_dry_run"),
                            "quorum_dry_run_blocked_requests": r.get("quorum_dry_run_blocked_requests", 0),
                            "quorum_screenshots_count": r.get("quorum_screenshots_count", 0),
                            "quorum_recorded_answers_count": r.get("quorum_recorded_answers_count", 0),
                        }
                        if spec["mode"] == "quorum"
                        else {}
                    )
                ),
                "error": r.get("error"),
            }
            for r in model_receipts
        ],
        "usage": {
            "llm_cost_usd": total_llm_cost,
            "research_cost_usd": total_research_cost,
            "total_cost_usd": total_cost,
            "input_tokens": sum(int((r.get("usage") or {}).get("input_tokens") or 0) for r in model_receipts),
            "cached_tokens": sum(int((r.get("usage") or {}).get("cached_tokens") or 0) for r in model_receipts),
            "output_tokens": sum(int((r.get("usage") or {}).get("output_tokens") or 0) for r in model_receipts),
            "compactions": sum(int((r.get("usage") or {}).get("compactions") or 0) for r in model_receipts),
            "refusals": sum(int((r.get("usage") or {}).get("refusals") or 0) for r in model_receipts),
        },
    }


def render_result_csv(result: dict) -> str:
    """Render canonical result.json items into a flat CSV artifact."""
    buf = io.StringIO()
    if result.get("mode") == "questions":
        writer = csv.writer(buf)
        writer.writerow(["question_id", "horizon", "answer_type", "aggregate_json", "models_reporting"])
        for item in result.get("items") or []:
            writer.writerow([
                item.get("question_id", ""),
                item.get("horizon", ""),
                item.get("answer_type", ""),
                json.dumps(item.get("aggregate"), sort_keys=True),
                ",".join(item.get("models_reporting") or []),
            ])
    elif result.get("mode") == "quorum":
        writer = csv.writer(buf)
        writer.writerow(["question_id", "page", "answer_type", "optional", "aggregate_json", "models_reporting"])
        for item in result.get("items") or []:
            writer.writerow([
                item.get("question_id", ""),
                item.get("page", ""),
                item.get("answer_type", ""),
                bool(item.get("optional", False)),
                json.dumps(item.get("aggregate"), sort_keys=True),
                ",".join(item.get("models_reporting") or []),
            ])
    elif result.get("mode") == "workspace":
        writer = csv.writer(buf)
        writer.writerow([
            "model_key", "status", "cost_usd", "turns", "compactions", "refusals",
            "validation_ok", "workspace_artifacts_count",
        ])
        for m in result.get("models") or []:
            u = m.get("usage") or {}
            writer.writerow([
                m.get("model_key", ""),
                m.get("status", ""),
                m.get("cost_usd", 0.0),
                int(u.get("turns") or 0),
                int(u.get("compactions") or 0),
                int(u.get("refusals") or 0),
                m.get("validation_ok"),
                len(m.get("workspace_artifacts") or []),
            ])
    else:
        writer = csv.writer(buf)
        writer.writerow(["cell_key", "models_reporting", "per_model_json"])
        for item in result.get("items") or []:
            writer.writerow([
                item.get("cell_key", ""),
                ",".join(item.get("models_reporting") or []),
                json.dumps(item.get("per_model"), sort_keys=True),
            ])
    return buf.getvalue()


def write_json_atomic(path: Path, data: dict) -> None:
    """Atomically write a JSON object to disk with fsync."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def write_job_artifacts(job_dir: Path, result: dict, all_evidence: list[dict], trace_files: list[Path]) -> None:
    """Write canonical result.json, usage.json, result.csv, evidence.json, events.jsonl, and bundle.zip."""
    job_dir.mkdir(parents=True, exist_ok=True)
    suffix = f"{os.getpid()}.{threading.get_ident()}.tmp"
    write_json_atomic(job_dir / "result.json", result)
    write_json_atomic(job_dir / "usage.json", result.get("usage") or {})

    csv_text = render_result_csv(result)
    tmp_csv = job_dir / f".result.csv.{suffix}"
    tmp_csv.write_text(csv_text, encoding="utf-8")
    tmp_csv.replace(job_dir / "result.csv")

    write_json_atomic(job_dir / "evidence.json", {"evidence": all_evidence})

    # Combine per-model event streams into a single events.jsonl artifact.
    tmp_ev = job_dir / f".events.jsonl.{suffix}"
    with tmp_ev.open("w", encoding="utf-8") as out:
        for tf in trace_files:
            if tf.is_file():
                with tf.open("r", encoding="utf-8", errors="replace") as src:
                    for line in src:
                        if line.strip():
                            out.write(line if line.endswith("\n") else line + "\n")
    tmp_ev.replace(job_dir / "events.jsonl")

    # Bundle all standard job outputs into bundle.zip.
    tmp_zip = job_dir / f".bundle.zip.{suffix}"
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fname in ("spec.json", "plan.json", "result.json", "result.csv", "evidence.json", "events.jsonl", "usage.json"):
            p = job_dir / fname
            if p.is_file():
                zf.write(p, arcname=fname)
        models_dir = job_dir / "models"
        if models_dir.is_dir():
            for mp in sorted(models_dir.glob("*.json")):
                zf.write(mp, arcname=f"models/{mp.name}")
        if result.get("mode") == "quorum":
            attempts_dir = job_dir / "attempts"
            if attempts_dir.is_dir():
                for qp in sorted(attempts_dir.rglob("*")):
                    if qp.is_symlink() or not qp.is_file():
                        continue
                    if qp.name in ("quorum_answers.json", "quorum_dry_run_blocked.jsonl"):
                        rel = qp.relative_to(job_dir).as_posix()
                        zf.write(qp, arcname=rel)
    tmp_zip.replace(job_dir / "bundle.zip")

    # For workspace jobs (or whenever per-model workspaces exist), package a complete
    # workspace.tar.gz containing generated files, scripts, traces, and metadata.
    workspaces_dir = job_dir / "workspaces"
    if result.get("mode") == "workspace" or workspaces_dir.is_dir():
        tmp_tar = job_dir / f".workspace.tar.gz.{suffix}"
        with tarfile.open(tmp_tar, "w:gz") as tf:
            for fname in ("spec.json", "plan.json", "result.json", "result.csv", "evidence.json", "events.jsonl", "usage.json"):
                p = job_dir / fname
                if p.is_file() and not p.is_symlink():
                    tf.add(p, arcname=fname)
            if models_dir.is_dir():
                for mp in sorted(models_dir.glob("*.json")):
                    if mp.is_file() and not mp.is_symlink():
                        tf.add(mp, arcname=f"models/{mp.name}")
            if workspaces_dir.is_dir():
                for wp in sorted(workspaces_dir.rglob("*")):
                    if wp.is_symlink() or not wp.is_file():
                        continue
                    if wp.name.startswith(".tmp-ws-"):
                        continue
                    rel = wp.relative_to(job_dir).as_posix()
                    tf.add(wp, arcname=rel)
            attempts_dir = job_dir / "attempts"
            if attempts_dir.is_dir():
                for ap in sorted(attempts_dir.rglob("*")):
                    if ap.is_symlink() or not ap.is_file():
                        continue
                    if ap.name not in _ATTEMPT_ARCHIVE_ALLOWLIST:
                        continue
                    rel = ap.relative_to(job_dir).as_posix()
                    tf.add(ap, arcname=rel)
        tmp_tar.replace(job_dir / "workspace.tar.gz")
