"""fri_forecaster.autoreg -- automatically register and probe newly ranked Rule B models.

Shared across AIRO, RSI, EEAI, ForecastBench, and `dashboard-probe` so no
dashboard owns a special panel-registration script.

Walks the newest Epoch ECI snapshot under Rule B (top k, <=1 model per lab)
and for each model in the ideal roster that lacks a runnable row in
`fri_forecaster.panel.MODELS` / `DIRECT_MODELS` or `auto_models.json`:

  1. finds the provider from Epoch's `Organization` column and lists that
     provider's models with the direct lab key in `$FORECASTER_ENV_FILE`;
  2. matches Epoch's display name to exactly one API id (same letters and
     digits, allowing only a trailing date, "preview", "latest", or initial
     "-1.0");
  3. probes it with one short call through `fri_forecaster.harness.run` (pi)
     asking for a single cell submission;
  4. writes the row to `auto_models.json` beside the ECI snapshots (carrying
     both `model` and `litellm_id`, plus a CVD-safe chart color for AIRO).

    python3 -m fri_forecaster.autoreg [--dir DIR]            # resolve and record
    python3 -m fri_forecaster.autoreg [--dir DIR] --dry-run  # match only; no probe, no write
    python3 -m fri_forecaster.autoreg [--dir DIR] --check    # probe today's index in a temp dir
"""
import argparse
from datetime import date
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import urllib.request

from . import eci, keys, panel

# Epoch `Organization` (lowercased, matched as a substring) -> how to list the
# provider's models and how the registry spells one's id. OpenAI's ids name
# the Responses API (`openai/responses/...`; panel.pi_model drops the segment).
PROVIDERS = [
    ("anthropic", {"key": "ANTHROPIC_API_KEY", "route": "anthropic/{id}",
                   "url": "https://api.anthropic.com/v1/models?limit=1000",
                   "headers": lambda k: {"x-api-key": k, "anthropic-version": "2023-06-01"}}),
    ("openai", {"key": "OPENAI_API_KEY", "route": "openai/responses/{id}",
                "url": "https://api.openai.com/v1/models",
                "headers": lambda k: {"Authorization": f"Bearer {k}"}}),
    ("google", {"key": "GEMINI_API_KEY", "route": "gemini/{id}",
                "url": "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000",
                "headers": lambda k: {"x-goog-api-key": k}}),
    ("xai", {"key": "XAI_API_KEY", "route": "xai/{id}",
             "url": "https://api.x.ai/v1/models",
             "headers": lambda k: {"Authorization": f"Bearer {k}"}}),
    ("meta", {"key": "META_API_KEY", "route": "meta/{id}",
              "url": "https://api.meta.ai/v1/models",
              "headers": lambda k: {"Authorization": f"Bearer {k}"}}),
]

# Spares for automatic rows, each inside the light surface's lightness band,
# above the chroma floor and at 3:1 against it (the dataviz validator,
# 2026-10-07), and none a hue the hand-typed panel colors already hold.
SPARE_COLORS = ["#c0399b", "#5f8f1f", "#b3261e", "#2d8a4e", "#e05a6f", "#5c4ab0",
                "#9c6b00", "#d14f8c"]
RETIRED_COLOR = "#a3a9b1"

_SUFFIX = re.compile(r"(?:preview|latest|\d{4,8})*")


class Skipped(str):
    """Why a model has no row: the sentence for the log, and a short `code`
    (one of REASONS) that a public summary can carry in its place."""

    def __new__(cls, code, text):
        self = super().__new__(cls, text)
        self.code = code
        return self


# The last is check()'s alone: resolve() passes such a model over without a word.
REASONS = ("no_provider", "list_failed", "no_match", "id_taken", "probe_failed", "family_seated")


def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _near_match(name_norm, api_id):
    nid = norm(api_id)
    if not nid.startswith(name_norm):
        return False
    rest = nid[len(name_norm):]
    if _SUFFIX.fullmatch(rest):
        return True
    # Initial 1.0 release (e.g. "Muse Wonder" -> "muse-wonder-1.0") when Epoch's
    # display name carries no version number of its own.
    return (not any(ch.isdigit() for ch in name_norm)
            and bool(re.search(r"-1\.0(?:-(?:preview|latest|\d{4,8}))*$", api_id.lower()))
            and rest.startswith("10")
            and bool(_SUFFIX.fullmatch(rest[2:])))


