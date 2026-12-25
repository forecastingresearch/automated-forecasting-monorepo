"""The model panel: Rule B (top k by Epoch ECI, <=1 model per lab, ECI-weighted H=5).

By default, every FRI dashboard (AIRO, RSI, EEAI) and ad-hoc forecast runner asks
THIS panel under Rule B:

  k = 4            the top 4 scored models in Epoch's Capabilities Index
                   (fri_forecaster.eci), at most one model per developer lab
                   (canonical_lab in fri_forecaster.keys).
  ECI-gap weights  each member's weight decays exponentially with its ECI gap
                   below the top member, with half-life H = 5.0 ECI points:
                   w_i = 2^(-(ECI_max - ECI_i) / 5) / sum_j 2^(-(ECI_max - ECI_j) / 5).
  key validation   preflight checks that a direct lab API key is available for
                   every model selected by the ECI rule (direct lab APIs only;
                   OpenRouter is never recommended or used). When 1+ top-k
                   labs lack a key, Rule B alerts on every missing key and runs
                   on the remaining keyed labs from the top-k roster (never
                   backfilling with a 5th lab) with renormalized H=5 ECI
                   weights summing to 1.0, failing hard only if 0 keyed labs
                   remain or a keyed top-k model is unrunnable.
  refusals         a member whose call the provider's safety system refused
                   (harness.is_refusal) is replaced, for that run, by its own
                   lab's next runnable model down the same snapshot
                   (refusal_alternates), weighted by its own ECI and recorded
                   as a substitution. No other failure seats another model.

Historical pre-Rule-B AIRO runs (`PANEL_SET = "eci_topk"`, before 2026-12-08)
retain their one-seat-per-family selection (`RULE_FAMILY`) when re-derived by
passing `rule=RULE_FAMILY`.

    python -m fri_forecaster.panel [--dir DIR] [--check-keys] [--json] [K]
        # the panel's top K (default PANEL_K), best first, one per line as
        # `<Epoch name> TAB <pi model id> TAB <lab>`: what `names sync` reads
"""
import argparse
import json
import os
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import alert, eci, keys

PANEL_K = 4
PANEL_SET = "eci_topk"                  # Legacy AIRO panel set name (untouched)
PANEL_SET_RULE_B = "eci_top4_1perlab"   # Default Rule B panel set name
RULE_FAMILY = "one_per_family"          # Legacy AIRO rule (<=1 per model family)
RULE_LAB = "one_per_lab"                # Rule B (<=1 per canonical developer lab)
DEFAULT_RULE = RULE_LAB
ECI_WEIGHT_HALF_LIFE = 5.0              # Validated ForecastBench ECI-gap half-life (H=5)
MAX_REFUSAL_ALTERNATES = 2              # Same-lab models tried, in ECI order, after a provider refusal
PROVIDER_REFUSAL = "provider_refusal"   # The one reason a recorded substitution may give

# ── The runnable models ──────────────────────────────────────────────────────
# key         a stable slug, what a dashboard keys its own columns on (AIRO's
#             colors and chart roles are in redlines/registry.py, by this key).
# family      the line whose versions supersede one another, for the one-seat
#             rule. By hand, and a judgement: Claude's tiers (Fable, Opus,
#             Sonnet, Haiku) are separate lines; OpenAI's plain GPT-n are one
#             line, the Pro tier another, and the code-named GPT-5.6 Sol /
#             GPT-6 Astra each their own -- so the 2026-09-08 panel seats Astra
#             beside GPT-5.5 Pro. Fold two families into one here if that ever
#             reads wrong; nothing else changes.
# label       the display name.
# model       `provider/id`. OpenAI ids that name the Responses API by a path
#             segment (`openai/responses/...`) are what AIRO's rows have always
#             recorded; pi_model() gives pi's spelling.
# epoch_name  Epoch's name for the model, exactly: the join to the index.
#
# Rows are never removed: a past run's panel is re-derived from its snapshot.
_FIELDS = ("key", "family", "label", "model", "epoch_name")
_ROWS = [
    ("gpt-3.5-turbo",     "gpt",           "GPT-3.5",        "openai/gpt-3.5-turbo-0125",                         "GPT-3.5 Turbo (Jan 2024)"),
    ("llama-3.3-70b",     "llama",         "Llama-3.3-70B",  "deepinfra/meta-llama/Llama-3.3-70B-Instruct-Turbo", "Llama 3.3 70B"),
    ("gpt-4o",            "gpt",           "GPT-4o",         "openai/gpt-4o",                                     "GPT-4o (Nov 2024)"),
    ("deepseek-v3",       "deepseek",      "DeepSeek-V3",    "deepinfra/deepseek-ai/DeepSeek-V3",                 "DeepSeek-V3"),
    ("claude-sonnet-4-5", "claude-sonnet", "Sonnet 4.5",     "anthropic/claude-sonnet-4-5-20250929",              "Claude Sonnet 4.5"),
    ("gpt-5",             "gpt",           "GPT-5",          "openai/gpt-5-2025-08-07",                           "GPT-5"),
    ("claude-opus-4-6",   "claude-opus",   "Opus 4.6",       "anthropic/claude-opus-4-6",                         "Claude Opus 4.6"),
    ("claude-opus-4-8",   "claude-opus",   "Opus 4.8",       "anthropic/claude-opus-4-8",                         "Claude Opus 4.8"),
    ("claude-fable-5",    "claude-fable",  "Fable 5",        "anthropic/claude-fable-5",                          "Claude Fable 5"),
    ("gpt-4.1",           "gpt",           "GPT-4.1",        "openai/gpt-4.1-2025-04-14",                         "GPT-4.1"),
    ("claude-haiku-4-5",  "claude-haiku",  "Haiku 4.5",      "anthropic/claude-haiku-4-5-20251001",               "Claude Haiku 4.5"),
    ("gpt-5.5-pro",       "gpt-pro",       "GPT-5.5 Pro",    "openai/gpt-5.5-pro",                                "GPT-5.5 Pro"),
    ("gpt-5.5",           "gpt",           "GPT-5.5",        "openai/gpt-5.5",                                    "GPT-5.5"),
    ("gemini-3.1-pro",    "gemini-pro",    "Gemini 3.1 Pro", "gemini/gemini-3.1-pro-preview",                     "Gemini 3.1 Pro"),
    ("grok-4.20",         "grok",          "Grok 4.20",      "xai/grok-4.20",                                     "Grok 4.20"),
    # Added 2026-08-28 with the ECI top-4 arm.
    ("claude-opus-5",     "claude-opus",   "Opus 5",         "anthropic/claude-opus-5",                           "Claude Opus 5"),
    ("gpt-5.6-sol",       "gpt-sol",       "GPT-5.6 Sol",    "openai/gpt-5.6-sol",                                "GPT-5.6 Sol"),
    # Added 2026-09-08: the index's new top two. GPT-6 Astra takes the
    # Responses API: on /v1/chat/completions OpenAI refuses function tools for
    # it under any reasoning effort, and the research tools are the point.
    ("claude-fable-5-1",  "claude-fable",  "Fable 5.1",      "anthropic/claude-fable-5-1",                        "Claude Fable 5.1"),
    ("gpt-6-astra",       "gpt-astra",     "GPT-6 Astra",    "openai/responses/gpt-6-astra",                      "GPT-6 Astra"),
    # Added 2026-10-01: the index ranks them first and third, so they take the
    # claude-opus seat from Opus 5 and a claude-sonnet seat of their own.
    ("claude-opus-5-5",   "claude-opus",   "Opus 5.5",       "anthropic/claude-opus-5-5",                         "Claude Opus 5.5"),
    ("claude-sonnet-5-5", "claude-sonnet", "Sonnet 5.5",     "anthropic/claude-sonnet-5-5",                       "Claude Sonnet 5.5"),
]
MODELS = [dict(zip(_FIELDS, row)) for row in _ROWS]

