"""Rule B panel resolution, H=5 ECI-gap weighting, and direct-lab key validation.

Standing invariant:
- Direct lab APIs ONLY: never uses or recommends OpenRouter or consumer CLI logins.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any

from fri_forecaster import alert, eci, keys, panel, panel_refresh
from fri_forecaster.keys import canonical_lab
from fri_forecaster.panel import (
    ECI_WEIGHT_HALF_LIFE,
    MissingKeyError,
    PANEL_K,
    PANEL_SET_RULE_B,
    RULE_LAB,
    aggregate,
    eci_weights,
    rule_b_roster,
    rule_b_roster_with_skipped,
    weighted_mean,
)


# Direct developer-lab API key env vars ONLY (never OpenRouter).
DIRECT_LAB_KEYS = {
    "Anthropic": "ANTHROPIC_API_KEY",
    "OpenAI": "OPENAI_API_KEY",
    "Google DeepMind": "GEMINI_API_KEY",
    "xAI": "XAI_API_KEY",
    "Meta": "META_API_KEY",
    "Moonshot": "MOONSHOT_API_KEY",
    "Alibaba": "DASHSCOPE_API_KEY",
    "DeepSeek": "DEEPSEEK_API_KEY",
    "Z.ai": "ZAI_API_KEY",
    "Mistral AI": "MISTRAL_API_KEY",
    "MiniMax": "MINIMAX_API_KEY",
    "Cohere": "COHERE_API_KEY",
}

DIRECT_PROVIDER_KEYS = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "google": "GEMINI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "xai": "XAI_API_KEY",
    "meta": "META_API_KEY",
    "moonshot": "MOONSHOT_API_KEY",
    "alibaba": "DASHSCOPE_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "zai": "ZAI_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "minimax": "MINIMAX_API_KEY",
    "cohere": "COHERE_API_KEY",
}

RESEARCH_BACKEND_KEYS: dict[str, tuple[str, ...]] = {
    "exa": ("EXA_API_KEY",),
    "exa-lite": ("EXA_API_KEY",),
    "tavily": ("TAVILY_API_KEY",),
    "keenable": ("KEENABLE_API_KEY",),
    "perplexity-fast": ("PERPLEXITY_API_KEY", "EXA_API_KEY"),
}


def _research_backend_env_vars(research_backend: str | None) -> tuple[str, ...]:
    if not research_backend:
        return ()
    spec = RESEARCH_BACKEND_KEYS.get(research_backend)
    if not spec:
        return ()
    if isinstance(spec, str):
        return (spec,)
    return tuple(spec)


def _all_research_backend_env_vars() -> set[str]:
    out: set[str] = set()
    for spec in RESEARCH_BACKEND_KEYS.values():
        if isinstance(spec, str):
            out.add(spec)
        else:
            out.update(spec)
    return out


def _check_research_backend_keys(research_backend: str | None, present: set[str]) -> tuple[dict | None, list[dict]]:
    if not research_backend:
        return None, []
    rkeys = _research_backend_env_vars(research_backend)
    missing_rkeys = [k for k in rkeys if k not in present]
    r_present = not missing_rkeys
    primary = rkeys[0] if rkeys else None
    info = {
        "backend": research_backend,
        "env_var": primary,
        "env_vars": list(rkeys),
        "has_key": r_present,
    }
    missing_entries = [
        {
            "seat": None,
            "model": f"research:{research_backend}",
            "lab": research_backend,
            "eci": None,
            "env_var": mk,
            "env_vars": list(rkeys),
            "routing": "direct",
            "has_key": False,
            "message": f"research backend '{research_backend}' requires {mk}",
        }
        for mk in missing_rkeys
    ]
    return info, missing_entries

DISALLOWED_ROUTE_PROVIDERS = frozenset({"openrouter"})
_EXPLICIT_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def is_safe_model_segment(segment: Any) -> bool:
    """Return True iff `segment` is a path-safe provider/model identifier segment."""
    return (
        isinstance(segment, str)
        and bool(_EXPLICIT_SEGMENT_RE.fullmatch(segment))
        and ".." not in segment
        and not segment.endswith(".")
    )


def validate_explicit_model_spec(raw_model: Any) -> str:
    """Validate and normalize a single explicit `'provider/model'` spec string.

    Accepts canonical 2-segment `'provider/model'` routes (plus the repository's
    3-segment `'openai/responses/<model>'` and `'deepinfra/<org>/<model>'` routes,
    and 3-segment `'openrouter/...'` only so callers can surface the explicit
    OpenRouter-disallowed error when segments are otherwise clean). Raises
    `ValueError` on empty, `.`/`..`, whitespace, backslash, extra-slash, or
    path-unsafe segments.
    """
    if not isinstance(raw_model, str):
        raise ValueError("explicit model entry must be a 'provider/model' string")
    spec = raw_model.strip()
    if "/" not in spec:
        raise ValueError(f"invalid explicit model {raw_model!r}: expected 'provider/model'")
    parts = spec.split("/")
    if not all(is_safe_model_segment(part) for part in parts):
        raise ValueError(
            f"invalid explicit model {raw_model!r}: provider and model segments must be path-safe identifiers"
        )
    prov_low = parts[0].lower()
    if len(parts) == 2:
        return spec
    if len(parts) == 3 and (
        (prov_low == "openai" and parts[1] == "responses")
        or prov_low == "deepinfra"
        or prov_low in DISALLOWED_ROUTE_PROVIDERS
    ):
        return spec
    raise ValueError(
        f"invalid explicit model {raw_model!r}: expected 'provider/model' without extra '/' segments"
    )


def direct_env_var_for(organization=None, *, model: str | None = None, lab: str | None = None, model_name: str | None = None) -> tuple[str | None, str]:
    """Resolve the required DIRECT lab API key env var (never OpenRouter).

    Returns (env_var_name_or_None, routing_mode).
    """
    if model and "/" in model:
        prov = model.split("/", 1)[0].strip().lower()
        if prov in DISALLOWED_ROUTE_PROVIDERS:
            return None, "disallowed_openrouter"
        if prov in DIRECT_PROVIDER_KEYS:
            return DIRECT_PROVIDER_KEYS[prov], "direct"
        if prov == "deepinfra":
            return "DEEPINFRA_API_KEY", "deepinfra"
    resolved_lab = lab or canonical_lab(organization, model=model, model_name=model_name)
    if resolved_lab and resolved_lab in DIRECT_LAB_KEYS:
        return DIRECT_LAB_KEYS[resolved_lab], "direct"
    return None, "direct_unknown_lab"


def read_key_names(*, env: dict[str, str] | None = None, env_file: str | Path | None = None) -> set[str]:
    """Return ONLY the names of non-empty keys present (never secret values)."""
    if env is not None:
        return {k for k, v in env.items() if v}
    found: set[str] = set()
    path = Path(env_file).expanduser() if env_file else keys.path()
    for k, v in keys.parse_env(path).items():
        if v:
            found.add(k)
    if env_file is None:
        for k in set(keys.KEYS) | set(DIRECT_LAB_KEYS.values()) | _all_research_backend_env_vars():
            if os.environ.get(k):
                found.add(k)
    return found


def format_missing_keys(missing_keys: list[dict], snapshot_name: str | None = None) -> str:
    header = (
        f"missing direct API key(s) for Rule B ensemble ({snapshot_name})"
        if snapshot_name
        else "missing direct API key(s) for Rule B ensemble"
    )
    parts = [item["message"] for item in missing_keys]
    return f"{header}: " + "; ".join(parts)


def notify_missing_keys(deployment: str | None, missing_keys: list[dict], snapshot_name: str | None = None) -> int:
    """Dispatch a page alert via fri_forecaster.alert when direct API keys are missing."""
    if not deployment or not missing_keys:
        return 0
    body = format_missing_keys(missing_keys, snapshot_name)
    return alert.send(deployment, "missing API key for ensemble", body, severity="page")


def validate_ensemble_keys(
    ranked: list[dict],
    table: list[dict],
    k: int = PANEL_K,
    snapshot_name: str = "the snapshot",
    *,
    half_life: float = ECI_WEIGHT_HALF_LIFE,
    env: dict[str, str] | None = None,
    env_file: str | Path | None = None,
    research_backend: str | None = "exa",
) -> dict:
    """Preflight direct-lab key validation for the Rule B top-k ensemble.

    Never recommends or falls back to OpenRouter. Never exposes any secret value.
    """
    present = read_key_names(env=env, env_file=env_file)
    by_epoch = {m["epoch_name"]: m for m in table}
    ideal, skipped_gated = rule_b_roster_with_skipped(ranked, k=k, table=table)
    weights = eci_weights([r["eci"] for r, _ in ideal], half_life=half_life)

    roster: list[dict] = []
    members: list[dict] = []
    missing_keys: list[dict] = []
    unrunnable_with_key: list[dict] = []

    for seat, ((r, lab), weight) in enumerate(zip(ideal, weights), 1):
        row = by_epoch.get(r["model"])
        route = row["model"] if row else None
        env_var, routing = direct_env_var_for(
            r.get("organization"),
            model=route,
            lab=lab,
            model_name=r["model"],
        )
        has_key = bool(env_var and env_var in present)
        env_vars = [env_var] if env_var else []
        entry = {
            "seat": seat,
            "key": row["key"] if row else None,
            "label": row["label"] if row else r["model"],
            "model": r["model"],
            "lab": lab,
            "organization": r.get("organization"),
            "eci": r["eci"],
            "rank": r["rank"],
            "weight": round(weight, 6),
            "model_accessibility": r.get("model_accessibility"),
            "runnable": row is not None and routing != "disallowed_openrouter",
            "route": route,
            "pi_model": panel.pi_model(route) if route else None,
            "reasoning": panel.reasoning_for(route) if route else None,
            "env_var": env_var,
            "env_vars": env_vars,
            "routing": routing,
            "has_key": has_key,
        }
        roster.append(entry)
        if routing == "disallowed_openrouter":
            missing_keys.append({
                **entry,
                "message": (
                    f"{r['model']} (seat #{seat}, lab {lab}, ECI {r['eci']:.2f}) is routed via OpenRouter, "
                    "which is disallowed; configure a direct lab API route"
                ),
            })
        elif not has_key:
            need = env_var or f"direct API key for lab {lab}"
            missing_keys.append({
                **entry,
                "message": f"{r['model']} (seat #{seat}, lab {lab}, ECI {r['eci']:.2f}; need {need})",
            })
        elif row is None:
            unrunnable_with_key.append({
                **entry,
                "message": (
                    f"{r['model']} (seat #{seat}, lab {lab}, ECI {r['eci']:.2f}) has {env_var} set "
                    "but no runnable row in fri_forecaster/panel.py or auto_models.json"
                ),
            })
        else:
            members.append({
                **row,
                "seat": seat,
                "lab": lab,
                "eci": r["eci"],
                "rank": r["rank"],
                "weight": round(weight, 6),
                "organization": r.get("organization"),
                "pi_model": panel.pi_model(row["model"]),
                "reasoning": panel.reasoning_for(row["model"]),
                "env_var": env_var,
                "routing": routing,
            })

    # Renormalize H=5 ECI weights across the keyed runnable subset so active
    # member weights always sum to 1.0 (while `roster` preserves the ideal
    # top-k weights).
    if members:
        active_weights = eci_weights([m["eci"] for m in members], half_life=half_life)
        for m, aw in zip(members, active_weights):
            m["weight"] = round(aw, 6)

    research_info, research_missing = _check_research_backend_keys(research_backend, present)
    missing_keys.extend(research_missing)

    return {
        "ok": not missing_keys and not unrunnable_with_key and len(roster) >= k,
        "keys_ok": not missing_keys,
        "rule": RULE_LAB,
        "set": PANEL_SET_RULE_B,
        "k": k,
        "half_life": half_life,
        "snapshot": snapshot_name,
        "roster": roster,
        "members": members,
        "missing_keys": missing_keys,
        "unrunnable_with_key": unrunnable_with_key,
        "skipped_gated": skipped_gated,
        "research_key": research_info,
        "present_key_names": sorted(present),
    }


def resolve_rule_b_panel(
    *,
    snapshot_dir: str | Path | None = None,
    auto: str | Path | None = None,
    k: int = PANEL_K,
    half_life: float = ECI_WEIGHT_HALF_LIFE,
    env: dict[str, str] | None = None,
    env_file: str | Path | None = None,
    require_all_keys: bool = False,
    research_backend: str | None = "exa",
    alert_deployment: str | None = None,
    ensure_fresh: bool = False,
    freshness_ttl_sec: float | None = None,
    lock_path: str | Path | None = None,
    fail_open: bool = True,
    freshness_fn=None,
    autoreg_fn=None,
) -> dict:
    """Resolve the active Rule B panel from the newest ECI snapshot and validate direct lab keys.

    By default (`require_all_keys=False`), alerts on any missing direct lab keys
    and returns the available keyed labs from the top-k Rule B roster with
    renormalized H=5 ECI weights summing to 1.0 (never backfilling with a 5th
    lab). Pass `require_all_keys=True` to refuse any missing key.

    When `ensure_fresh=True`, checks snapshot freshness (TTL + conditional GET +
    single-flight lock + fail-open) before reading the snapshot.
    """
    freshness_info: dict | None = None
    if ensure_fresh:
        check_fresh = freshness_fn or panel_refresh.ensure_fresh
        freshness_info = check_fresh(
            snapshot_dir=snapshot_dir,
            lock_path=lock_path,
            k=k,
            rule=RULE_LAB,
            half_life=half_life,
            auto_path=auto,
            max_age_sec=freshness_ttl_sec,
            fail_open=fail_open,
            alert_deployment=panel_refresh.DEFAULT_DEPLOYMENT,
            autoreg_fn=autoreg_fn,
            env=env,
            env_file=env_file,
        )

    day, snap_path = eci.latest(snapshot_dir)
    ranked = eci.ranked(snap_path)
    table = panel.models(auto, snapshot_dir)
    check = validate_ensemble_keys(
        ranked,
        table,
        k=k,
        snapshot_name=snap_path.name,
        half_life=half_life,
        env=env,
        env_file=env_file,
        research_backend=research_backend,
    )
    stale = eci.stale_message(snapshot_dir=snapshot_dir)
    check["snapshot_date"] = day.isoformat()
    check["snapshot_age_days"] = eci.age_days(snapshot_dir=snapshot_dir)
    warnings: list[str] = []
    if freshness_info and freshness_info.get("warning"):
        warnings.append(freshness_info["warning"])
    if stale:
        warnings.append(stale)
    for item in check.get("skipped_gated") or ():
        warnings.append(item["message"])
    check["warnings"] = warnings
    meta = eci.load_freshness(snapshot_dir)
    checked_at = (
        freshness_info.get("checked_at")
        if isinstance(freshness_info, dict) and freshness_info.get("checked_at") is not None
        else (meta.get("checked_at") if isinstance(meta, dict) else None)
    )
    check["snapshot_checked_at"] = checked_at
    if freshness_info is not None:
        check["freshness"] = {
            "status": freshness_info.get("status"),
            "refreshed": bool(freshness_info.get("refreshed")),
            "changed": bool(freshness_info.get("changed")),
            "not_modified": bool(freshness_info.get("not_modified")),
            "checked_at": checked_at,
            "age_sec": freshness_info.get("age_sec"),
        }

    if check["missing_keys"] and alert_deployment:
        notify_missing_keys(alert_deployment, check["missing_keys"], snap_path.name)
    if require_all_keys and check["missing_keys"]:
        raise MissingKeyError(
            format_missing_keys(check["missing_keys"], snap_path.name),
            check["missing_keys"],
            check_result=check,
        )
    if check["unrunnable_with_key"] and (require_all_keys or alert_deployment):
        msg = "; ".join(item["message"] for item in check["unrunnable_with_key"])
        raise panel.PanelError(f"Rule B ensemble cannot be seated: {msg}")
    if require_all_keys and len(check["members"]) < k:
        raise panel.PanelError(
            f"Rule B panel is short: only {len(check['members'])} of {k} runnable models in {snap_path.name}"
        )
    return check


def resolve_explicit_models(
    models: list[str],
    *,
    snapshot_dir: str | Path | None = None,
    auto: str | Path | None = None,
    env: dict[str, str] | None = None,
    env_file: str | Path | None = None,
    require_all_keys: bool = True,
    research_backend: str | None = "exa",
) -> dict:
    """Resolve an explicit list of direct-lab `provider/id` models (never OpenRouter)
    and validate that each model's direct lab API key (and research key) is present."""
    if not isinstance(models, (list, tuple)) or not models:
        raise ValueError("explicit models must be a non-empty list of 'provider/model' strings")
    validated_models = [validate_explicit_model_spec(raw_m) for raw_m in models]

    present = read_key_names(env=env, env_file=env_file)
    try:
        table = panel.models(auto, snapshot_dir)
    except Exception:
        table = list(panel.MODELS) + list(getattr(panel, "DIRECT_MODELS", ()))
    by_model = {}
    for row in table:
        by_model[row["model"]] = row
        by_model[panel.pi_model(row["model"])] = row

    roster, members, missing_keys, unrunnable = [], [], [], []
    seen_keys: set[str] = set()
    weight = round(1.0 / len(validated_models), 6)
    for seat, m_str in enumerate(validated_models, start=1):
        known = by_model.get(m_str)
        lab = canonical_lab(model=m_str) or m_str.split("/", 1)[0]
        env_var, routing = direct_env_var_for(model=m_str, lab=lab)
        has_key = bool(env_var and env_var in present)
        base_key = known["key"] if (known and known.get("key")) else m_str.rsplit("/", 1)[-1]
        if not is_safe_model_segment(base_key):
            raise ValueError(f"unsafe model key {base_key!r} derived from {m_str!r}")
        key = base_key
        suffix = seat
        while key in seen_keys:
            key = f"{base_key}-{suffix}"
            suffix += 1
        if not is_safe_model_segment(key):
            raise ValueError(f"unsafe model key {key!r} derived from {m_str!r}")
        seen_keys.add(key)
        label = known["label"] if known else key
        epoch_name = known["epoch_name"] if known else label
        entry = {
            "seat": seat,
            "model": epoch_name,
            "lab": lab,
            "eci": None,
            "rank": None,
            "weight": weight,
            "env_var": env_var,
            "routing": routing,
            "has_key": has_key,
            "runnable": routing != "disallowed_openrouter" and has_key,
            "key": key,
            "pi_model": panel.pi_model(m_str),
        }
        roster.append(entry)
        if routing == "disallowed_openrouter":
            unrunnable.append({
                **entry,
                "message": f"{m_str} is routed via OpenRouter, which is disallowed; configure a direct lab API route",
            })
        elif not has_key:
            need = env_var or f"direct API key for lab {lab}"
            missing_keys.append({
                **entry,
                "message": f"{m_str} (lab {lab}; need {need})",
            })
        else:
            members.append({
                "key": key,
                "label": label,
                "epoch_name": epoch_name,
                "model": m_str,
                "pi_model": panel.pi_model(m_str),
                "reasoning": panel.reasoning_for(m_str),
                "seat": seat,
                "lab": lab,
                "eci": None,
                "rank": None,
                "weight": weight,
                "env_var": env_var,
                "routing": routing,
            })

    if members:
        aw = round(1.0 / len(members), 6)
        for m in members:
            m["weight"] = aw

    research_info, research_missing = _check_research_backend_keys(research_backend, present)
    missing_keys.extend(research_missing)

    check = {
        "ok": not missing_keys and not unrunnable and len(members) == len(validated_models),
        "keys_ok": not missing_keys,
        "rule": "explicit",
        "set": "explicit",
        "k": len(validated_models),
        "half_life": None,
        "snapshot": None,
        "snapshot_date": None,
        "snapshot_age_days": None,
        "warnings": [],
        "roster": roster,
        "members": members,
        "missing_keys": missing_keys,
        "unrunnable_with_key": unrunnable,
        "research_key": research_info,
        "present_key_names": sorted(present),
    }
    if require_all_keys and missing_keys:
        raise MissingKeyError(format_missing_keys(missing_keys, "explicit"), missing_keys, check_result=check)
    if unrunnable:
        raise panel.PanelError("; ".join(item["message"] for item in unrunnable))
    return check