def match_id(name, ids):
    """The one API id in `ids` that spells Epoch's `name`, or None. Exact
    (letters and digits) first; else ids that add only a date, "preview" or
    "latest" (or an initial `-1.0` version when `name` has no digits), shortest
    first. Two equally good candidates are no match."""
    n = norm(name)
    exact = [i for i in ids if norm(i) == n]
    if exact:
        return exact[0] if len(exact) == 1 else None
    near = sorted((i for i in ids if _near_match(n, i)), key=lambda i: (len(i), i))
    if not near or (len(near) > 1 and len(near[0]) == len(near[1])):
        return None
    return near[0]


def label_for(name):
    return name[len("Claude "):] if name.startswith("Claude ") else name


def family_for(name):
    """The name without its version numbers: 'GPT-6.1 Sol' -> 'gpt-sol',
    'Claude Opus 5.5' -> 'claude-opus', 'DeepSeek-V3' -> 'deepseek'."""
    words = (re.sub(r"[^a-z0-9]", "", w) for w in re.split(r"[\s\-]+", name.lower())
             if not re.fullmatch(r"v?\d+(?:\.\d+)*", w))
    return "-".join(w for w in words if w)


def provider_for(organization):
    org = (organization or "").lower()
    return next(((name, p) for name, p in PROVIDERS if name in org), (None, None))


def list_models(provider):
    """The provider's model ids, with the key from the env (fri_forecaster.keys.load_keys)."""
    key = os.environ.get(provider["key"])
    if not key:
        raise RuntimeError(f"{provider['key']} is not set")
    req = urllib.request.Request(provider["url"], headers=provider["headers"](key))
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    items = data.get("data") or data.get("models") or []
    return [(m.get("id") or m.get("name") or "").removeprefix("models/") for m in items]


# ── color: OKLab distance, normal and simulated protan/deutan vision ───────
# Machado, Oliveira & Fernandes (2009), severity 1.0, applied in linear sRGB.
_CVD = {
    "protan": ((0.152286, 1.052583, -0.204868), (0.114503, 0.786281, 0.099216),
               (-0.003882, -0.048116, 1.051998)),
    "deutan": ((0.367322, 0.860646, -0.227968), (0.280085, 0.672501, 0.047413),
               (-0.011820, 0.042940, 0.968881)),
}