# Direct-API rows beyond AIRO's frozen 2026-10-01 hand table (kept separate from
# MODELS so redlines/registry.py's pinned-CSV check and AIRO's panel stay
# untouched; panel.models() includes these automatically for Rule B callers).
_DIRECT_ROWS = [
    ("muse-wonder", "muse-wonder", "Muse Wonder", "meta/muse-wonder-1.0", "Muse Wonder"),
]
DIRECT_MODELS = [dict(zip(_FIELDS, row)) for row in _DIRECT_ROWS]

AUTO_MODELS = "auto_models.json"

# Reasoning level per provider, pi's `--thinking`: the top rung, which is
# spelled differently per provider (AIRO's project lead, 2026-09-02: reasoning
# at its maximum; Anthropic's effort also governs how many tool calls the model
# makes, which is the point).
REASONING = {"anthropic": "max", "openai": "xhigh", "meta": "xhigh"}
REASONING_DEFAULT = "high"


def reasoning_for(model):
    """pi's `--thinking` for `model` (`provider/id`)."""
    return REASONING.get(model.split("/", 1)[0], REASONING_DEFAULT)


def pi_model(model):
    """A row's `model` -> pi's id for it. pi picks the API itself, so the
    Responses-API path segment is dropped; its provider for Gemini is
    `google` (a `gemini/` id is "not found": 2026-11-13, Gemini 4 Carbon sat
    out for it)."""
    model = model.replace("openai/responses/", "openai/", 1)
    return "google/" + model[len("gemini/"):] if model.startswith("gemini/") else model


def auto_models_path(snapshot_dir=None):
    """Where a box's automatic rows are: $FORECASTER_AUTO_MODELS, else
    auto_models.json beside the snapshots."""
    explicit = os.environ.get("FORECASTER_AUTO_MODELS")
    return Path(explicit) if explicit else eci._dir(snapshot_dir) / AUTO_MODELS


def load_auto(path):
    """The automatic rows at `path` ([] if there is no file), in this module's
    fields; an entry written by AIRO's autoreg spells `model` as `litellm_id`."""
    path = Path(path)
    if not path.exists():
        return []
    out = []
    for e in json.loads(path.read_text(encoding="utf-8")):
        row = {f: e.get(f) for f in _FIELDS}
        row["model"] = row["model"] or e.get("litellm_id")
        out.append(row)
    return out


def models(auto=None, snapshot_dir=None):
    """Every runnable model: the hand rows, direct-API Rule B rows, then the
    automatic ones (from `auto`, a path, or auto_models_path) that no earlier
    row already covers."""
    out = [dict(m) for m in MODELS]
    seen = {m["epoch_name"] for m in out} | {m["key"] for m in out}
    for row in DIRECT_MODELS:
        if row["epoch_name"] not in seen and row["key"] not in seen:
            out.append(dict(row))
            seen.update((row["epoch_name"], row["key"]))
    for row in load_auto(auto or auto_models_path(snapshot_dir)):
        if row["epoch_name"] not in seen and row["key"] not in seen:
            out.append({**row, "auto": True})
            seen.update((row["epoch_name"], row["key"]))
    return out


class PanelError(RuntimeError):
    """The index's top k cannot all be run."""


