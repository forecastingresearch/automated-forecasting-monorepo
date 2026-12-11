"""redlines.autoreg -- a model the index ranks into the panel joins it with no hand step.

THE GAP (2026-10-07). Since 2026-10-01 the box fetches Epoch's index before
every run, so the panel re-ranks on its own -- but only among models with a
row in redlines/registry.py. GPT-6.1 Sol ranked third on the 2026-10-07
snapshot and sat out that day's run because nobody had typed its row, which
defeats the point of fetching the index (project lead: the panel must follow
the index without anyone checking on it).

WHAT THIS DOES. Run after the fetch (code/cron_run.sh), it walks the newest
snapshot the way registry.panel() does -- best first, one seat per family --
and for each model above the cut that has no row, it

  1. finds the provider from Epoch's `Organization` column and lists that
     provider's models with the key already in the env file;
  2. matches Epoch's display name to exactly one API id: the same letters and
     digits ("GPT-6.1 Sol" = gpt-6.1-sol, "Claude Opus 5.5" = claude-opus-5-5),
     allowing only a trailing date, "preview" or "latest". No match, or two,
     and the model stays out and is paged, as before;
  3. probes it: one short call through the loop the run uses (pi,
     redlines.pi_loop, at the configured reasoning level), which must come
     back with the one cell it asks for submitted. A model the run would
     fail on never takes a seat, since one failed model blocks the date's
     publication;
  4. writes the row to data/auto_models.json, which registry.py reads.

The derived fields follow the hand-typed rows' conventions: the label is the
display name without "Claude " ("Opus 5.5"); the family is the name without
its version numbers ("GPT-6.1 Sol" -> gpt-sol, the family GPT-5.6 Sol's row
already has, so the one-seat rule holds across hand and automatic rows); the
color is the spare (SPARE_COLORS) farthest, by OKLab distance under normal,
protan and deutan vision, from the panel members it joins -- only panel
members are drawn in color (registry.RETIRED_COLOR), so that is the set it
has to stand apart from. The color is chosen once and kept, so a model's
color never moves. An entry is never rewritten: a past run's panel is
re-derived from its snapshot through the registry, so the row must outlive
the model's seat. A hand row for the same model always wins.

    python3 -m redlines.autoreg            # resolve and record; exit 0
    python3 -m redlines.autoreg --dry-run  # list what it would add; no probe, no write
    python3 -m redlines.autoreg --check    # can the next run's panel be seated? records nothing

THE CHECK (2026-11-30). `--check` answers, before the scheduled run does,
whether a model the index has just ranked into the panel can be called: it
downloads today's index to a temporary directory, walks it as above against a
copy of the record, and prints one JSON line (check()). A new model is probed
exactly as it will be; with `--dry-run` it is matched to an API id and not
called. Nothing under data/ is written, so the run still finds the model new
and pages the changed ensemble itself. The line carries model names and short
reason codes only; the provider's own words go to stderr. Exit 1 when the run
would refuse the panel. That verdict is not re-derived here: it is the run's
own rule (fri_forecaster.panel.unseated) asked of the rows the walk leaves,
so the check cannot pass a panel the run would stop on.
"""
import json
import os
import re
import sys
import tempfile
import urllib.request
from datetime import date
from pathlib import Path

from . import eci as _eci
from .config import REPO_ROOT

AUTO_MODELS = REPO_ROOT / "data" / "auto_models.json"