def _linear(hex_):
    c = [int(hex_[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    return [x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in c]


def _oklab(rgb):
    r, g, b = rgb
    l = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    m = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    s = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    return (0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s,
            1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s,
            0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s)


def _seen(hex_, vision):
    rgb = _linear(hex_)
    if vision in _CVD:
        rgb = [min(1.0, max(0.0, sum(k * x for k, x in zip(row, rgb)))) for row in _CVD[vision]]
    return _oklab(rgb)


def separation(a, b):
    """The smallest OKLab distance (x100) between two colors under normal,
    protan and deutan vision -- the validator's ΔE, worst case."""
    return min(100 * sum((x - y) ** 2 for x, y in zip(_seen(a, v), _seen(b, v))) ** 0.5
               for v in ("normal", "protan", "deutan"))


def pick_color(neighbours, taken=()):
    """The spare farthest from every color in `neighbours` (the panel it
    joins, and the retired gray); spares another automatic row holds are
    used only when none is left."""
    pool = [c for c in SPARE_COLORS if c not in set(taken)] or SPARE_COLORS
    return max(pool, key=lambda c: (min((separation(c, n) for n in neighbours), default=100),
                                    -SPARE_COLORS.index(c)))


# ── the probe ───────────────────────────────────────────────────────────────
PROBE_TOOL = {"name": "submit_forecast", "description": "Submit the answer.",
              "parameters": {"type": "object", "required": ["forecasts"], "properties": {"forecasts": {
                  "type": "array", "items": {"type": "object", "required": ["question_id", "horizon"],
                                             "properties": {"question_id": {"type": "string"},
                                                            "horizon": {"type": "string"}}}}}}}
PROBE_PROMPT = 'Call submit_forecast with forecasts=[{"question_id": "ping", "horizon": "0"}].'
PROBE_TIMEOUT = 600


def _probe_call(model_id, prompt, tools, final_tool, *, max_iters=2, usage=None,
                allowed_keys=None, timeout=PROBE_TIMEOUT, run=None):
    if run is None:
        from . import harness
        run = harness.run
    cells = final_tool["parameters"]["properties"]["forecasts"]["items"]
    base = (os.environ.get("FORECASTER_PROBE_DIR")
            or os.environ.get("REDLINES_PI_DIR")
            or os.path.join(tempfile.gettempdir(), "forecaster-probe"))
    workdir = os.path.join(base, f"{model_id.replace('/', '_')}-{time.time_ns()}")
    cwd = os.environ.get("REDLINES_PI_CWD") or os.path.join(tempfile.gettempdir(), "w")
    os.makedirs(cwd, exist_ok=True)
    thinking = panel.reasoning_for(model_id) or "off"
    res = run(
        model=panel.pi_model(model_id),
        system="",
        prompt=prompt,
        workdir=workdir,
        cwd=cwd,
        cell_schema=cells,
        key_fields=["question_id", "horizon"],
        allowed_keys=list(allowed_keys or []),
        tool_descriptions={final_tool["name"]: final_tool.get("description", "")},
        tool_parameters={final_tool["name"]: final_tool["parameters"]},
        research_tools=(),
        cells_tool=False,
        thinking=thinking,
        timeout=timeout,
        env={"PI_CODING_AGENT_DIR": os.environ.get("PI_CODING_AGENT_DIR") or os.path.join(base, "agent")},
        min_research=0,
        floor_counts="returned",
        coverage=None,
        withhold_final=True,
        warn_missing_keys=False,
        max_turns=max_iters,
    )
    if usage is not None:
        usage["reasoning_effort"] = thinking
    if not res.get("answer"):
        why = f"; the harness stopped the call: {res['fatal']}" if res.get("fatal") else ""
        raise RuntimeError(f"{final_tool['name']} not called within {max_iters + 2} turns "
                           f"(pi exit {res.get('rc')}){why}")
    return res["answer"], res.get("evidence") or []


def probe(model_id, call=None):
    """One call through the shared harness (pi), asked only to submit one cell.
    -> {ok, effort?, error?}: ok when the cell arrives."""
    call_fn = call or _probe_call
    usage = {}
    try:
        call_fn(model_id, PROBE_PROMPT, [], PROBE_TOOL, max_iters=2, usage=usage,
                allowed_keys=["ping|0"], timeout=PROBE_TIMEOUT)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    return {"ok": True, "effort": usage.get("reasoning_effort")}


# ── the record ──────────────────────────────────────────────────────────────
def load(path=None, *, snapshot_dir=None):
    target = Path(path) if path is not None else panel.auto_models_path(snapshot_dir)
    try:
        with open(target, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def save(entries, path=None, *, snapshot_dir=None):
    target = Path(path) if path is not None else panel.auto_models_path(snapshot_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            json.dump(entries, f, indent=2)
            f.write("\n")
            f.flush()
            tmp_path = Path(f.name)
        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _base_rows(base_models=None):
    if base_models is not None:
        return list(base_models)
    return [dict(m) for m in panel.MODELS] + [dict(m) for m in panel.DIRECT_MODELS]


def _route_of(row):
    return row.get("model") or row.get("litellm_id")


def _candidate(r, listed, taken_keys, lister, day, today):
    """The row Epoch's record `r` would get, from its provider's model list
    (fetched once per provider into `listed`). -> (row, None), or (None, why)."""
    name, prov = provider_for(r.get("organization"))
    if prov is None:
        return None, Skipped("no_provider", f"no provider for organization {r.get('organization')!r}")
    if name not in listed:
        try:
            listed[name] = lister(prov)
        except Exception as e:
            listed[name] = e
    if isinstance(listed[name], Exception):
        return None, Skipped("list_failed", f"could not list {name} models: {listed[name]}")
    api_id = match_id(r["model"], listed[name])
    if api_id is None:
        return None, Skipped("no_match", f"no single {name} model id spells it")
    if api_id in taken_keys:
        return None, Skipped("id_taken", f"key {api_id!r} is taken")
    route = prov["route"].format(id=api_id)
    return {
        "key": api_id,
        "family": family_for(r["model"]),
        "label": label_for(r["model"]),
        "model": route,
        "litellm_id": route,
        "fb_name": None,
        "epoch_name": r["model"],
        "color": None,
        # Epoch's "Accessibility group"; a closed model's architecture is
        # undisclosed by definition, an open one's is not ours to guess.
        "architecture": "undisclosed" if "closed" in (r.get("access") or "closed").lower() else None,
        "roles": [],
        "organization": r.get("organization"),
        "resolved_on": (today or date.today()).isoformat(),
        "snapshot": day.isoformat(),
    }, None


def resolve(k=None, snapshot=None, *, snapshot_dir=None, dry_run=False, lister=list_models,
            prober=probe, path=None, today=None, rule=None, base_models=None,
            retired_color=RETIRED_COLOR):
    """Walk the newest snapshot under `rule` (default: Rule B, one per lab) and
    add a row for each model in the ideal top-k roster that has none. -> (added,
    skipped): the new entries, and (model, reason) for each one left out."""
    k = k or panel.PANEL_K
    rule = rule or panel.DEFAULT_RULE
    day, snap = snapshot or eci.latest(snapshot_dir)
    target = Path(path) if path is not None else panel.auto_models_path(snapshot_dir)
    entries = load(target)
    by_epoch = {m["epoch_name"]: m for m in _base_rows(base_models)}
    for e in entries:
        by_epoch.setdefault(e["epoch_name"], e)
    taken_keys = {m["key"] for m in by_epoch.values() if m.get("key")}
    seated, added, skipped, listed = {}, [], [], {}
    ranked = eci.ranked(snap, snapshot_dir)
    if rule == panel.RULE_LAB:
        claimed_labs = set()
        for r in ranked:
            if len(claimed_labs) == k:
                break
            existing = by_epoch.get(r["model"])
            existing_route = _route_of(existing) if existing else None
            lab = panel._record_lab(r, {**existing, "model": existing_route} if existing else None)
            if lab in claimed_labs:
                continue
            if existing is not None and keys.route_provider(existing_route) != "openrouter":
                seated[lab] = existing
                claimed_labs.add(lab)
                continue
            gated = panel.is_gated_model(r)
            acc = r.get("model_accessibility") or "gated"
            m, why = _candidate(r, listed, taken_keys, lister, day, today)
            if m is None:
                if gated:
                    why = Skipped(why.code, f"{why} (gated: {acc}; skipping to next ECI model)")
                    skipped.append((r["model"], why))
                    continue
                skipped.append((r["model"], why))
                claimed_labs.add(lab)
                continue
            if not dry_run:
                m["probe"] = prober(_route_of(m))
                if not m["probe"]["ok"]:
                    msg = f"{_route_of(m)} failed the probe: {m['probe'].get('error')}"
                    if gated:
                        msg += f" (gated: {acc}; skipping to next ECI model)"
                    skipped.append((r["model"], Skipped("probe_failed", msg)))
                    if not gated:
                        claimed_labs.add(lab)
                    continue
            added.append(m)
            by_epoch[r["model"]] = m
            taken_keys.add(m["key"])
            seated[lab] = m
            claimed_labs.add(lab)
    else:
        for r in ranked:
            if len(seated) == k:
                break
            m = by_epoch.get(r["model"])
            new = m is None
            if new:
                m, why = _candidate(r, listed, taken_keys, lister, day, today)
                if m is None:
                    skipped.append((r["model"], why))
                    continue
            if m["family"] in seated:
                continue
            if new:
                if not dry_run:
                    m["probe"] = prober(_route_of(m))
                    if not m["probe"]["ok"]:
                        skipped.append((r["model"], Skipped(
                            "probe_failed", f"{_route_of(m)} failed the probe: {m['probe'].get('error')}")))
                        continue
                added.append(m)
                by_epoch[r["model"]] = m
                taken_keys.add(m["key"])
            seated[m["family"]] = m
    # Colors last, against the panel each new member joins.
    taken_colors = [e["color"] for e in entries if e.get("color")]
    for m in added:
        others = [s["color"] for s in seated.values() if s is not m and s.get("color")]
        m["color"] = pick_color(others + [retired_color], taken_colors)
        taken_colors.append(m["color"])
    if added and not dry_run:
        save(entries + added, target)
    return added, skipped


def check(*, dry_run=False, k=None, snapshot_dir=None, today=None, fetch=None, held=None,
          lister=list_models, prober=probe, path=None, rule=None, base_models=None):
    """Can the panel of a run started now be seated? Today's index is fetched
    to a temporary directory and walked against a copy of the record, so
    nothing under snapshot_dir changes. -> (report, skipped, problems)."""
    k = k or panel.PANEL_K
    rule = rule or panel.DEFAULT_RULE
    today = today or date.today()
    source_record = Path(path) if path is not None else panel.auto_models_path(snapshot_dir)
    base = _base_rows(base_models)
    existing = load(source_record)
    with tempfile.TemporaryDirectory(prefix="panel-check-") as tmp:
        snapshot = (fetch or eci.fetch)(today, snapshot_dir=Path(tmp))
        record = Path(tmp) / panel.AUTO_MODELS
        save(existing, record)
        added, skipped = resolve(
            k, (today, snapshot), snapshot_dir=Path(tmp), dry_run=dry_run,
            lister=lister, prober=prober, path=record, today=today, rule=rule,
            base_models=base,
        )
        ranked = eci.ranked(snapshot, Path(tmp))
    seen_epochs = {m["epoch_name"] for m in base}
    rows = [{**m, "model": _route_of(m)} for m in base]
    for e in [*existing, *added]:
        if e.get("epoch_name") and e["epoch_name"] not in seen_epochs:
            rows.append({**e, "model": _route_of(e)})
            seen_epochs.add(e["epoch_name"])
    problems, left_out = panel.unseated(ranked, rows, k, snapshot.name, held, rule=rule)
    if rule == panel.RULE_LAB:
        key_check = panel.validate_ensemble_keys(ranked, rows, k, snapshot.name, rule=panel.RULE_LAB, held=held)
        panel_names = [e["model"] for e in key_check["roster"] if e["has_key"] and e["runnable"]]
    else:
        chosen, _ = panel.select(ranked, rows, k, snapshot.name, rule=rule)
        panel_names = [r["model"] for _, r in chosen]

    def named(notes, prefixes):
        return [r["model"] for r in ranked
                if any(note.startswith(r["model"] + p) for note in notes for p in prefixes)]

    code = {name: why.code for name, why in skipped}
    report = {
        "ok": not problems,
        "dry_run": dry_run,
        "snapshot": today.isoformat(),
        "panel": panel_names,
        "new": [{"model": m["epoch_name"], "id": _route_of(m)} for m in added],
        "omitted": named(left_out, (" is left out of the ensemble", " (seat #")),
        "errors": [{"model": name, "reason": code.get(name, "family_seated")}
                   for name in named(problems, (" is in the top ", " (seat #"))],
    }
    return report, skipped, problems


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m fri_forecaster.autoreg",
                                 description="Auto-register or probe newly ranked Rule B models.")
    ap.add_argument("--dir", dest="snapshot_dir", help="ECI snapshot directory")
    ap.add_argument("--k", type=int, default=None, help="Panel size (default: 4)")
    ap.add_argument("--rule", choices=(panel.RULE_LAB, panel.RULE_FAMILY), default=None,
                    help="Panel selection rule (default: one_per_lab / Rule B)")
    ap.add_argument("--dry-run", action="store_true", help="match API ids only; no probe, no write")
    ap.add_argument("--check", action="store_true", help="probe today's index in a temp dir and print JSON")
    args = ap.parse_args(argv)
    keys.load_keys()
    extra = {}
    if args.k is not None:
        extra["k"] = args.k
    if args.rule is not None:
        extra["rule"] = args.rule
    if args.check:
        report, skipped, problems = check(dry_run=args.dry_run, snapshot_dir=args.snapshot_dir, **extra)
        for name, why in skipped:
            print(f"skipped {name}: {why}", file=sys.stderr)
        for problem in problems:
            print(f"the run would stop: {problem}", file=sys.stderr)
        print(json.dumps({"probe": report}))
        return 0 if report["ok"] else 1
    added, skipped = resolve(dry_run=args.dry_run, snapshot_dir=args.snapshot_dir, **extra)
    for m in added:
        suffix = "  [dry run: not probed, not written]" if args.dry_run else ""
        print(f"added {m['epoch_name']} as {_route_of(m)} (family {m['family']}, color {m['color']}){suffix}")
    for name, why in skipped:
        print(f"skipped {name}: {why}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