class MissingKeyError(PanelError):
    """One or more models selected by the ECI rule lack a required API key."""

    def __init__(self, message, missing_keys, check_result=None):
        super().__init__(message)
        self.missing_keys = list(missing_keys)
        self.check_result = check_result


def eci_weights(scores, half_life=ECI_WEIGHT_HALF_LIFE):
    """Normalized ECI-gap exponential weights: w_i = 2^(-(ECI_max - ECI_i) / H).

    Matches the validated ForecastBench Rule B backtest (half_life = 5.0).
    """
    if half_life <= 0:
        raise ValueError(f"half_life must be positive, got {half_life}")
    values = [float(s) for s in scores]
    if not values:
        return []
    e_max = max(values)
    raw = [2.0 ** (-(e_max - e) / half_life) for e in values]
    total = sum(raw)
    return [w / total for w in raw]


def weighted_mean(values, weights=None, *, eci_scores=None, half_life=ECI_WEIGHT_HALF_LIFE):
    """Weighted mean over non-None numeric values, renormalizing weights over present entries."""
    vals = list(values)
    if weights is not None:
        ws = [float(w) for w in weights]
        if len(ws) != len(vals):
            raise ValueError(f"values ({len(vals)}) and weights ({len(ws)}) must have the same length")
        pairs = [(v, w) for v, w in zip(vals, ws) if v is not None]
    elif eci_scores is not None:
        ecis = list(eci_scores)
        if len(ecis) != len(vals):
            raise ValueError(f"values ({len(vals)}) and eci_scores ({len(ecis)}) must have the same length")
        present = [(v, e) for v, e in zip(vals, ecis) if v is not None]
        if not present:
            return None
        ws = eci_weights([e for _, e in present], half_life=half_life)
        pairs = [(v, w) for (v, _), w in zip(present, ws)]
    else:
        present_vals = [v for v in vals if v is not None]
        if not present_vals:
            return None
        pairs = [(v, 1.0) for v in present_vals]
    if not pairs:
        return None
    total_w = sum(w for _, w in pairs)
    if total_w <= 0:
        raise ValueError("total weight must be positive")
    return sum(v * w for v, w in pairs) / total_w


def member_weights(members, provenance=None, *, half_life=ECI_WEIGHT_HALF_LIFE):
    """Normalized weight per member dict (in order), from stored weights or ECI scores.

    Falls back to equal weights when neither weights nor ECI scores are recorded
    (e.g. synthetic fixtures without ECI metadata).
    """
    if not members:
        return []
    prov_members = (provenance or {}).get("members") or []
    by_label = {m.get("label"): m for m in prov_members if m.get("label")}
    by_model = {m.get("model"): m for m in prov_members if m.get("model")}
    by_epoch = {m.get("epoch_name"): m for m in prov_members if m.get("epoch_name")}
    half_life = ((provenance or {}).get("weighting") or {}).get("half_life", half_life)

    def lookup(m, field):
        if m.get(field) is not None:
            return m[field]
        for key, table in (("model", by_model), ("epoch_name", by_epoch), ("label", by_label)):
            hit = table.get(m.get(key))
            if hit and hit.get(field) is not None:
                return hit[field]
        return None

    explicit = [lookup(m, "weight") for m in members]
    if all(w is not None for w in explicit):
        ws = [float(w) for w in explicit]
        total = sum(ws)
        if total > 0:
            return [w / total for w in ws]
    ecis = [lookup(m, "eci") for m in members]
    if all(e is not None for e in ecis):
        return eci_weights(ecis, half_life=half_life)
    return [1.0 / len(members)] * len(members)


def aggregate(values, weights=None, *, eci_scores=None, half_life=ECI_WEIGHT_HALF_LIFE, method="eci_weighted_mean"):
    """Aggregate member forecasts using Rule B ECI-weighted mean (default) or median."""
    if method == "median":
        present = [v for v in values if v is not None]
        return statistics.median(present) if present else None
    if method == "eci_weighted_mean":
        return weighted_mean(values, weights=weights, eci_scores=eci_scores, half_life=half_life)
    raise ValueError(f"unknown aggregation method {method!r}")


def _record_lab(record, row=None):
    """Canonical lab for an index record (with row fallback for rank-format snapshots)."""
    return (keys.canonical_lab(record.get("organization"),
                               model=row["model"] if row else None,
                               family=row.get("family") if row else None,
                               model_name=record["model"])
            or (row.get("family") if row else None)
            or record["model"])


GATED_MODEL_ACCESSIBILITY = frozenset({
    "limited access",
    "unreleased",
    "hosted access (no api)",
})


def is_gated_model(record):
    """Return True iff Epoch marks `record` as gated / non-public-API.

    Matches Epoch's `Model accessibility` values that lack general API access
    ('Limited access', 'Unreleased', 'Hosted access (no API)'). Returns False
    for 'API access', 'Open weights (...)', 'Unknown', or missing/blank fields
    so GA, open-weights, and unspecified models still fail loudly if unrunnable.
    """
    raw = (record.get("model_accessibility") or "").strip().lower()
    if not raw:
        return False
    if raw in GATED_MODEL_ACCESSIBILITY:
        return True
    return raw.startswith(("limited access", "unreleased", "hosted access")) or "(no api)" in raw


