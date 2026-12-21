"""Read-only workspace prior-history layer for `fri_forecaster`.

Materializes historical forecast rounds (probabilities/percentiles + full
rationales + metadata) as read-only files inside a model's workspace directory,
with strict configurable scoping:

- ``"none"`` (Strategy A / blind): no prior-history files are mounted and no
  prior-history prompt pointer is added.
- ``"ensemble"``: exposes prior ensemble aggregates alongside every panel
  member's prior forecasts and full rationales.
- ``"self"``: strict per-model isolation — exposes ONLY the target model's own
  prior forecasts and full rationales (never ensemble aggregates and never any
  other model's forecasts, rationales, weights, or identities).

Core functions are completely dashboard-agnostic and stdlib-only. Dashboards
(RSI, AIRO, EEAI, ForecastBench, or custom callers) convert their native run
storage into canonical round dicts via `make_round` / `make_model_record` (or
`from_service_result` for `fri-forecastd` jobs) and hand the resulting config
to `workspace.run(...)` or `ForecastJobSpec["workspace"]["prior_history"]`.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import re
from typing import Any, Mapping, Sequence

from . import panel as panel_mod, workspace as ws_mod

SCHEMA = "fri-prior-history-v1"
SCOPES = frozenset({"none", "ensemble", "self"})
DEFAULT_HISTORY_DIR = "prior_history"
MAX_ROUNDS = 100

_CONFIG_ALLOWED_KEYS = frozenset({"scope", "dir", "max_rounds", "rounds", "append_prompt"})
_SLUG_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class WorkspaceHistory:
    """Materialized read-only prior-history payload ready for a model workspace."""

    scope: str
    history_dir: str | None
    files: dict[str, str]
    readonly: tuple[str, ...]
    prompt_note: str
    metadata: dict[str, Any]


# ── Small helpers ────────────────────────────────────────────────────────────

def _clean_str(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip()
    return s if s else None


def _is_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _canonical_json(data: Any) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe_slug(raw: str, *, fallback: str = "item", max_len: int = 56) -> str:
    cleaned = _SLUG_SAFE_RE.sub("_", raw.strip()).strip("._-")
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > max_len:
        suffix = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        cleaned = f"{cleaned[: max_len - 9].rstrip('._-')}_{suffix}"
    return cleaned


def _unique_slug(raw: str, used: set[str], *, fallback: str = "item") -> str:
    base = _safe_slug(raw, fallback=fallback)
    if base not in used:
        used.add(base)
        return base
    suffix = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    candidate = f"{base[:47].rstrip('._-')}_{suffix}"
    counter = 2
    while candidate in used:
        candidate = f"{base[:43].rstrip('._-')}_{suffix}_{counter}"
        counter += 1
    used.add(candidate)
    return candidate


def _assert_json_safe(obj: Any, path: str) -> None:
    """Ensure `obj` is strict JSON-serializable (no NaN/Infinity or non-JSON types)."""
    try:
        json.dumps(obj, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{path} must be strict JSON-serializable (no NaN/Infinity): {exc}") from exc


def _normalize_history_dir(raw: Any) -> str:
    if raw is None:
        return DEFAULT_HISTORY_DIR
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("prior_history.dir must be a non-empty workspace-relative path")
    norm = ws_mod._normalize_rel_posix(raw)
    if norm == ".":
        raise ValueError("prior_history.dir cannot be '.' (must be a dedicated read-only subdirectory)")
    return norm


def check_no_path_collisions(existing_files: Mapping[str, Any] | None, history_dir: str | None) -> None:
    """Fail closed if caller-provided workspace files overlap with `history_dir`."""
    if not history_dir or not existing_files:
        return
    hdir = _normalize_history_dir(history_dir)
    prefix = hdir + "/"
    for raw_path in existing_files:
        norm = ws_mod._normalize_rel_posix(str(raw_path))
        if norm == hdir or norm.startswith(prefix) or hdir.startswith(norm + "/"):
            raise ValueError(
                f"workspace file {raw_path!r} collides with read-only prior_history directory {hdir!r}"
            )


# ── Canonical record builders & validation ───────────────────────────────────

def make_model_record(
    model: str,
    answers: Mapping[str, Any],
    *,
    model_key: str | None = None,
    label: str | None = None,
    timestamp: str | None = None,
    rationale: str | None = None,
    rationales: Mapping[str, Any] | None = None,
    key_sources: Sequence[str] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct a canonical per-model prior forecast + rationale record."""
    rec: dict[str, Any] = {
        "model": str(model).strip(),
        "answers": dict(answers),
    }
    if model_key is not None and str(model_key).strip():
        rec["model_key"] = str(model_key).strip()
    if label is not None and str(label).strip():
        rec["label"] = str(label).strip()
    if timestamp is not None and str(timestamp).strip():
        rec["timestamp"] = str(timestamp).strip()
    if rationale is not None and str(rationale).strip():
        rec["rationale"] = str(rationale)
    if rationales:
        rec["rationales"] = {str(k): v for k, v in rationales.items()}
    if key_sources:
        rec["key_sources"] = [str(s) for s in key_sources if str(s).strip()]
    if extra:
        rec["extra"] = dict(extra)
    return validate_model_record(rec)


