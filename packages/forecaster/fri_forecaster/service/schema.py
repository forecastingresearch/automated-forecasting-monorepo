"""Canonical ForecastJobSpec v1 validation, cost estimation, prompt compilation, and aggregation."""
from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path
import re
import threading
from typing import Any
import zipfile

from .panel_resolver import (
    ECI_WEIGHT_HALF_LIFE,
    PANEL_K,
    eci_weights,
    validate_explicit_model_spec,
    weighted_mean,
)

SCHEMA_VERSION = "1"
ALLOWED_MODES = frozenset({"questions", "raw_prompt"})
ALLOWED_ANSWER_TYPES = frozenset({"binary", "percentile", "numeric", "categorical"})
ALLOWED_RESEARCH_BACKENDS = frozenset({"exa", "tavily", "keenable"})
ALLOWED_BATCH_MODES = frozenset({"batched", "per_question"})
ALLOWED_ENSEMBLE_RULES = frozenset({"rule_b", "explicit"})

DEFAULT_QUANTILES = (0.1, 0.25, 0.5, 0.75, 0.9)
DEFAULT_MAX_TURNS = 100
DEFAULT_PER_CALL_TIMEOUT_SEC = 10800  # 3 hours (never impose short arbitrary timeouts)
DEFAULT_MAX_RETRIES = 2

_PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_QID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")

# Conservative preflight cost heuristic (USD) when no calibrated history is supplied.
DEFAULT_BASE_COST_PER_MODEL_CALL_USD = 0.85
DEFAULT_COST_PER_ITEM_PER_MODEL_USD = 0.20
DEFAULT_EXA_COST_PER_MODEL_CALL_USD = 0.15


class SpecValidationError(ValueError):
    """Raised when a ForecastJobSpec v1 payload fails schema validation."""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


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
    max_turns = exec_raw.get("max_turns", DEFAULT_MAX_TURNS)
    if not _is_int(max_turns) or max_turns < 1 or max_turns > 500:
        errors.append("execution.max_turns must be an integer between 1 and 500")
    per_call_timeout_sec = exec_raw.get("per_call_timeout_sec", DEFAULT_PER_CALL_TIMEOUT_SEC)
    if not _is_int(per_call_timeout_sec) or per_call_timeout_sec < 60:
        errors.append("execution.per_call_timeout_sec must be an integer >= 60")
    max_retries = exec_raw.get("max_retries", DEFAULT_MAX_RETRIES)
    if not _is_int(max_retries) or max_retries < 0 or max_retries > 5:
        errors.append("execution.max_retries must be an integer between 0 and 5")
    confirm_over_budget = exec_raw.get("confirm_over_budget", False)
    if not isinstance(confirm_over_budget, bool):
        errors.append("execution.confirm_over_budget must be a boolean")
    execution = {
        "batch_mode": batch_mode,
        "max_turns": int(max_turns) if _is_int(max_turns) else DEFAULT_MAX_TURNS,
        "per_call_timeout_sec": int(per_call_timeout_sec) if _is_int(per_call_timeout_sec) else DEFAULT_PER_CALL_TIMEOUT_SEC,
        "max_retries": int(max_retries) if _is_int(max_retries) else DEFAULT_MAX_RETRIES,
        "confirm_over_budget": bool(confirm_over_budget),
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

    if errors:
        raise SpecValidationError(errors)
    return normalized


def count_job_items(spec: dict) -> tuple[int, int]:
    """Return (calls_per_model, total_cells) for cost estimation."""
    if spec["mode"] == "raw_prompt":
        return 1, len(spec["allowed_keys"])
    questions = spec["questions"]
    total_cells = sum(len(q["horizons"]) for q in questions)
    if spec["execution"]["batch_mode"] == "per_question":
        return len(questions), total_cells
    return 1, total_cells


def estimate_job_cost(
    spec: dict,
    panel_size: int = PANEL_K,
    *,
    historical_cost_per_call_usd: float | None = None,
) -> dict:
    """Free deterministic USD preflight cost estimate."""
    calls_per_model, total_cells = count_job_items(spec)
    n_models = max(1, int(panel_size))
    base_per_call = (
        float(historical_cost_per_call_usd)
        if historical_cost_per_call_usd is not None and historical_cost_per_call_usd > 0
        else DEFAULT_BASE_COST_PER_MODEL_CALL_USD
    )
    if spec["execution"]["batch_mode"] == "per_question" and spec["mode"] == "questions":
        model_cost_each = calls_per_model * base_per_call + max(0, total_cells - calls_per_model) * DEFAULT_COST_PER_ITEM_PER_MODEL_USD
    else:
        model_cost_each = base_per_call + total_cells * DEFAULT_COST_PER_ITEM_PER_MODEL_USD

    research_per_model = calls_per_model * DEFAULT_EXA_COST_PER_MODEL_CALL_USD

    per_model_total = round(model_cost_each + research_per_model, 4)
    total_usd = round(per_model_total * n_models, 2)
    return {
        "estimated_cost_usd": total_usd,
        "breakdown": {
            "models": n_models,
            "calls_per_model": calls_per_model,
            "total_cells": total_cells,
            "per_model_llm_usd": round(model_cost_each, 4),
            "per_model_research_usd": round(research_per_model, 4),
            "per_model_total_usd": per_model_total,
            "calibrated_from_history": historical_cost_per_call_usd is not None and historical_cost_per_call_usd > 0,
        },
    }


def compile_job_call(spec: dict, *, question_subset: list[dict] | None = None) -> dict:
    """Compile a validated ForecastJobSpec into arguments for `fri_forecaster.baseline.run()`."""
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
                    agg_pcts: dict[str, float | None] = {}
                    for qv in q["quantiles"]:
                        qstr = str(qv)
                        vals = []
                        for m in ordered_members:
                            pcts = (per_model_cells.get(m["key"]) or {}).get("percentiles") or {}
                            raw_v = pcts.get(qstr) if qstr in pcts else pcts.get(f"{qv:g}")
                            vals.append(float(raw_v) if _is_num(raw_v) else None)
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
                "answer": r.get("answer") or {},
                "cells": r.get("cells") or {},
                "error": r.get("error"),
            }
            for r in model_receipts
        ],
        "usage": {
            "llm_cost_usd": total_llm_cost,
            "research_cost_usd": total_research_cost,
            "total_cost_usd": total_cost,
            "input_tokens": sum(int((r.get("usage") or {}).get("input_tokens") or 0) for r in model_receipts),
            "output_tokens": sum(int((r.get("usage") or {}).get("output_tokens") or 0) for r in model_receipts),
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
    tmp_zip.replace(job_dir / "bundle.zip")