def rule_b_roster_with_skipped(ranked, k=PANEL_K, table=None, *, skip_gated_unrunnable=True):
    """Resolve the Rule B top-k roster (<=1 model per lab) and any skipped gated models.

    When `skip_gated_unrunnable` is True (default), a model marked gated in
    Epoch's `Model accessibility` column (e.g. 'Limited access', 'Unreleased',
    'Hosted access (no API)') that has no runnable direct-API row in `table` is
    skipped so the lab's next ECI-ranked model takes its seat. If a gated model
    IS runnable in `table` (e.g. once access is enabled on our key and autoreg
    registers it), it is seated normally. Generally available ('API access'),
    open-weights, or unspecified models are never skipped even if absent from
    `table`.

    Returns `(chosen, skipped_gated)`:
      - `chosen`: `[(record, lab), ...]` best first, tie-broken by Epoch's rank
        order, up to `k` distinct labs.
      - `skipped_gated`: structured dicts describing each gated model skipped
        before its lab's seat was filled (and before `k` seats were filled).
    """
    by_epoch = {m["epoch_name"]: m for m in (table or ())}
    chosen, skipped_gated, seen_labs = [], [], set()
    for r in ranked:
        row = by_epoch.get(r["model"])
        lab = _record_lab(r, row)
        if lab in seen_labs:
            continue
        route = row["model"] if row else None
        is_runnable = row is not None and keys.route_provider(route) != "openrouter"
        if skip_gated_unrunnable and not is_runnable and is_gated_model(r):
            acc = r.get("model_accessibility") or "gated"
            skipped_gated.append({
                "model": r["model"],
                "lab": lab,
                "organization": r.get("organization"),
                "eci": r["eci"],
                "rank": r["rank"],
                "model_accessibility": acc,
                "reason": "gated_unavailable",
                "replaced_by": None,
                "message": (
                    f"skipped gated model {r['model']} (lab {lab}, ECI {r['eci']:.2f}, "
                    f"accessibility={acc!r}): not runnable on configured key; moving to next ECI model"
                ),
            })
            continue
        chosen.append((r, lab))
        seen_labs.add(lab)
        if len(chosen) == k:
            break
    seated_by_lab = {lab: r["model"] for r, lab in chosen}
    for item in skipped_gated:
        replacement = seated_by_lab.get(item["lab"])
        item["replaced_by"] = replacement
        if replacement:
            item["message"] = (
                f"skipped gated model {item['model']} (lab {item['lab']}, ECI {item['eci']:.2f}, "
                f"accessibility={item['model_accessibility']!r}): not runnable on configured key; "
                f"seated {replacement} instead"
            )
    return chosen, skipped_gated


def rule_b_roster(ranked, k=PANEL_K, table=None, *, skip_gated_unrunnable=True):
    """Ideal Rule B top-k roster directly from the ECI ranking (<=1 model per lab).

    Returns [(record, lab), ...] best first, tie-broken by Epoch's rank order
    (which is alphabetical by model name on equal ECI in published snapshots).
    When `skip_gated_unrunnable` is True (default), models marked gated in
    Epoch's `Model accessibility` column (e.g. 'Limited access', 'Unreleased',
    'Hosted access (no API)') that are not runnable in `table` are skipped so
    that lab's next ECI model takes the seat.
    """
    chosen, _ = rule_b_roster_with_skipped(
        ranked, k=k, table=table, skip_gated_unrunnable=skip_gated_unrunnable,
    )
    return chosen


def format_missing_keys(missing_keys, snapshot_name=None):
    """Human- and log-friendly summary naming each missing model, lab, ECI, and env var(s)."""
    header = f"missing API key(s) for ECI ensemble ({snapshot_name})" if snapshot_name else "missing API key(s) for ECI ensemble"
    parts = [item["message"] for item in missing_keys]
    return f"{header}: " + "; ".join(parts)


def notify_missing_keys(deployment, missing_keys, snapshot_name=None):
    """Send a structured alert via fri_forecaster.alert when ensemble keys are missing."""
    if not deployment or not missing_keys:
        return 0
    body = format_missing_keys(missing_keys, snapshot_name)
    return alert.send(deployment, "missing API key for ensemble", body, severity="page")