def make_round(
    run_id: str,
    date: str,
    *,
    models: Sequence[Mapping[str, Any]] = (),
    ensemble: Mapping[str, Any] | None = None,
    questions: Sequence[Mapping[str, Any]] | None = None,
    timestamp: str | None = None,
    instrument: str | None = None,
    aggregation: str | None = None,
    conditions: Sequence[str] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct a canonical prior forecast round record."""
    rec: dict[str, Any] = {
        "run_id": str(run_id).strip(),
        "date": str(date).strip(),
        "models": [dict(m) for m in models],
    }
    if ensemble is not None:
        rec["ensemble"] = dict(ensemble)
    if questions is not None:
        rec["questions"] = [dict(q) for q in questions]
    if timestamp is not None and str(timestamp).strip():
        rec["timestamp"] = str(timestamp).strip()
    if instrument is not None and str(instrument).strip():
        rec["instrument"] = str(instrument).strip()
    if aggregation is not None and str(aggregation).strip():
        rec["aggregation"] = str(aggregation).strip()
    if conditions is not None:
        rec["conditions"] = [str(c).strip() for c in conditions if str(c).strip()]
    if extra:
        rec["extra"] = dict(extra)
    return validate_round(rec)


def make_config(
    rounds: Sequence[Mapping[str, Any]] = (),
    *,
    scope: str = "ensemble",
    history_dir: str = DEFAULT_HISTORY_DIR,
    max_rounds: int | None = None,
    append_prompt: bool = True,
) -> dict[str, Any]:
    """Construct and validate a `prior_history` config dict for `workspace.run` or `fri-forecastd`."""
    raw: dict[str, Any] = {
        "scope": scope,
        "dir": history_dir,
        "rounds": [dict(r) for r in rounds],
        "append_prompt": bool(append_prompt),
    }
    if max_rounds is not None:
        raw["max_rounds"] = max_rounds
    return validate_config(raw)


def validate_model_record(raw: Any, *, path: str = "model") -> dict[str, Any]:
    """Validate and normalize one per-model historical forecast record."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"{path} must be an object")
    model = _clean_str(raw.get("model"))
    model_key = _clean_str(raw.get("model_key"))
    label = _clean_str(raw.get("label"))
    if not (model or model_key or label):
        raise ValueError(f"{path} must specify at least one of 'model', 'model_key', or 'label'")

    answers = raw.get("answers")
    if answers is None:
        answers = {}
    if not isinstance(answers, Mapping):
        raise ValueError(f"{path}.answers must be an object")
    _assert_json_safe(answers, f"{path}.answers")

    out: dict[str, Any] = {}
    if model:
        out["model"] = model
    if model_key:
        out["model_key"] = model_key
    if label:
        out["label"] = label
    ts = _clean_str(raw.get("timestamp"))
    if ts:
        out["timestamp"] = ts
    out["answers"] = json.loads(json.dumps(answers, allow_nan=False))

    rationale = raw.get("rationale")
    if rationale is not None:
        if not isinstance(rationale, str):
            raise ValueError(f"{path}.rationale must be a string")
        if rationale.strip():
            out["rationale"] = rationale

    rationales = raw.get("rationales")
    if rationales is not None:
        if not isinstance(rationales, Mapping):
            raise ValueError(f"{path}.rationales must be an object mapping section/question id -> text")
        norm_rats: dict[str, Any] = {}
        for rk, rv in rationales.items():
            key_s = str(rk).strip()
            if not key_s:
                continue
            if isinstance(rv, str):
                norm_rats[key_s] = rv
            elif isinstance(rv, Sequence) and not isinstance(rv, (bytes, bytearray)) and all(isinstance(x, str) for x in rv):
                norm_rats[key_s] = list(rv)
            else:
                raise ValueError(f"{path}.rationales[{rk!r}] must be a string or list of strings")
        if norm_rats:
            out["rationales"] = norm_rats

    key_sources = raw.get("key_sources")
    if key_sources is not None:
        if not isinstance(key_sources, Sequence) or isinstance(key_sources, (str, bytes, bytearray)):
            raise ValueError(f"{path}.key_sources must be a list of strings")
        if not all(isinstance(s, str) for s in key_sources):
            raise ValueError(f"{path}.key_sources entries must all be strings")
        cleaned_sources = [s.strip() for s in key_sources if s.strip()]
        if cleaned_sources:
            out["key_sources"] = cleaned_sources

    extra = raw.get("extra")
    if extra is not None:
        if not isinstance(extra, Mapping):
            raise ValueError(f"{path}.extra must be an object")
        _assert_json_safe(extra, f"{path}.extra")
        out["extra"] = json.loads(json.dumps(extra, allow_nan=False))

    return out


def validate_round(raw: Any, *, path: str = "round") -> dict[str, Any]:
    """Validate and normalize one canonical prior forecast round."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"{path} must be an object")
    run_id = _clean_str(raw.get("run_id"))
    if not run_id:
        raise ValueError(f"{path}.run_id must be a non-empty string")
    date_str = _clean_str(raw.get("date"))
    if not date_str:
        raise ValueError(f"{path}.date must be a non-empty ISO date string")

    models_raw = raw.get("models")
    if models_raw is None:
        models_raw = []
    if not isinstance(models_raw, Sequence) or isinstance(models_raw, (str, bytes, bytearray)):
        raise ValueError(f"{path}.models must be a list of model record objects")
    models = [validate_model_record(m, path=f"{path}.models[{i}]") for i, m in enumerate(models_raw)]

    out: dict[str, Any] = {
        "run_id": run_id,
        "date": date_str,
        "models": models,
    }

    ts = _clean_str(raw.get("timestamp"))
    if ts:
        out["timestamp"] = ts
    inst = _clean_str(raw.get("instrument"))
    if inst:
        out["instrument"] = inst
    agg = _clean_str(raw.get("aggregation"))
    if agg:
        out["aggregation"] = agg

    conditions = raw.get("conditions")
    if conditions is not None:
        if (
            not isinstance(conditions, Sequence)
            or isinstance(conditions, (str, bytes, bytearray))
            or not all(isinstance(c, str) for c in conditions)
        ):
            raise ValueError(f"{path}.conditions must be a list of strings")
        cleaned_conds = [c.strip() for c in conditions if c.strip()]
        if cleaned_conds:
            out["conditions"] = cleaned_conds

    questions = raw.get("questions")
    if questions is not None:
        if (
            not isinstance(questions, Sequence)
            or isinstance(questions, (str, bytes, bytearray))
            or not all(isinstance(q, Mapping) for q in questions)
        ):
            raise ValueError(f"{path}.questions must be a list of objects")
        _assert_json_safe(list(questions), f"{path}.questions")
        out["questions"] = json.loads(json.dumps(list(questions), allow_nan=False))

    ensemble = raw.get("ensemble")
    if ensemble is not None:
        if not isinstance(ensemble, Mapping):
            raise ValueError(f"{path}.ensemble must be an object")
        _assert_json_safe(ensemble, f"{path}.ensemble")
        ens_norm: dict[str, Any] = {}
        if "answers" in ensemble:
            if not isinstance(ensemble["answers"], Mapping):
                raise ValueError(f"{path}.ensemble.answers must be an object")
            ens_norm["answers"] = json.loads(json.dumps(ensemble["answers"], allow_nan=False))
        else:
            ens_norm["answers"] = {}
        if ensemble.get("weights") is not None:
            if not isinstance(ensemble["weights"], Mapping):
                raise ValueError(f"{path}.ensemble.weights must be an object")
            for wk, wv in ensemble["weights"].items():
                if not isinstance(wv, (int, float)) or isinstance(wv, bool) or not math.isfinite(float(wv)):
                    raise ValueError(f"{path}.ensemble.weights[{wk!r}] must be a finite number")
            ens_norm["weights"] = {str(k): float(v) for k, v in ensemble["weights"].items()}
        if ensemble.get("summary") is not None:
            if isinstance(ensemble["summary"], (str, Mapping)):
                ens_norm["summary"] = json.loads(json.dumps(ensemble["summary"], allow_nan=False))
            else:
                raise ValueError(f"{path}.ensemble.summary must be a string or object")
        if ensemble.get("extra") is not None:
            if not isinstance(ensemble["extra"], Mapping):
                raise ValueError(f"{path}.ensemble.extra must be an object")
            ens_norm["extra"] = json.loads(json.dumps(ensemble["extra"], allow_nan=False))
        out["ensemble"] = ens_norm

    extra = raw.get("extra")
    if extra is not None:
        if not isinstance(extra, Mapping):
            raise ValueError(f"{path}.extra must be an object")
        _assert_json_safe(extra, f"{path}.extra")
        out["extra"] = json.loads(json.dumps(extra, allow_nan=False))

    return out


def validate_config(raw: Any) -> dict[str, Any]:
    """Validate and normalize a `prior_history` configuration dict."""
    if not isinstance(raw, Mapping):
        raise ValueError("prior_history must be an object")
    unknown = sorted(set(raw.keys()) - _CONFIG_ALLOWED_KEYS)
    if unknown:
        raise ValueError(f"prior_history contains unsupported key(s): {unknown}")

    scope = raw.get("scope")
    if not isinstance(scope, str) or scope not in SCOPES:
        raise ValueError(f"prior_history.scope must be one of {sorted(SCOPES)}")

    history_dir = _normalize_history_dir(raw.get("dir"))

    max_rounds = raw.get("max_rounds")
    if max_rounds is not None:
        if not _is_int(max_rounds) or max_rounds < 1 or max_rounds > MAX_ROUNDS:
            raise ValueError(f"prior_history.max_rounds must be an integer between 1 and {MAX_ROUNDS}")

    append_prompt = raw.get("append_prompt", True)
    if not isinstance(append_prompt, bool):
        raise ValueError("prior_history.append_prompt must be a boolean")

    rounds_raw = raw.get("rounds")
    if rounds_raw is None:
        rounds_raw = []
    if not isinstance(rounds_raw, Sequence) or isinstance(rounds_raw, (str, bytes, bytearray)):
        raise ValueError("prior_history.rounds must be a list of round objects")
    if len(rounds_raw) > MAX_ROUNDS:
        raise ValueError(f"prior_history.rounds cannot exceed {MAX_ROUNDS} rounds")
    norm_rounds = [validate_round(r, path=f"prior_history.rounds[{i}]") for i, r in enumerate(rounds_raw)]

    return {
        "scope": scope,
        "dir": history_dir,
        "max_rounds": int(max_rounds) if max_rounds is not None else None,
        "append_prompt": append_prompt,
        "rounds": norm_rounds,
    }


# ── Model identity matching & scope filtering ────────────────────────────────

@dataclass(frozen=True)
class _TargetIdentity:
    model_ids: frozenset[str]
    model_key: str | None
    label: str | None
    display_model: str | None
    is_string: bool
    raw_string: str | None = None


def _expand_model_ids(*raw_ids: Any) -> frozenset[str]:
    """Collect cleaned model IDs together with their canonical `panel.pi_model()` forms."""
    ids: set[str] = set()
    for raw in raw_ids:
        s = _clean_str(raw)
        if not s:
            continue
        ids.add(s)
        if "/" in s:
            canon = _clean_str(panel_mod.pi_model(s))
            if canon:
                ids.add(canon)
    return frozenset(ids)


def _extract_target_identity(target_model: str | Mapping[str, Any] | None) -> _TargetIdentity:
    """Extract canonical + route model IDs, key, and label for `scope='self'` matching."""
    if isinstance(target_model, str):
        s = target_model.strip()
        if not s:
            raise ValueError("target_model must be non-empty when scope='self'")
        model_ids = _expand_model_ids(s)
        if "/" in s:
            display = _clean_str(panel_mod.pi_model(s)) or s
            return _TargetIdentity(
                model_ids=model_ids,
                model_key=None,
                label=None,
                display_model=display,
                is_string=True,
                raw_string=s,
            )
        return _TargetIdentity(
            model_ids=model_ids,
            model_key=s,
            label=None,
            display_model=s,
            is_string=True,
            raw_string=s,
        )
    if isinstance(target_model, Mapping):
        t_pi = _clean_str(target_model.get("pi_model"))
        t_model = _clean_str(target_model.get("model"))
        t_route = _clean_str(target_model.get("route"))
        model_ids = _expand_model_ids(t_pi, t_model, t_route)
        t_key = _clean_str(target_model.get("model_key") or target_model.get("key"))
        t_label = _clean_str(target_model.get("label"))
        if not (model_ids or t_key or t_label):
            raise ValueError(
                "target_model mapping must contain at least one of 'model', 'pi_model', 'model_key', 'key', or 'label'"
            )
        display_model = (
            t_pi
            or (_clean_str(panel_mod.pi_model(t_model)) if t_model and "/" in t_model else t_model)
            or t_route
        )
        return _TargetIdentity(
            model_ids=model_ids,
            model_key=t_key,
            label=t_label,
            display_model=display_model,
            is_string=False,
            raw_string=None,
        )
    raise ValueError("target_model is required when scope='self'")


def _model_matches(entry: Mapping[str, Any], target: _TargetIdentity) -> bool:
    """Strict exact model identity matching for `scope='self'` isolation.

    Matches across equivalent route and canonical `pi_model` spellings (e.g.
    `openai/responses/gpt-6.3-astra` <-> `openai/gpt-6.3-astra` and
    `gemini/gemini-4-neon` <-> `google/gemini-4-neon`) while never falling back
    to `model_key` or `label` when both sides carry model IDs that disagree
    (preventing cross-version leakage across reused slot keys).
    """
    e_model_ids = _expand_model_ids(entry.get("model"), entry.get("pi_model"))
    e_key = _clean_str(entry.get("model_key"))
    e_label = _clean_str(entry.get("label"))

    if target.is_string:
        assert target.raw_string is not None
        if "/" in target.raw_string:
            return bool(target.model_ids & e_model_ids)
        if e_key is not None and e_key == target.raw_string:
            return True
        if target.raw_string in e_model_ids:
            return True
        return False

    # Mapping target: compare on all valid model IDs (pi_model + route + canonicalized)
    # when both sides have model IDs so different model versions that happen to reuse
    # a slot/key never cross-match.
    if target.model_ids and e_model_ids:
        return bool(target.model_ids & e_model_ids)
    if target.model_key and e_key:
        return target.model_key == e_key
    if target.label and e_label:
        return target.label == e_label
    return False


def _display_target_label(target: _TargetIdentity) -> str:
    return target.label or target.display_model or target.model_key or "self"


def filter_rounds(
    rounds: Sequence[Mapping[str, Any]],
    *,
    scope: str,
    target_model: str | Mapping[str, Any] | None = None,
    max_rounds: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Normalize, sort chronologically, apply scope isolation, and cap depth.

    Returns `(selected_rounds, skipped_no_match_count)`.
    """
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {sorted(SCOPES)}, got {scope!r}")
    if max_rounds is not None and (not _is_int(max_rounds) or max_rounds < 1):
        raise ValueError("max_rounds must be a positive integer or None")
    if scope == "none":
        return [], 0

    normalized = [validate_round(r, path=f"rounds[{i}]") for i, r in enumerate(rounds)]
    normalized.sort(key=lambda r: (r["date"], r.get("timestamp") or "", r["run_id"]))

    skipped = 0
    if scope == "self":
        target = _extract_target_identity(target_model)
        scoped: list[dict[str, Any]] = []
        for rnd in normalized:
            own_models = [m for m in rnd["models"] if _model_matches(m, target)]
            if not own_models:
                skipped += 1
                continue
            # Strip ALL ensemble aggregates, weights, and other models completely.
            clean_round: dict[str, Any] = {
                "run_id": rnd["run_id"],
                "date": rnd["date"],
                "models": own_models,
            }
            for k in ("timestamp", "instrument", "conditions", "questions", "extra"):
                if k in rnd:
                    clean_round[k] = rnd[k]
            scoped.append(clean_round)
    else:
        scoped = normalized

    if max_rounds is not None and len(scoped) > max_rounds:
        scoped = scoped[-max_rounds:]
    return scoped, skipped


# ── Markdown & prompt rendering ──────────────────────────────────────────────

def _render_model_rationale_md(
    model_rec: Mapping[str, Any],
    *,
    run_id: str,
    date: str,
    timestamp: str | None = None,
) -> str:
    title_id = model_rec.get("label") or model_rec.get("model") or model_rec.get("model_key") or "Model"
    lines = [
        f"# Prior Forecast Rationale: {title_id}",
        "",
        f"- **Run ID:** `{run_id}`",
        f"- **Date:** `{date}`",
    ]
    if timestamp:
        lines.append(f"- **Timestamp:** `{timestamp}`")
    if model_rec.get("model"):
        lines.append(f"- **Model:** `{model_rec['model']}`")
    if model_rec.get("model_key"):
        lines.append(f"- **Model Key:** `{model_rec['model_key']}`")
    lines.append("")

    has_body = False
    top_rat = model_rec.get("rationale")
    if isinstance(top_rat, str) and top_rat.strip():
        has_body = True
        lines.append("## Overall Rationale")
        lines.append("")
        lines.append(top_rat.strip())
        lines.append("")

    rats = model_rec.get("rationales")
    if isinstance(rats, Mapping) and rats:
        has_body = True
        lines.append("## Section / Question Rationales")
        lines.append("")
        for key, val in rats.items():
            lines.append(f"### {key}")
            lines.append("")
            if isinstance(val, list):
                for item in val:
                    lines.append(f"- {item.strip()}")
            else:
                lines.append(str(val).strip())
            lines.append("")

    if not has_body:
        lines.append("_No rationale text was recorded for this round._")
        lines.append("")

    sources = model_rec.get("key_sources")
    if isinstance(sources, list) and sources:
        lines.append("## Key Sources")
        lines.append("")
        for src in sources:
            lines.append(f"- {src}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _render_readme(
    *,
    scope: str,
    history_dir: str,
    round_count: int,
    target_label: str | None = None,
) -> str:
    if scope == "self":
        scope_desc = (
            f"Self-only history (`scope=self`) for `{target_label}`: contains ONLY your own prior "
            "forecasts and full rationales. No other model's outputs or ensemble aggregates are included."
        )
    else:
        scope_desc = (
            "Shared panel history (`scope=ensemble`): contains prior ensemble aggregates as well as "
            "individual model forecasts and full rationales from previous rounds."
        )
    lines = [
        "# Prior Forecast History (Read-Only)",
        "",
        scope_desc,
        "",
        f"All files under `{history_dir}/` are **read-only** and cannot be modified.",
        "",
        "## Files",
        "",
        f"- `{history_dir}/index.json` — chronological index of all {round_count} available prior round(s) with file paths and SHA-256 checksums.",
        f"- `{history_dir}/latest.json` — summary of the most recent prior round.",
        f"- `{history_dir}/rounds/<NNN>_<date>_<run_id>/summary.json` — structured forecasts for that round.",
        f"- `{history_dir}/rounds/<NNN>_<date>_<run_id>/questions.json` — question wording/metadata (when recorded).",
        f"- `{history_dir}/rounds/<NNN>_<date>_<run_id>/models/<model>.json` — structured model answers, metadata, and rationales.",
        f"- `{history_dir}/rounds/<NNN>_<date>_<run_id>/models/<model>_rationale.md` — full readable rationale and key sources.",
        "",
        "## Tips",
        "",
        "- Use `read` on `index.json` or `latest.json` first for a quick overview.",
        f"- Use `grep` with `path=\"{history_dir}\"` to search prior rationales for a specific question or topic.",
        f"- Use `run_python` to load JSON files under `{history_dir}/rounds/` and inspect numerical trajectories across rounds.",
    ]
    if round_count == 0:
        lines.extend([
            "",
            "_Note: No prior rounds are recorded for this scope yet._",
        ])
    return "\n".join(lines) + "\n"


def prompt_instruction(
    scope: str,
    *,
    history_dir: str = DEFAULT_HISTORY_DIR,
    round_count: int = 0,
) -> str:
    """Minimal in-environment prompt pointer to the read-only workspace history."""
    if scope == "none":
        return ""
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {sorted(SCOPES)}, got {scope!r}")
    hdir = _normalize_history_dir(history_dir)
    if round_count <= 0:
        return (
            f"No prior forecast rounds are recorded in `{hdir}/` for this run; "
            "form your forecast independently from current evidence."
        )
    if scope == "self":
        return (
            f"Your own prior forecast history (your previous forecasts and full rationales across "
            f"{round_count} prior round(s)) is mounted read-only under `{hdir}/` "
            f"(start with `{hdir}/README.md` and `{hdir}/index.json`; inspect with `read`, `grep`, or `run_python`). "
            "Review your prior reasoning where useful and explain what new evidence changed or confirmed your views."
        )
    return (
        f"Prior forecast history (ensemble aggregates and individual model forecasts with full rationales across "
        f"{round_count} prior round(s)) is mounted read-only under `{hdir}/` "
        f"(start with `{hdir}/README.md` and `{hdir}/index.json`; inspect with `read`, `grep`, or `run_python`). "
        "Review prior forecasts and rationales where useful and explain what new evidence changed or confirmed your views."
    )


def apply_prompt_instruction(prompt: str, bundle: WorkspaceHistory) -> str:
    """Append `bundle.prompt_note` to `prompt` cleanly if active and not already present."""
    if not bundle.prompt_note:
        return prompt
    if bundle.prompt_note in prompt:
        return prompt
    return f"{prompt.rstrip()}\n\n{bundle.prompt_note}"


# ── Workspace materialization ────────────────────────────────────────────────

def build_workspace_files(
    rounds: Sequence[Mapping[str, Any]],
    *,
    scope: str = "ensemble",
    target_model: str | Mapping[str, Any] | None = None,
    history_dir: str = DEFAULT_HISTORY_DIR,
    max_rounds: int | None = None,
    append_prompt: bool = True,
) -> WorkspaceHistory:
    """Materialize scoped prior forecast rounds into read-only workspace files.

    Returns a `WorkspaceHistory` bundle whose `files` map workspace-relative
    paths to UTF-8 text and whose `readonly` lists `(history_dir,)` so both
    workspace file tools and `bwrap --ro-bind` enforce immutability.
    """
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {sorted(SCOPES)}, got {scope!r}")
    if scope == "none":
        return WorkspaceHistory(
            scope="none",
            history_dir=None,
            files={},
            readonly=(),
            prompt_note="",
            metadata={
                "schema": SCHEMA,
                "scope": "none",
                "dir": None,
                "rounds_included": 0,
                "round_ids": [],
                "file_count": 0,
                "manifest_sha256": None,
            },
        )

    hdir = _normalize_history_dir(history_dir)
    target_tuple = _extract_target_identity(target_model) if scope == "self" else None
    target_label = _display_target_label(target_tuple) if target_tuple is not None else None

    selected, skipped = filter_rounds(
        rounds,
        scope=scope,
        target_model=target_model,
        max_rounds=max_rounds,
    )

    files: dict[str, str] = {}
    file_hashes: dict[str, str] = {}

    def _add(rel_inside_hdir: str, content: str) -> str:
        full_rel = f"{hdir}/{rel_inside_hdir}"
        files[full_rel] = content
        file_hashes[rel_inside_hdir] = _sha256_text(content)
        return rel_inside_hdir

    used_round_dirs: set[str] = set()
    index_rounds: list[dict[str, Any]] = []
    latest_summary: dict[str, Any] | None = None

    for idx, rnd in enumerate(selected, start=1):
        run_slug = _unique_slug(f"{idx:03d}_{rnd['date']}_{rnd['run_id']}", used_round_dirs, fallback=f"{idx:03d}")
        rdir = f"rounds/{run_slug}"

        questions_rel: str | None = None
        if rnd.get("questions"):
            questions_rel = _add(
                f"{rdir}/questions.json",
                _canonical_json({
                    "run_id": rnd["run_id"],
                    "date": rnd["date"],
                    "questions": rnd["questions"],
                }),
            )

        used_model_slugs: set[str] = set()
        model_index: list[dict[str, Any]] = []
        for m in rnd["models"]:
            ident = m.get("model_key") or m.get("model") or m.get("label") or "model"
            mslug = _unique_slug(str(ident), used_model_slugs, fallback="model")
            rat_rel = _add(
                f"{rdir}/models/{mslug}_rationale.md",
                _render_model_rationale_md(
                    m,
                    run_id=rnd["run_id"],
                    date=rnd["date"],
                    timestamp=m.get("timestamp") or rnd.get("timestamp"),
                ),
            )
            m_payload = dict(m)
            m_payload["run_id"] = rnd["run_id"]
            m_payload["date"] = rnd["date"]
            m_payload["rationale_file"] = f"models/{mslug}_rationale.md"
            json_rel = _add(f"{rdir}/models/{mslug}.json", _canonical_json(m_payload))
            entry_ref: dict[str, Any] = {
                "file": json_rel,
                "rationale_file": rat_rel,
            }
            for field in ("model", "model_key", "label"):
                if field in m:
                    entry_ref[field] = m[field]
            model_index.append(entry_ref)

        summary_obj: dict[str, Any] = {
            "schema": SCHEMA,
            "scope": scope,
            "run_id": rnd["run_id"],
            "date": rnd["date"],
        }
        for field in ("timestamp", "instrument", "conditions", "extra"):
            if field in rnd:
                summary_obj[field] = rnd[field]
        if questions_rel is not None:
            summary_obj["questions_file"] = questions_rel

        if scope == "ensemble":
            if "aggregation" in rnd:
                summary_obj["aggregation"] = rnd["aggregation"]
            if "ensemble" in rnd:
                summary_obj["ensemble"] = rnd["ensemble"]
            summary_obj["models"] = model_index
        else:
            # Strict self-only summary: NO ensemble, NO weights, NO peer count or peer info.
            own_records = []
            for m, ref in zip(rnd["models"], model_index):
                item: dict[str, Any] = {
                    "file": ref["file"],
                    "rationale_file": ref["rationale_file"],
                    "answers": m["answers"],
                }
                for field in ("model", "model_key", "label", "timestamp"):
                    if field in m:
                        item[field] = m[field]
                own_records.append(item)
            summary_obj["self_forecasts"] = own_records

        summary_rel = _add(f"{rdir}/summary.json", _canonical_json(summary_obj))
        latest_summary = dict(summary_obj, round_dir=rdir, summary_file=summary_rel)

        idx_entry: dict[str, Any] = {
            "index": idx,
            "run_id": rnd["run_id"],
            "date": rnd["date"],
            "dir": rdir,
            "summary_file": summary_rel,
            "model_files": model_index,
        }
        if "timestamp" in rnd:
            idx_entry["timestamp"] = rnd["timestamp"]
        if questions_rel is not None:
            idx_entry["questions_file"] = questions_rel
        index_rounds.append(idx_entry)

    latest_payload: dict[str, Any] = {
        "schema": SCHEMA,
        "scope": scope,
        "latest": latest_summary,
    }
    _add("latest.json", _canonical_json(latest_payload))

    readme_text = _render_readme(
        scope=scope,
        history_dir=hdir,
        round_count=len(selected),
        target_label=target_label,
    )
    _add("README.md", readme_text)

    index_payload: dict[str, Any] = {
        "schema": SCHEMA,
        "scope": scope,
        "history_dir": hdir,
        "round_count": len(selected),
        "readme_file": "README.md",
        "latest_file": "latest.json",
        "rounds": index_rounds,
        "file_sha256": dict(sorted(file_hashes.items())),
    }
    if scope == "self" and target_label is not None:
        index_payload["target_model"] = target_label
    index_text = _canonical_json(index_payload)
    files[f"{hdir}/index.json"] = index_text
    manifest_sha = _sha256_text(index_text)

    note = prompt_instruction(scope, history_dir=hdir, round_count=len(selected)) if append_prompt else ""
    metadata: dict[str, Any] = {
        "schema": SCHEMA,
        "scope": scope,
        "dir": hdir,
        "rounds_included": len(selected),
        "rounds_skipped_no_match": skipped,
        "round_ids": [r["run_id"] for r in selected],
        "file_count": len(files),
        "manifest_sha256": manifest_sha,
    }
    if scope == "self" and target_label is not None:
        metadata["target_model"] = target_label

    return WorkspaceHistory(
        scope=scope,
        history_dir=hdir,
        files=files,
        readonly=(hdir,),
        prompt_note=note,
        metadata=metadata,
    )


def materialize_config(
    config: Mapping[str, Any] | None,
    *,
    target_model: str | Mapping[str, Any] | None = None,
) -> WorkspaceHistory:
    """Validate a `prior_history` config dict and materialize it for `target_model`."""
    if config is None:
        return build_workspace_files((), scope="none")
    norm = validate_config(config)
    return build_workspace_files(
        norm["rounds"],
        scope=norm["scope"],
        target_model=target_model,
        history_dir=norm["dir"],
        max_rounds=norm["max_rounds"],
        append_prompt=norm["append_prompt"],
    )


# ── Generic adapter for `fri-forecastd` canonical result.json ────────────────

def from_service_result(
    result: Mapping[str, Any],
    *,
    run_id: str,
    date: str,
    timestamp: str | None = None,
    questions: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Convert a canonical `fri-forecastd` `result.json` dict into a prior round record."""
    if not isinstance(result, Mapping):
        raise ValueError("result must be a mapping")
    mode = result.get("mode")
    agg = result.get("aggregation") or {}
    weights = agg.get("weights") if isinstance(agg.get("weights"), Mapping) else None
    ens_answers: dict[str, Any] = {}
    if mode == "questions":
        for item in result.get("items") or []:
            qid = item.get("question_id")
            horizon = item.get("horizon", "default")
            if not qid:
                continue
            ens_answers.setdefault(qid, {})[horizon] = item.get("aggregate")

    model_records: list[dict[str, Any]] = []
    for m in result.get("models") or []:
        if m.get("status") != "succeeded":
            continue
        ans_obj = m.get("answer") or {}
        cells = m.get("cells") or {}
        answers: dict[str, Any] = {}
        rationales: dict[str, str] = {}
        if mode == "questions":
            for cell_key, cell in cells.items():
                if not isinstance(cell, Mapping):
                    continue
                qid = cell.get("question_id") or (cell_key.split("|", 1)[0] if "|" in cell_key else cell_key)
                horizon = cell.get("horizon") or (cell_key.split("|", 1)[1] if "|" in cell_key else "default")
                val = {k: v for k, v in cell.items() if k not in ("question_id", "horizon", "rationale")}
                answers.setdefault(qid, {})[horizon] = val
                rat = cell.get("rationale")
                if isinstance(rat, str) and rat.strip():
                    rationales[f"{qid}|{horizon}" if horizon != "default" else qid] = rat.strip()
        else:
            answers = dict(cells) if cells else {}

        model_id = m.get("pi_model") or m.get("model") or m.get("model_key") or m.get("epoch_name")
        model_records.append(
            make_model_record(
                model=str(model_id),
                model_key=m.get("model_key"),
                label=m.get("epoch_name") or m.get("model_key"),
                answers=answers,
                rationale=ans_obj.get("rationale") if isinstance(ans_obj.get("rationale"), str) else None,
                rationales=rationales or None,
                key_sources=ans_obj.get("key_sources") if isinstance(ans_obj.get("key_sources"), list) else None,
            )
        )

    ensemble_payload: dict[str, Any] | None = None
    if ens_answers or weights:
        ensemble_payload = {"answers": ens_answers}
        if weights:
            ensemble_payload["weights"] = dict(weights)

    return make_round(
        run_id=run_id,
        date=date,
        timestamp=timestamp,
        instrument=result.get("project"),
        aggregation=agg.get("method"),
        questions=questions,
        ensemble=ensemble_payload,
        models=model_records,
    )