# Epoch `Organization` (lowercased, matched as a substring) -> how to list the
# provider's models and how the registry spells one's id. OpenAI's ids name
# the Responses API (`openai/responses/...`; pi_loop.pi_model drops the
# segment): on /v1/chat/completions OpenAI refused function tools for GPT-6
# Astra (registry.py, 2026-09-08), and every current OpenAI model takes the
# Responses API.
#
# A `base_env` variable, when set, replaces the address before `path`: a proxy
# that adds the real key on the way out, so the machine never holds it (an
# exe.dev LLM integration, which pi reaches through models.json). The names and
# their forms are the providers' SDKs': ANTHROPIC_BASE_URL without /v1,
# OPENAI_BASE_URL with it.
PROVIDERS = [
    ("anthropic", {"key": "ANTHROPIC_API_KEY", "route": "anthropic/{id}",
                   "url": "https://api.anthropic.com/v1/models?limit=1000",
                   "base_env": "ANTHROPIC_BASE_URL", "path": "/v1/models?limit=1000",
                   "headers": lambda k: {"x-api-key": k, "anthropic-version": "2023-06-01"}}),
    ("openai", {"key": "OPENAI_API_KEY", "route": "openai/responses/{id}",
                "url": "https://api.openai.com/v1/models",
                "base_env": "OPENAI_BASE_URL", "path": "/models",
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


def models_url(provider):
    """Where the provider's model list is: its own address, or `base_env`'s proxy."""
    base = (os.environ.get(provider.get("base_env") or "") or "").strip().rstrip("/")
    return base + provider["path"] if base else provider["url"]


def list_models(provider):
    """The provider's model ids, with the key from the env (redlines.llm.load_keys)."""
    key = os.environ.get(provider["key"])
    if not key:
        raise RuntimeError(f"{provider['key']} is not set")
    req = urllib.request.Request(models_url(provider), headers=provider["headers"](key))
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    items = data.get("data") or data.get("models") or []
    # The id after any prefix: Google's "models/gemini-...", and a proxy's
    # "anthropic/claude-..." (exe.dev's gateway, 2026-12-03). No provider's own
    # ids contain a slash.
    return [(m.get("id") or m.get("name") or "").rsplit("/", 1)[-1] for m in items]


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


def probe(model_id, call=None):
    """One call through the run's loop (pi), asked only to submit one cell.
    -> {ok, effort?, error?}: ok when the cell arrives. `call` replaces
    redlines.pi_loop.call_tools (tests)."""
    if call is None:
        from .pi_loop import call_tools as call
    usage = {}
    try:
        call(model_id, PROBE_PROMPT, [], PROBE_TOOL, max_iters=2, usage=usage,
             allowed_keys=["ping|0"], timeout=PROBE_TIMEOUT)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    return {"ok": True, "effort": usage.get("reasoning_effort")}


# ── the record ──────────────────────────────────────────────────────────────
def load(path=AUTO_MODELS):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def save(entries, path=AUTO_MODELS):
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(entries, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def _candidate(r, listed, keys, lister, day, today):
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
    if api_id in keys:
        return None, Skipped("id_taken", f"key {api_id!r} is taken")
    return {"key": api_id, "family": family_for(r["model"]), "label": label_for(r["model"]),
            "litellm_id": prov["route"].format(id=api_id), "fb_name": None,
            "epoch_name": r["model"], "color": None,
            # Epoch's "Accessibility group"; a closed model's architecture is
            # undisclosed by definition, an open one's is not ours to guess.
            "architecture": "undisclosed" if "closed" in (r.get("access") or "closed").lower() else None,
            "roles": [], "organization": r.get("organization"),
            "resolved_on": (today or date.today()).isoformat(), "snapshot": day.isoformat()}, None


def resolve(k=None, snapshot=None, *, dry_run=False, lister=list_models, prober=probe,
            path=AUTO_MODELS, today=None, rule=None):
    """Walk the newest snapshot under `rule` (default: Rule B, one per lab) and
    add a row for each model in the ideal top-k roster that has none. -> (added,
    skipped): the new entries, and (model, reason) for each one left out."""
    from fri_forecaster import panel
    from . import registry
    k = k or registry.PANEL_K
    rule = rule or registry.PANEL_RULE
    day, snap = snapshot or _eci.latest()
    entries = load(path)
    by_epoch = {m["epoch_name"]: m for m in registry.MODELS}
    for e in entries:
        by_epoch.setdefault(e["epoch_name"], e)
    keys = {m["key"] for m in by_epoch.values()}
    seated, added, skipped, listed = {}, [], [], {}
    ranked = _eci.ranked(snap)
    if rule == panel.RULE_LAB:
        table = [{**m, "model": m.get("litellm_id") or m.get("model")} for m in by_epoch.values()]
        for r, lab in panel.rule_b_roster(ranked, k, table=table):
            m = by_epoch.get(r["model"])
            new = m is None
            if new:
                m, why = _candidate(r, listed, keys, lister, day, today)
                if m is None:
                    skipped.append((r["model"], why))
                    continue
                if not dry_run:
                    m["probe"] = prober(m["litellm_id"])
                    if not m["probe"]["ok"]:
                        skipped.append((r["model"], Skipped(
                            "probe_failed", f"{m['litellm_id']} failed the probe: {m['probe'].get('error')}")))
                        continue
                added.append(m)
                by_epoch[r["model"]] = m
                keys.add(m["key"])
            seated[lab] = m
    else:
        for r in ranked:
            if len(seated) == k:
                break
            m = by_epoch.get(r["model"])
            new = m is None
            if new:
                m, why = _candidate(r, listed, keys, lister, day, today)
                if m is None:
                    skipped.append((r["model"], why))
                    continue
            if m["family"] in seated:
                continue
            if new:
                if not dry_run:
                    m["probe"] = prober(m["litellm_id"])
                    if not m["probe"]["ok"]:
                        skipped.append((r["model"], Skipped(
                            "probe_failed", f"{m['litellm_id']} failed the probe: {m['probe'].get('error')}")))
                        continue
                added.append(m)
                by_epoch[r["model"]] = m
                keys.add(m["key"])
            seated[m["family"]] = m
    # Colors last, against the panel each new member joins.
    taken = [e["color"] for e in entries]
    for m in added:
        others = [s["color"] for s in seated.values() if s is not m and s.get("color")]
        m["color"] = pick_color(others + [registry.RETIRED_COLOR], taken)
        taken.append(m["color"])
    if added and not dry_run:
        save(entries + added, path)
    return added, skipped


def check(*, dry_run=False, k=None, today=None, fetch=None, held=None, lister=list_models, prober=probe,
          path=AUTO_MODELS, rule=None):
    """Can the panel of a run started now be seated? Today's index is fetched
    to a temporary directory and walked against a copy of the record, so
    nothing under data/ changes. -> (report, skipped, problems): the report
    is what main() prints -- names, API ids and REASONS codes, nothing a
    provider said; `skipped` is resolve()'s and `problems` the rule's own
    sentences, both for the log.

    THE VERDICT IS THE RUN'S (2026-12-01). `ok`, `errors` and `omitted` are
    panel.unseated() on the rows this walk leaves, the call a run makes before
    it asks anyone. resolve()'s `skipped` only supplies a reason code: it says
    nothing of a rowless model whose family already holds a seat, which the
    rule refuses all the same (code family_seated).

      panel    the models that would be asked, best first
      new      those with no row yet: probed, or with dry_run only matched
      omitted  above the cut, left out for want of their lab's key
      errors   above the cut with the key held and still no row; the run
               would fail on each, so `ok` is false"""
    from fri_forecaster import eci as index, panel
    from . import registry
    k = k or registry.PANEL_K
    rule = rule or registry.PANEL_RULE
    today = today or date.today()
    with tempfile.TemporaryDirectory(prefix="panel-check-") as tmp:
        snapshot = (fetch or index.fetch)(today, snapshot_dir=Path(tmp))
        record = Path(tmp) / AUTO_MODELS.name
        save(load(path), record)
        added, skipped = resolve(k, (today, snapshot), dry_run=dry_run, lister=lister, prober=prober,
                                 path=record, today=today, rule=rule)
        ranked = _eci.ranked(snapshot)
    rows = [{**m, "model": m["litellm_id"]} for m in [*registry.MODELS, *added]]
    problems, left_out = panel.unseated(ranked, rows, k, snapshot.name, held, rule=rule)
    if rule == panel.RULE_LAB:
        key_check = panel.validate_ensemble_keys(ranked, rows, k, snapshot.name, rule=panel.RULE_LAB, held=held)
        panel_names = [e["model"] for e in key_check["roster"] if e["has_key"] and e["runnable"]]
    else:
        chosen, _ = panel.select(ranked, rows, k, snapshot.name, rule=rule)
        panel_names = [r["model"] for _, r in chosen]

    def named(notes, prefixes):
        """The models the rule's sentences are about, best first."""
        return [r["model"] for r in ranked
                if any(note.startswith(r["model"] + p) for note in notes for p in prefixes)]
    code = {name: why.code for name, why in skipped}
    report = {"ok": not problems, "dry_run": dry_run, "snapshot": today.isoformat(),
              "panel": panel_names,
              "new": [{"model": m["epoch_name"], "id": m["litellm_id"]} for m in added],
              "omitted": named(left_out, (" is left out of the ensemble", " (seat #")),
              "errors": [{"model": name, "reason": code.get(name, "family_seated")}
                         for name in named(problems, (" is in the top ", " (seat #"))]}
    return report, skipped, problems


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    from .llm import load_keys
    load_keys()
    if "--check" in argv:
        report, skipped, problems = check(dry_run="--dry-run" in argv)
        for name, why in skipped:
            print(f"skipped {name}: {why}", file=sys.stderr)
        for problem in problems:
            print(f"the run would stop: {problem}", file=sys.stderr)
        print(json.dumps({"probe": report}))
        return 0 if report["ok"] else 1
    added, skipped = resolve(dry_run="--dry-run" in argv)
    for m in added:
        print(f"added {m['epoch_name']} as {m['litellm_id']} (family {m['family']}, color "
              f"{m['color']}){'' if '--dry-run' not in argv else '  [dry run: not probed, not written]'}")
    for name, why in skipped:
        print(f"skipped {name}: {why}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