def validate_ensemble_keys(ranked, table, k=PANEL_K, snapshot_name="the snapshot", *,
                           rule=DEFAULT_RULE, half_life=ECI_WEIGHT_HALF_LIFE,
                           held=None, env=None):
    """Preflight direct-lab key validation for the ECI-selected ensemble.

    Direct lab APIs only: never recommends or falls back to OpenRouter.

    Returns a structured dict:
      ok                  True iff every selected model has a required direct API key held
      rule, k, half_life, snapshot
      roster              selected models with seat, lab, eci, weight, route, env_vars, has_key
      missing_keys        structured dicts for each model lacking a required direct key
      unrunnable_with_key models whose key IS held but lack a runnable row in table
    """
    if rule not in (RULE_LAB, RULE_FAMILY):
        raise ValueError(f"unknown panel rule {rule!r}")
    by_epoch = {m["epoch_name"]: m for m in table}
    skipped_gated = []
    if rule == RULE_LAB:
        ideal, skipped_gated = rule_b_roster_with_skipped(ranked, k, table=table)
        weights = eci_weights([r["eci"] for r, _ in ideal], half_life=half_life)
        pairs = [(by_epoch.get(r["model"]), r, lab, w) for (r, lab), w in zip(ideal, weights)]
    else:
        chosen, _ = select(ranked, table, k, snapshot_name, rule=RULE_FAMILY)
        eq = [1.0 / len(chosen)] * len(chosen) if chosen else []
        pairs = [(m, r, _record_lab(r, m), w) for (m, r), w in zip(chosen, eq)]

    roster, missing_keys, unrunnable_with_key = [], [], []
    for seat, (row, r, lab, weight) in enumerate(pairs, 1):
        route = row["model"] if row else None
        env_vars, routing = keys.required_env_vars(
            r.get("organization"), model=route, lab=lab, model_name=r["model"],
        )
        has_key = routing != "disallowed_openrouter" and keys.has_any_key(env_vars, env=env, held=held)
        entry = {
            "seat": seat,
            "model": r["model"],
            "lab": lab,
            "organization": r.get("organization"),
            "eci": r["eci"],
            "rank": r["rank"],
            "weight": round(weight, 6),
            "model_accessibility": r.get("model_accessibility"),
            "runnable": row is not None and routing != "disallowed_openrouter",
            "route": route,
            "env_var": env_vars[0] if env_vars else None,
            "env_vars": env_vars,
            "routing": routing,
            "has_key": has_key,
        }
        roster.append(entry)
        if not has_key:
            if routing == "disallowed_openrouter":
                detail = "OpenRouter routing is disallowed; configure a direct lab API route and key"
            elif env_vars:
                detail = f"need {' or '.join(env_vars)}"
            else:
                detail = f"no direct API key mapping for lab {lab}"
            missing_keys.append({
                **entry,
                "message": f"{r['model']} (seat #{seat}, lab {lab}, ECI {r['eci']:.2f}; {detail})",
            })
        elif row is None:
            unrunnable_with_key.append({
                **entry,
                "message": (f"{r['model']} (seat #{seat}, lab {lab}, ECI {r['eci']:.2f}) has key "
                            f"{' / '.join(env_vars)} set but no runnable row in fri_forecaster/panel.py "
                            f"or auto_models.json"),
            })
    return {
        "ok": not missing_keys,
        "rule": rule,
        "k": k,
        "half_life": half_life,
        "snapshot": snapshot_name,
        "roster": roster,
        "missing_keys": missing_keys,
        "unrunnable_with_key": unrunnable_with_key,
        "skipped_gated": skipped_gated,
    }


# NO FALLBACK (2026-11-13). The ensemble is the top k by ECI of the models
# this installation holds an API key for. A model in it that cannot be run
# fails the run: no other model takes its seat. A model whose lab's key is
# not held is not in it at all, until there is a key. select() still seats
# the next runnable model either way, because a past run's panel is
# re-derived from its snapshot with the same rule; a NEW run must call
# require(), which refuses the panel when it is not that ensemble.
#
# THE ONE EXCEPTION is a call the provider's safety system refused: the seat
# then goes to the same lab's next runnable model (refusal_alternates), and the
# run records the substitution. A bad key, a timeout, a missing row, or an
# answer that fails validation still fails the run.
def unseated(ranked, table, k=PANEL_K, snapshot_name="the snapshot", held=None, rule=RULE_FAMILY):
    """Why a new run may not use select()'s panel. -> (problems, omitted):
    `problems` are the models above the cut that cannot be run though their
    lab's key is held (and a short panel for RULE_FAMILY, or zero keyed labs
    for RULE_LAB); `omitted`, the ones left out for want of a key.
    `held(provider)` defaults to keys.held."""
    held = held or keys.held
    if rule == RULE_LAB:
        check = validate_ensemble_keys(ranked, table, k, snapshot_name, rule=RULE_LAB, held=held)
        problems = [item["message"] for item in check["unrunnable_with_key"]]
        omitted = [item["message"] for item in check["missing_keys"]]
        keyed_runnable = [e for e in check["roster"] if e["has_key"] and e["runnable"]]
        if not keyed_runnable:
            problems.append(f"no keyed runnable models in the top {k} of {snapshot_name}; the panel is empty")
        elif len(check["roster"]) < k:
            problems.append(f"only {len(check['roster'])} distinct labs in {snapshot_name}; the panel is short")
        return problems, omitted
    chosen, warnings = select(ranked, table, k, snapshot_name, rule=rule)
    problems = [w for w in warnings if "panel is short" in w]
    omitted = []
    if chosen:
        cut, rows = chosen[-1][1], {m["epoch_name"] for m in table}
        for r in ranked:
            if r["model"] in rows or (r["eci"], -r["rank"]) <= (cut["eci"], -cut["rank"]):
                continue
            provider = keys.provider_of(r.get("organization"))
            if provider and held(provider):
                problems.append(f"{r['model']} is in the top {k} of {snapshot_name} and cannot be run, though "
                                f"{keys.KEY_FOR[provider]} is set (no row in fri_forecaster/panel.py, and no "
                                f"automatic one -- the autoreg log line says why)")
            else:
                omitted.append(f"{r['model']} is left out of the ensemble: no API key for its lab "
                               f"({keys.KEY_FOR.get(provider) or r.get('organization') or 'unknown'})")
    return problems, omitted


def require(ranked, table, k=PANEL_K, snapshot_name="the snapshot", held=None, rule=RULE_FAMILY):
    """Refuse a panel that is not the ensemble: raise PanelError. -> the
    notes on models left out for want of a key."""
    problems, omitted = unseated(ranked, table, k, snapshot_name, held, rule=rule)
    if problems:
        raise PanelError("the ensemble cannot be seated, and no other model stands in: " + "; ".join(problems))
    return omitted


def select(ranked, table, k=PANEL_K, snapshot_name="the snapshot", stale=None, rule=RULE_FAMILY):
    """THE RULE. `ranked` is the index best first (eci.ranked); `table` the
    runnable rows, each with at least `epoch_name` and `family` (a dashboard
    may pass its own rows, with its own extra columns, and gets them back).
    `rule` is RULE_FAMILY (legacy AIRO one-seat-per-family) or RULE_LAB
    (Rule B: one seat per canonical developer lab).
    -> (members, warnings): members are (row, index record) pairs, best
    first; `stale` is a staleness warning to lead with, if any."""
    if rule not in (RULE_FAMILY, RULE_LAB):
        raise ValueError(f"unknown panel rule {rule!r}")
    by_epoch = {m["epoch_name"]: m for m in table}
    chosen, unrunnable, skipped_gated, passed, warnings = [], [], [], [], []
    if stale:
        warnings.append(stale)
    seated = {}
    for r in ranked:
        m = by_epoch.get(r["model"])
        if m is None:
            if rule == RULE_LAB:
                lab = _record_lab(r)
                if lab not in seated:
                    if is_gated_model(r):
                        skipped_gated.append((r, lab))
                    else:
                        unrunnable.append(r)
            else:
                unrunnable.append(r)
            continue
        bucket = _record_lab(r, m) if rule == RULE_LAB else m["family"]
        if bucket in seated:
            passed.append((m, r, seated[bucket], bucket))
            continue
        chosen.append((m, r))
        seated[bucket] = m
        if len(chosen) == k:
            break
    bucket_kind = "lab" if rule == RULE_LAB else "family"
    for r, lab in skipped_gated:
        acc = r.get("model_accessibility") or "gated"
        holder = seated.get(lab)
        if holder is not None:
            warnings.append(
                f"skipped gated model {r['model']} (lab {lab}, ECI {r['eci']:.2f}, "
                f"accessibility={acc!r}): not runnable on configured key; seated {holder['epoch_name']} instead"
            )
        else:
            warnings.append(
                f"skipped gated model {r['model']} (lab {lab}, ECI {r['eci']:.2f}, "
                f"accessibility={acc!r}): not runnable on configured key; moving to next ECI model"
            )
    for m, r, holder, bucket in passed:
        warnings.append(f"passed over {r['model']} ({r['eci']:g}): its {bucket_kind} "
                        f"({bucket}) already holds a seat through {holder['epoch_name']}; "
                        f"the next runnable model took the seat")
    if len(chosen) < k:
        warnings.append(f"only {len(chosen)} of the top {k} in {snapshot_name} are models the "
                        f"registry can run; the panel is short")
    if chosen:
        cut = chosen[-1][1]
        above = [r["model"] for r in unrunnable if (r["eci"], -r["rank"]) > (cut["eci"], -cut["rank"])]
        if above:
            warnings.append(f"the index ranks {', '.join(above)} above the panel's cut but the "
                            f"registry cannot run them (no row in fri_forecaster/panel.py, and no "
                            f"automatic one -- the autoreg log line says why); "
                            f"skipped, the next runnable model took the seat")
        chosen_names = {m["epoch_name"] for m, _ in chosen}
        if rule == RULE_LAB:
            tied = [r["model"] for r in ranked if r["eci"] == cut["eci"]
                    and r["model"] not in chosen_names
                    and _record_lab(r, by_epoch.get(r["model"])) not in seated
                    and not (is_gated_model(r) and r["model"] not in by_epoch)]
        else:
            tied = [r["model"] for r in ranked if r["eci"] == cut["eci"]
                    and r["model"] not in chosen_names]
        if tied:
            warnings.append(f"tie at the cut: {cut['model']} ({cut['eci']:g}) is in the panel "
                            f"and {', '.join(tied)} ({cut['eci']:g}) out, on Epoch's rank order")
    return chosen, warnings


def refusal_alternates(members, ranked, table, *, limit=MAX_REFUSAL_ALTERNATES):
    """Who answers for each member if its provider refuses the call.

    For every member (a dict with `model`, `epoch_name` and `lab`), its own
    lab's next `limit` models below it in `ranked`, best first, that `table`
    can run through a direct lab API. Models with no row (gated or not) are
    passed over, and no lab ever holds two seats.
    -> {member["model"]: [row fields + pi_model, reasoning, eci, rank,
    organization, lab]}; no `weight`, so member_weights() derives the panel's
    weights again from ECI once a substitute is seated."""
    by_epoch = {m["epoch_name"]: m for m in table}
    order = {r["model"]: i for i, r in enumerate(ranked)}
    out = {}
    for member in members:
        found = []
        start = order.get(member.get("epoch_name"))
        for r in ranked[start + 1:] if start is not None else ():
            row = by_epoch.get(r["model"])
            if row is None or keys.route_provider(row["model"]) == "openrouter" or _record_lab(r, row) != member["lab"]:
                continue
            found.append({**row, "pi_model": pi_model(row["model"]), "reasoning": reasoning_for(row["model"]),
                          "eci": r["eci"], "rank": r["rank"], "organization": r.get("organization"),
                          "lab": member["lab"]})
            if len(found) == limit:
                break
        out[member["model"]] = found
    return out


def substitution(refused, seated, refusals):
    """The record of one seat that changed hands. `refusals` has one entry per
    model the provider refused on the way: {model, replies, categories}."""
    fields = ("label", "model", "lab", "eci", "rank")
    return {"reason": PROVIDER_REFUSAL,
            "refused": {f: refused.get(f) for f in fields},
            "seated": {f: seated.get(f) for f in fields},
            "refusals": list(refusals)}


def substitute_label(seated, refused):
    """How a reader sees a seat that changed hands: "Opus 5.5 (for Opus 5.6)"."""
    return f"{seated.get('label') or seated['model']} (for {refused.get('label') or refused['model']})"


def panel(k=PANEL_K, snapshot=None, snapshot_dir=None, auto=None, warn=True, require_today=False,
          *, rule=DEFAULT_RULE, half_life=ECI_WEIGHT_HALF_LIFE, require_keys=None,
          require_all_keys=False, held=None, env=None, alert_deployment=None,
          refresh=False, freshness_ttl_sec=None, fail_open=True, lock_path=None):
    """The default panel (Rule B: top k by Epoch ECI, <=1 model per lab,
    ECI-weighted with half-life H=5).

    On live runs (`enforce_keys`), validates direct lab API keys for the ideal
    Rule B top-k roster and emits a warning + `fri_forecaster.alert` page for
    every missing key. When 1+ top-k labs lack a key (and `require_all_keys`
    is False), runs on the available keyed labs from the top-k roster (never
    backfilling with a 5th lab) with renormalized H=5 ECI weights summing to
    1.0. Raises MissingKeyError if 0 keyed labs remain (or if
    `require_all_keys=True` and any key is missing), and raises PanelError if
    a keyed top-k model is unrunnable.

    When `refresh=True` and no explicit historical `snapshot` is passed,
    ensures the shared ECI snapshot is fresh via `fri_forecaster.panel_refresh.ensure_fresh`
    before reading the snapshot.

    -> (members, provenance). Each member carries `pi_model`, `reasoning`,
    `eci`, `rank`, `organization`, `lab`, and `weight`; `provenance` records
    the rule, weighting parameters, snapshot, member weights, warnings,
    any `missing_keys`, and `refusal_alternates`: who answers for a member
    whose provider refuses the call, for a runner that seats one (RSI).
    """
    freshness_info = None
    if refresh and snapshot is None:
        from . import panel_refresh
        freshness_info = panel_refresh.ensure_fresh(
            snapshot_dir=snapshot_dir,
            lock_path=lock_path,
            k=k,
            rule=rule,
            half_life=half_life,
            auto_path=auto,
            max_age_sec=freshness_ttl_sec,
            fail_open=fail_open,
            held=held,
            env=env,
        )
    day, path = snapshot or eci.latest(snapshot_dir)
    if require_today:
        today = datetime.now(timezone.utc).date()
        if day != today:
            raise PanelError(f"New forecasts require the {today} UTC ECI snapshot; found {path.name}. "
                             "Refresh the snapshot and automatic model rows before running.")
    stale = None if snapshot else eci.stale_message(snapshot_dir=snapshot_dir)
    ranked, table = eci.ranked(path), models(auto, snapshot_dir)
    key_check = validate_ensemble_keys(
        ranked, table, k, Path(path).name, rule=rule, half_life=half_life,
        held=held, env=env,
    )
    enforce_keys = bool(require_today) if require_keys is None else bool(require_keys)
    if rule == RULE_LAB and not snapshot and enforce_keys:
        warnings = [stale] if stale else []
        for item in key_check.get("skipped_gated") or ():
            warnings.append(item["message"])
        if key_check["missing_keys"]:
            for item in key_check["missing_keys"]:
                warnings.append(f"missing API key: {item['message']}")
            if alert_deployment:
                notify_missing_keys(alert_deployment, key_check["missing_keys"], Path(path).name)
            if require_all_keys:
                raise MissingKeyError(
                    format_missing_keys(key_check["missing_keys"], Path(path).name),
                    key_check["missing_keys"],
                    key_check,
                )
        if key_check["unrunnable_with_key"]:
            problems = [item["message"] for item in key_check["unrunnable_with_key"]]
            raise PanelError("the ensemble cannot be seated, and no other model stands in: "
                             + "; ".join(problems))
        by_epoch = {m["epoch_name"]: m for m in table}
        by_name = {r["model"]: r for r in ranked}
        # Seat ONLY keyed runnable models from the ideal Rule B top-k roster
        # (never backfill an unkeyed top-k seat with a 5th unranked lab).
        chosen = [
            (by_epoch[entry["model"]], by_name[entry["model"]])
            for entry in key_check["roster"]
            if entry["has_key"] and entry["runnable"] and entry["model"] in by_epoch
        ]
        if not chosen:
            if key_check["missing_keys"]:
                raise MissingKeyError(
                    format_missing_keys(key_check["missing_keys"], Path(path).name),
                    key_check["missing_keys"],
                    key_check,
                )
            raise PanelError(f"only 0 of the top {k} in {Path(path).name} are models the "
                             f"registry can run; the panel is empty")
        if len(key_check["roster"]) < k:
            raise PanelError(f"only {len(key_check['roster'])} of the top {k} in {Path(path).name} "
                             f"are distinct labs; the panel is short")
        if key_check["missing_keys"]:
            omitted_names = ", ".join(item["model"] for item in key_check["missing_keys"])
            warnings.append(
                f"running Rule B on {len(chosen)} of {k} keyed labs with renormalized "
                f"H={half_life:g} ECI weights (omitted unkeyed: {omitted_names})"
            )
    else:
        chosen, warnings = select(ranked, table, k, Path(path).name, stale, rule=rule)
        if not snapshot:
            if enforce_keys:
                if key_check["missing_keys"]:
                    if alert_deployment:
                        notify_missing_keys(alert_deployment, key_check["missing_keys"], Path(path).name)
                    raise MissingKeyError(
                        format_missing_keys(key_check["missing_keys"], Path(path).name),
                        key_check["missing_keys"],
                        key_check,
                    )
                warnings = warnings + require(ranked, table, k, Path(path).name, held=held, rule=rule)
            else:
                for item in key_check["missing_keys"]:
                    warnings.append(f"missing API key: {item['message']}")
                if rule == RULE_FAMILY:
                    warnings = warnings + require(ranked, table, k, Path(path).name, held=held, rule=rule)
                else:
                    for item in key_check["unrunnable_with_key"]:
                        warnings.append(f"unrunnable model with key held: {item['message']}")
    if freshness_info and freshness_info.get("warning"):
        warnings = [freshness_info["warning"], *warnings]
    if warn:
        for w in warnings:
            print(f"WARN: {w}", file=sys.stderr)
    weights = (eci_weights([r["eci"] for _, r in chosen], half_life=half_life)
               if rule == RULE_LAB else ([1.0 / len(chosen)] * len(chosen) if chosen else []))
    members = [{**m, "pi_model": pi_model(m["model"]), "reasoning": reasoning_for(m["model"]),
                "eci": r["eci"], "rank": r["rank"], "organization": r.get("organization"),
                "lab": _record_lab(r, m), "weight": w}
               for (m, r), w in zip(chosen, weights)]
    provenance = {
        "set": PANEL_SET_RULE_B if rule == RULE_LAB else PANEL_SET,
        "rule": rule,
        "k": k,
        "snapshot": day.isoformat(),
        "age_days": eci.age_days(snapshot_dir=snapshot_dir) if not snapshot else None,
        "members": [{"label": m["label"], "model": m["model"], "epoch_name": m["epoch_name"],
                     "lab": m["lab"], "eci": m["eci"], "rank": m["rank"],
                     "weight": round(m["weight"], 6)} for m in members],
        "warnings": warnings,
        "missing_keys": key_check["missing_keys"],
        "skipped_gated": key_check.get("skipped_gated") or [],
    }
    if rule == RULE_LAB:
        provenance["weighting"] = {"method": "eci_gap_exp", "half_life": half_life}
        provenance["refusal_alternates"] = refusal_alternates(members, ranked, table)
    if freshness_info is not None:
        provenance["freshness"] = {
            "status": freshness_info.get("status"),
            "refreshed": bool(freshness_info.get("refreshed")),
            "changed": bool(freshness_info.get("changed")),
            "not_modified": bool(freshness_info.get("not_modified")),
            "checked_at": freshness_info.get("checked_at"),
            "age_sec": freshness_info.get("age_sec"),
        }
    return members, provenance


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m fri_forecaster.panel",
                                 description="Resolve the ECI model panel (Rule B by default) or validate API keys.")
    ap.add_argument("--dir", dest="snapshot_dir", help="ECI snapshot directory")
    ap.add_argument("--rule", choices=(RULE_LAB, RULE_FAMILY), default=DEFAULT_RULE,
                    help="selection rule (default: one_per_lab / Rule B)")
    ap.add_argument("--half-life", type=float, default=ECI_WEIGHT_HALF_LIFE,
                    help="ECI-gap weight half-life H (default: 5.0)")
    ap.add_argument("--check-keys", action="store_true",
                    help="validate API keys for the ECI-selected ensemble, print JSON, and exit 1 if any key is missing")
    ap.add_argument("--json", action="store_true", help="print full members and provenance as JSON")
    ap.add_argument("--allow-missing-keys", action="store_true",
                    help="do not fail when no keys are held (inspection mode; still warns)")
    ap.add_argument("--require-all-keys", action="store_true",
                    help="fail unless every top-k Rule B lab has its direct API key (no keyed-subset degradation)")
    ap.add_argument("--no-require-today", action="store_true",
                    help="allow a snapshot older than today UTC")
    ap.add_argument("--refresh", action="store_true",
                    help="check ECI snapshot freshness before resolving the panel")
    ap.add_argument("--freshness-ttl", type=float, default=None,
                    help="freshness TTL in seconds when --refresh is set (default: $FORECASTER_ECI_FRESHNESS_TTL_SEC or 300)")
    ap.add_argument("--alert-deployment", help="send a fri_forecaster.alert page under this deployment if keys are missing")
    ap.add_argument("k", nargs="?", type=int, default=PANEL_K, help="panel size (default: 4)")
    args = ap.parse_args(argv)

    if args.check_keys:
        try:
            day, path = eci.latest(args.snapshot_dir)
            if not args.no_require_today:
                today = datetime.now(timezone.utc).date()
                if day != today:
                    raise PanelError(f"New forecasts require the {today} UTC ECI snapshot; found {path.name}.")
            ranked, table = eci.ranked(path), models(snapshot_dir=args.snapshot_dir)
            check = validate_ensemble_keys(ranked, table, args.k, path.name,
                                           rule=args.rule, half_life=args.half_life)
        except (FileNotFoundError, PanelError) as e:
            print(f"FATAL: {e}", file=sys.stderr)
            return 1
        if check["missing_keys"] and args.alert_deployment:
            notify_missing_keys(args.alert_deployment, check["missing_keys"], path.name)
        print(json.dumps(check, indent=2))
        return 0 if check["ok"] else 1

    try:
        members, provenance = panel(
            args.k,
            snapshot_dir=args.snapshot_dir,
            require_today=not args.no_require_today,
            rule=args.rule,
            half_life=args.half_life,
            require_keys=not args.allow_missing_keys,
            require_all_keys=args.require_all_keys,
            alert_deployment=args.alert_deployment,
            refresh=args.refresh,
            freshness_ttl_sec=args.freshness_ttl,
        )
    except (FileNotFoundError, PanelError) as e:
        print(f"FATAL: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"members": members, "provenance": provenance}, indent=2))
        return 0
    for m in members:
        print(m["epoch_name"], m["pi_model"], m["organization"] or m["lab"] or "", sep="\t")
    return 0


if __name__ == "__main__":
    sys.exit(main())
