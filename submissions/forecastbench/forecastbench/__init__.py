#!/usr/bin/env python3
"""Forecast a ForecastBench question set with the FRI Forecaster (pi harness)
and write forecast sets ready to upload.

Two steps, both resumable:

  run     forecast every question with ONE member (a model, a thinking
          level, and a MODE: how it is asked) and cache it under
          <root>/members/<member>/. A member's folder carries a manifest
          (model, thinking, mode, prompts, question set, pi version);
          resuming with different settings is refused.

  build   combine members into one forecast set: the per-cell MEAN of the
          members that answered it (pre-committed 2026-10-05; the median
          was the alternative). One member = a single-model arm. Writes
          <root>/<due>.<org>.<N>.json and fails (exit 1) below the 95%
          coverage rule, for the set or for any one member (a member that
          answered nothing must not drop out of a mean unnoticed).

A member's mode is one of:

  research, noresearch   the ForecastBench prompt (SYSTEM below): a forecaster's
                         system prompt, and research required (two calls) or
                         not offered.
  airo-<condition>       an AIRO condition (2026-11-13): no system prompt,
                         research offered and never required, reasoning at the
                         top level (fri_forecaster.baseline), and the condition's
                         one instruction in the prompt (fri_forecaster.variants).
                         airo-none is the default Baseline condition.

A member's research tools search with Exa (the default), Tavily or Keenable
(e.g. `run --search tavily`, a `,tavily` member for build).
`run --search all` runs one member for each backend, one after the other. To
get one forecast set from more than one member, give build each member.

    M=openai-codex/gpt-6-astra
    python -m forecastbench run   --root R --model $M
    python -m forecastbench run   --root R --model $M --search tavily
    python -m forecastbench run   --root R --model $M --no-research
    python -m forecastbench run   --root R --model $M --airo two-step
    python -m forecastbench build --root R --set-number 2 \
        --member $M --name "<leaderboard name>" --org "<team name>"   # -> <due>.<team-name>.<N>.json

Submission rules (wiki: How-to-submit-to-ForecastBench): the question set
`<due>-llm.json` appears at 00:00 UTC on the due date (every two weeks), the
forecast set is due by 23:59:59 UTC the same day, at most 3 sets per round
per person, >=95% of market AND dataset questions answered (missing = 0.5),
file name `<due>.<org>.<N>.json`.

One pi call per question per member: market questions want one forecast,
dataset questions one per resolution date. Each attempt gets a fresh
folder (harness.new_attempt_dir), so a retry never reads an older answer;
a call that ended in a provider error is retried three times by harness.run.
"""
import statistics
from datetime import datetime, timezone
import argparse
import hashlib
import json
import os
import sys
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from fri_forecaster import baseline, eci, harness, panel
from fri_forecaster.eligibility import is_resolved
from fri_forecaster.keys import load_keys
from fri_forecaster.tool_cli import BACKENDS, DEFAULT_SEARCH, SEARCH_ENV, SEARCH_KEYS, required_search_keys
from fri_forecaster.variants import VARIANTS

QSETS = "https://raw.githubusercontent.com/forecastingresearch/forecastbench-datasets/main/datasets/question_sets"
MARKET = {"kalshi", "manifold", "metaculus", "polymarket", "infer"}
DATASET = {"acled", "dbnomics", "fred", "serpapi", "wikipedia", "yfinance"}

SYSTEM = """You are a careful, calibrated forecaster. You will be given one forecasting question and must give a probability that it resolves Yes.

Work like a superforecaster: establish the base rate, find the latest relevant facts with web_search and read_page (read the pages that matter, then search again on what they say), weigh the evidence, and avoid both overconfidence and timidity. Probabilities are scored with the Brier score, so extreme values are rewarded only when the evidence warrants them.

When you are done, call submit_forecast exactly once with one forecast per resolution date asked for, a short rationale, and the URLs you relied on in key_sources."""

SYSTEM_NO_RESEARCH = SYSTEM.replace(
    "find the latest relevant facts with web_search and read_page (read the pages that matter, then search again on what they say), ",
    "use what you know, ").replace(", and the URLs you relied on in key_sources", "")

TOOL_DESCRIPTIONS = {
    "web_search": "Search the web. Returns titles, URLs, snippets and dates. Use `recent_days` to restrict to recent news.",
    "read_page": "Read the text of one web page (in windows: pass `offset` to continue a long page).",
    "submit_forecast": "Submit your final forecasts: one {resolution_date, probability} per resolution date asked for (resolution_date 'final' for a market question), plus your rationale. Call once, at the end.",
}

CELL_SCHEMA = {"type": "object", "required": ["resolution_date", "probability"],
               "properties": {"resolution_date": {"type": "string"},
                              "probability": {"type": "number", "minimum": 0, "maximum": 1}}}


def load_question_set(src):
    if src.startswith("http") or not os.path.exists(src):
        url = src if src.startswith("http") else f"{QSETS}/{src}"
        with urllib.request.urlopen(url, timeout=60) as r:
            return json.load(r)
    return json.load(open(src))


def questions_of(qset):
    """Open single questions used for elicitation, coverage, and submission."""
    return [q for q in qset["questions"] if not isinstance(q.get("id"), list) and not is_resolved(q)]


def is_market(q):
    return q["source"] in MARKET or q.get("resolution_dates") in ("N/A", None, [])


def sample_of(qs, n):
    """n questions, half market and half dataset, evenly spaced through each
    (so the sources vary). Deterministic: every member gets the same ones."""
    def spread(xs, k):
        return [xs[i * len(xs) // k] for i in range(k)] if k < len(xs) else xs
    market = [q for q in qs if is_market(q)]
    dataset = [q for q in qs if not is_market(q)]
    k = min(n // 2, len(market))
    return spread(market, k) + spread(dataset, min(n - k, len(dataset)))


def dates_of(q):
    return ["final"] if is_market(q) else list(q["resolution_dates"])


def _field(q, k):
    v = q.get(k)
    return None if v in (None, "", "N/A") else v


def build_prompt(q, due):
    dates = dates_of(q)
    text = q["question"]
    if not is_market(q):
        text = text.replace("{forecast_due_date}", due).replace("{resolution_date}", "the resolution date")
    lines = [f"Today is {due}.", "", f"Question ({q['source']}): {text}", ""]
    for label, k in (("Source", "source_intro"), ("Resolution criteria", "resolution_criteria"),
                     ("Market resolution criteria", "market_info_resolution_criteria"),
                     ("Background", "background"), ("Market closes", "market_info_close_datetime"),
                     ("URL", "url")):
        if _field(q, k) is not None:
            lines.append(f"{label}: {q[k]}")
    if _field(q, "freeze_datetime_value") is not None:
        lines.append(f"Value on {str(q.get('freeze_datetime', ''))[:10]}: {q['freeze_datetime_value']} "
                     f"({q.get('freeze_datetime_value_explanation') or ''})")
    lines.append("")
    if is_market(q):
        lines.append("Give one forecast with resolution_date \"final\": the probability the question resolves Yes.")
    else:
        lines.append("Give one forecast for EACH of these resolution dates (the probability the question resolves Yes "
                     "when evaluated on that date): " + ", ".join(dates))
    return "\n".join(lines)


PROMPT_VERSION = "fb-v1"   # bump when SYSTEM / build_prompt change

# AIRO's conditions, asked of ForecastBench questions (2026-11-13): the five
# whose mean is each model's published AIRO number (experiments/airo.toml
# `pooled`). The question prompt is build_prompt's; there is no system prompt,
# so the condition's instruction is the only guidance a call carries.
AIRO_CONDITIONS = ("none", "independent", "recent", "critical", "two-step")
AIRO_PROMPT_VERSION = "fb-airo-v1"   # bump when airo_prompt or what an airo call offers changes
MODES = ("research", "noresearch") + tuple(f"airo-{c}" for c in AIRO_CONDITIONS)


def airo_prompt(q, due, condition):
    """build_prompt as an AIRO condition asks it: the condition's instruction,
    verbatim, as a plain paragraph before the delivery line (where AIRO's
    minimal instrument puts it). `none` adds nothing."""
    prompt = build_prompt(q, due)
    text = VARIANTS[condition]
    if not text:
        return prompt
    head, _, delivery = prompt.rpartition("\n")
    return f"{head}\n{text}\n\n{delivery}"


def airo_of(mode):
    """The AIRO condition of a mode, or None for the ForecastBench prompt's two."""
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}; have {', '.join(MODES)}")
    return mode[len("airo-"):] if mode.startswith("airo-") else None


def thinking_of(model, mode, thinking=None):
    """A member's thinking level: as given (default high) under the ForecastBench
    prompt; under an AIRO condition the top level, the only one it runs at."""
    if not airo_of(mode):
        return thinking or "high"
    top = panel.reasoning_for(model)
    if thinking not in (None, top):
        sys.exit(f"{model} under {mode} runs at thinking {top} (fri_forecaster.baseline), not {thinking}")
    return top


def slug(s):
    return "".join(c if c.isalnum() or c in "-._" else "_" for c in s)


def member_dir(root, model, thinking, mode, search="tavily"):
    return os.path.join(root, "members", slug(f"{model}--{thinking}--{mode}" + ("" if search == "tavily" else f"--{search}")))


def manifest_of(qset, model, thinking, mode, min_research, pi, search="tavily"):
    airo = airo_of(mode)
    system = baseline.SYSTEM if airo else SYSTEM if mode == "research" else SYSTEM_NO_RESEARCH
    return {"model": model, "thinking": thinking, "research": mode != "noresearch",
            "min_research": min_research if mode == "research" else 0,
            "question_set": qset["question_set"],
            "question_set_sha256": hashlib.sha256(json.dumps(qset, sort_keys=True).encode()).hexdigest(),
            "system_sha256": hashlib.sha256(system.encode()).hexdigest(),
            "prompt_version": AIRO_PROMPT_VERSION if airo else PROMPT_VERSION,
            "pi": pi, "pi_version": harness.pi_version(pi),
            **({"condition": airo, "instruction_sha256": hashlib.sha256((VARIANTS[airo] or "").encode()).hexdigest()}
               if airo else {}),
            **({} if search == "tavily" else {"search": search})}


def check_manifest(path, want):
    """Write the manifest on first use; refuse to resume under different settings."""
    if os.path.exists(path):
        have = json.load(open(path))
        diff = {k: (have.get(k), want[k]) for k in want if have.get(k) != want[k]}
        if diff:
            sys.exit(f"{path}: this member was run with different settings, refusing to resume: {diff}")
    else:
        json.dump(want, open(path, "w"), indent=1)


def read_results(log):
    """results.jsonl -> {(source, id): most complete attempt}. Skips a torn last line."""
    results = {}
    if not os.path.exists(log):
        return results
    for line in open(log):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        k = (r["source"], str(r["id"]))
        if k not in results or len(r["probabilities"]) >= len(results[k]["probabilities"]):
            results[k] = r
    return results


def complete(r):
    return bool(r) and set(r["wanted"]) <= set(r["probabilities"])


def forecast_one(q, due, mdir, args):
    dates = dates_of(q)
    workdir = os.path.join(mdir, "calls", slug(f"{q['source']}__{q['id']}"))
    airo, research = airo_of(args.mode), args.mode == "research"
    if airo:   # the Baseline loop; the one answer tool is ours, the research tools are its own
        res = baseline.run(args.model, airo_prompt(q, due, airo), workdir=workdir, cell_schema=CELL_SCHEMA,
                           key_fields=["resolution_date"], allowed_keys=dates,
                           submit_forecast={"description": TOOL_DESCRIPTIONS["submit_forecast"]},
                           pi=args.pi, timeout=args.timeout, retries=3, env={SEARCH_ENV: args.search})
    else:
        res = harness.run(model=args.model, system=SYSTEM if research else SYSTEM_NO_RESEARCH,
                          prompt=build_prompt(q, due), workdir=workdir,
                          cell_schema=CELL_SCHEMA, key_fields=["resolution_date"], allowed_keys=dates,
                          cells_tool=False, tool_descriptions=TOOL_DESCRIPTIONS,
                          research_tools=harness.RESEARCH_TOOLS if research else (),
                          min_research=args.min_research if research else 0,
                          thinking=args.thinking, pi=args.pi, timeout=args.timeout, retries=3,
                          env={SEARCH_ENV: args.search})
    probs = {}
    for d in dates:
        c = res["cells"].get(d)
        p = c.get("probability") if c else None
        if isinstance(p, (int, float)) and not isinstance(p, bool) and 0 <= p <= 1:
            probs[d] = float(p)
    return {"id": q["id"], "source": q["source"], "probabilities": probs, "wanted": dates,
            "rationale": res["answer"].get("rationale"), "rc": res["rc"], "usage": res["usage"],
            "n_evidence": len(res["evidence"]), "attempt": os.path.relpath(res["workdir"], mdir)}


def coverage(qset, results):
    """Share of market and dataset questions with every wanted forecast (the 95% rule)."""
    out = {}
    for kind, pred in (("market", is_market), ("dataset", lambda q: not is_market(q))):
        qs = [q for q in questions_of(qset) if pred(q)]
        out[kind] = (sum(1 for q in qs if complete(results.get((q["source"], str(q["id"]))))), len(qs))
    return out


def resolve_member_eci_weights(
    member_manifests,
    *,
    eci_snapshot=None,
    eci_dir=None,
    half_life=panel.ECI_WEIGHT_HALF_LIFE,
):
    """Resolve Rule B ECI scores and normalized H=5 exponential weights for build members.

    Lookup order per member:
      1. Explicit `manifest["eci"]` when `--eci-snapshot` is not overriding it.
      2. ECI snapshot (`eci_snapshot` or `eci.latest(eci_dir)`) joined by `manifest["epoch_name"]`
         or by matching `manifest["model"]` against `fri_forecaster.panel.models()`.
    Returns `(weights_by_member, eci_by_member)`.
    """
    ordered = list(member_manifests)
    if not ordered:
        return {}, {}

    scores = {}
    need_snapshot = []
    for mkey, manifest in ordered:
        m_eci = manifest.get("eci")
        if eci_snapshot is None and isinstance(m_eci, (int, float)) and not isinstance(m_eci, bool):
            scores[mkey] = float(m_eci)
        else:
            need_snapshot.append((mkey, manifest))

    if need_snapshot:
        snap_path = eci_snapshot
        if snap_path is None:
            try:
                _, snap_path = eci.latest(eci_dir)
            except FileNotFoundError as exc:
                missing_names = ", ".join(k for k, _ in need_snapshot)
                sys.exit(
                    f"--aggregate eci-weighted needs ECI scores for [{missing_names}], "
                    f"but no ECI snapshot was found ({exc}). Pass --eci-snapshot or --eci-dir."
                )
        idx = eci.load(snap_path)
        table = panel.models(snapshot_dir=eci_dir or os.path.dirname(os.path.abspath(snap_path)))
        by_model = {}
        for row in table:
            if row.get("model") and row.get("epoch_name"):
                by_model[row["model"]] = row["epoch_name"]
                by_model[panel.pi_model(row["model"])] = row["epoch_name"]

        def _norm_key(s):
            return "".join(c for c in str(s).lower() if c.isalnum())

        by_norm = {}
        for name, rec in idx.items():
            by_norm.setdefault(_norm_key(name), []).append(rec)

        unresolved = []
        for mkey, manifest in need_snapshot:
            epoch_name = manifest.get("epoch_name")
            model_id = manifest.get("model") or ""
            if not epoch_name and model_id:
                epoch_name = by_model.get(model_id) or by_model.get(panel.pi_model(model_id))
            rec = idx.get(epoch_name) if epoch_name else None
            if rec is None and model_id in idx:
                rec = idx[model_id]
            if rec is None and model_id:
                suffix = model_id.rsplit("/", 1)[-1]
                hits = by_norm.get(_norm_key(suffix), [])
                if len(hits) == 1:
                    rec = hits[0]
            if rec is None:
                unresolved.append(f"{mkey} (model={model_id!r}, epoch_name={epoch_name!r})")
            else:
                scores[mkey] = float(rec["eci"])
        if unresolved:
            sys.exit(
                f"--aggregate eci-weighted: could not resolve ECI score in {snap_path} for: "
                + "; ".join(unresolved)
            )

    ws = panel.eci_weights([scores[k] for k, _ in ordered], half_life=half_life)
    weights = {k: w for (k, _), w in zip(ordered, ws)}
    return weights, scores


def combine(qset, members, aggregate="mean", *, weights=None, eci_scores=None, half_life=panel.ECI_WEIGHT_HALF_LIFE):
    """{member: results} -> {(source, id): result} with each cell the registered aggregate of
    the members that answered it; `n_members` per cell is kept."""
    if aggregate not in ("mean", "median", "eci-weighted"):
        raise ValueError(f"unknown aggregate {aggregate!r}; expected 'mean', 'median', or 'eci-weighted'")
    if aggregate == "eci-weighted" and weights is None and eci_scores is None:
        raise ValueError("aggregate='eci-weighted' requires weights or eci_scores")
    out = {}
    member_items = list(members.items())
    for q in questions_of(qset):
        k = (q["source"], str(q["id"]))
        present = [(mkey, m[k]) for mkey, m in member_items if k in m]
        if not present:
            continue
        probs, n = {}, {}
        for d in dates_of(q):
            cell_pairs = [(mkey, r["probabilities"][d]) for mkey, r in present if d in r["probabilities"]]
            if cell_pairs:
                vals = [v for _, v in cell_pairs]
                if aggregate == "median":
                    probs[d] = statistics.median(vals)
                elif aggregate == "eci-weighted":
                    if weights is not None:
                        cell_w = [weights[mkey] for mkey, _ in cell_pairs]
                        probs[d] = panel.weighted_mean(vals, weights=cell_w, half_life=half_life)
                    else:
                        cell_e = [eci_scores[mkey] for mkey, _ in cell_pairs]
                        probs[d] = panel.weighted_mean(vals, eci_scores=cell_e, half_life=half_life)
                else:
                    probs[d] = sum(vals) / len(vals)
                n[d] = len(vals)
        out[k] = {"id": q["id"], "source": q["source"], "wanted": dates_of(q), "probabilities": probs,
                  "n_members": n, "rationale": present[0][1].get("rationale") if len(present) == 1 else None}
    return out


def file_org(org):
    """ForecastBench's file-name form of the team name: 'Example Team' -> 'example-team'."""
    return "-".join(org.lower().split())


def build_forecast_set(qset, results, org, name, model_org, reasoning=False):
    """The upload: one row per (question, resolution date) we have a forecast for."""
    rows = []
    for q in questions_of(qset):
        r = results.get((q["source"], str(q["id"])))
        if not r:
            continue
        for d in r["wanted"]:
            if d in r["probabilities"]:
                rows.append({"id": q["id"], "source": q["source"], "forecast": r["probabilities"][d],
                             "resolution_date": None if d == "final" else d,
                             "reasoning": r.get("rationale") if reasoning else None})
    return {"organization": org, "model": name, "model_organization": model_org,
            "question_set": qset["question_set"], "forecasts": rows}


def validate(fs, qset):
    """Problems that would make ForecastBench reject or mis-score the set."""
    errs = []
    if set(fs) != {"organization", "model", "model_organization", "question_set", "forecasts"}:
        errs.append(f"keys {sorted(fs)}")
    if fs["question_set"] != qset["question_set"]:
        errs.append("question_set mismatch")
    wanted = {(q["source"], str(q["id"]), None if d == "final" else d) for q in questions_of(qset) for d in dates_of(q)}
    seen = set()
    for r in fs["forecasts"]:
        k = (r["source"], str(r["id"]), r["resolution_date"])
        if k not in wanted:
            errs.append(f"unknown forecast {k}")
        if k in seen:
            errs.append(f"duplicate forecast {k}")
        seen.add(k)
        if not (isinstance(r["forecast"], float) and 0 <= r["forecast"] <= 1):
            errs.append(f"bad forecast value {k}: {r['forecast']!r}")
    return errs[:20]


def cmd_run(args):
    root = os.path.abspath(args.root)
    os.makedirs(root, exist_ok=True)
    qpath = os.path.join(root, "question_set.json")
    if os.path.exists(qpath):            # a round's root is pinned to one question set
        qset = json.load(open(qpath))
        if args.question_set != "latest-llm.json" and load_question_set(args.question_set)["question_set"] != qset["question_set"]:
            sys.exit(f"{root} holds {qset['question_set']}; use another --root")
    else:
        qset = load_question_set(args.question_set)
        json.dump(qset, open(qpath, "w"))
    qs = questions_of(qset)[: args.limit]
    if not qs:
        print("No open forecast targets.")
        return 0
    harness.pi_argv(args.pi)  # Fail once before starting any open questions.
    load_keys()
    if args.mode == "noresearch" and args.search is not None:
        sys.exit("--search requires a mode with research tools")
    if args.search is None:
        args.search = "tavily" if args.mode == "noresearch" else DEFAULT_SEARCH
    searches = BACKENDS if args.search == "all" else (args.search,)
    if args.mode != "noresearch":
        missing = sorted({k for s in searches for k in required_search_keys(s) if not os.environ.get(k)})
        if missing:
            sys.exit(f"--search {args.search} needs {', '.join(missing)} in the keys file")
    if args.search == "all":   # one member for each backend
        return max(cmd_run(argparse.Namespace(**vars(args) | {"search": s})) for s in BACKENDS)
    due = qset["forecast_due_date"]
    if args.airo:
        args.mode = f"airo-{args.airo}"
    args.thinking = thinking_of(args.model, args.mode, args.thinking)
    mdir = member_dir(root, args.model, args.thinking, args.mode, args.search)
    os.makedirs(mdir, exist_ok=True)
    check_manifest(os.path.join(mdir, "manifest.json"),
                   manifest_of(qset, args.model, args.thinking, args.mode, args.min_research, args.pi, args.search))
    if args.sample:
        if getattr(args, "sample_seed", None) is not None:
            from forecastbench.workspace_adapter import sample_stratified
            qs = sample_stratified(qs, n=args.sample, seed=args.sample_seed)
        else:
            qs = sample_of(qs, args.sample)
    log = os.path.join(mdir, "results.jsonl")
    results = read_results(log)
    todo = [q for q in qs if not complete(results.get((q["source"], str(q["id"]))))]
    print(f"{qset['question_set']} (due {due}) member {os.path.basename(mdir)}: {len(qs)} questions, "
          f"{len(qs) - len(todo)} done, {len(todo)} to go")

    lock, spent = threading.Lock(), [0.0]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(forecast_one, q, due, mdir, args): q for q in todo}
        for i, fut in enumerate(as_completed(futs), 1):
            q = futs[fut]
            try:
                r = fut.result()
            except Exception as e:  # one bad call must not sink the round
                print(f"  [{i}/{len(todo)}] {q['source']}/{q['id']}: ERROR {e!r}")
                continue
            if not r["probabilities"] and harness.auth_error(r["usage"]):
                # The key is refused: every other call would be too (2026-11-08: a
                # rotated key cost a member all 500 questions and the round 17 hours
                # of backoff). Stop the member and say so.
                pool.shutdown(wait=False, cancel_futures=True)
                print(f"STOPPED: {args.model}'s key was refused ({r['usage']['api_error']}); "
                      f"fix it in the keys file and run the member again")
                return 2
            with lock:
                r["completed_at"] = datetime.now(timezone.utc).isoformat()
                with open(log, "a") as f:
                    f.write(json.dumps(r) + "\n")
                spent[0] += r["usage"].get("cost_usd") or 0
            u = r["usage"]
            print(f"  [{i}/{len(todo)}] {q['source']}/{q['id']}: {len(r['probabilities'])}/{len(r['wanted'])} forecasts, "
                  f"research {u.get('research_ok')} ok / {u.get('research_failed')} failed, "
                  f"{u.get('seconds')}s, ${u.get('cost_usd')} (total ${spent[0]:.2f})")
    results = read_results(log)
    for kind, (done, n) in coverage(qset, results).items():
        print(f"  {kind}: {done}/{n} complete")
    # exit 1 when the member is short of the 95% rule on what it was asked
    return int(sum(complete(results.get((q["source"], str(q["id"])))) for q in qs) < 0.95 * len(qs))


def short_kinds(cov):
    """The kinds (market, dataset) a coverage is below the 95% rule on."""
    return [k for k, (done, n) in cov.items() if n and done / n < 0.95]


def member_dir_for_spec(root, spec, default_mode="airo-none", default_thinking=None):
    head, *flags = spec.split(",")
    searches = [f for f in flags if f in BACKENDS]
    if len(searches) > 1:
        sys.exit(f"--member {spec!r}: specify only one search backend")
    flags = [f for f in flags if f not in BACKENDS]
    model, _, thinking = head.partition("@")
    mode = default_mode
    for part in flags:
        if part not in MODES:
            sys.exit(f"--member {spec!r}: unknown mode {part!r} (have {', '.join(MODES)})")
        mode = part
    search = searches[0] if searches else ("tavily" if mode == "noresearch" else DEFAULT_SEARCH)
    thinking = thinking_of(model, mode, thinking or default_thinking)
    return member_dir(root, model, thinking, mode, search)


def cmd_build(args):
    root = os.path.abspath(args.root)
    qset = json.load(open(os.path.join(root, "question_set.json")))
    member_specs = list(args.member or [])
    member_dirs = list(getattr(args, "member_dir", None) or [])
    if not member_specs and not member_dirs:
        sys.exit("build requires at least one --member or --member-dir")
    members = {}
    manifests = []
    seen_dirs = set()
    for spec in member_specs:
        mdir = os.path.abspath(member_dir_for_spec(root, spec, args.mode, args.thinking))
        mpath = os.path.join(mdir, "manifest.json")
        if not os.path.exists(mpath):
            sys.exit(f"no member run at {mdir}")
        mkey = os.path.basename(mdir)
        if mkey in members:
            continue
        seen_dirs.add(mdir)
        members[mkey] = read_results(os.path.join(mdir, "results.jsonl"))
        manifests.append((mkey, json.load(open(mpath))))
    for raw_dir in member_dirs:
        mdir = os.path.abspath(raw_dir)
        mpath = os.path.join(mdir, "manifest.json")
        if not os.path.exists(mpath):
            sys.exit(f"no member run at {mdir}")
        if mdir in seen_dirs:
            continue
        seen_dirs.add(mdir)
        mkey = os.path.basename(mdir)
        if mkey in members:
            mkey = f"{mkey}__{len(members)}"
        members[mkey] = read_results(os.path.join(mdir, "results.jsonl"))
        manifests.append((mkey, json.load(open(mpath))))
    member_weights, member_eci = None, None
    half_life = getattr(args, "half_life", panel.ECI_WEIGHT_HALF_LIFE)
    if args.aggregate == "eci-weighted":
        member_weights, member_eci = resolve_member_eci_weights(
            manifests,
            eci_snapshot=getattr(args, "eci_snapshot", None),
            eci_dir=getattr(args, "eci_dir", None),
            half_life=half_life,
        )
    results = combine(qset, members, args.aggregate, weights=member_weights, half_life=half_life)
    model_org = args.model_org or args.org
    fs = build_forecast_set(qset, results, args.org, args.name, model_org, args.reasoning)
    path = os.path.join(root, f"{qset['forecast_due_date']}.{file_org(args.org)}.{args.set_number}.json")
    json.dump(fs, open(path, "w"), indent=1)
    member_cov = {m: coverage(qset, r) for m, r in members.items()}
    provenance = {
        "members": list(members), "aggregate": args.aggregate, "name": args.name, "organization": args.org,
        "member_coverage": member_cov,
        "submission_sha256": hashlib.sha256(open(path, "rb").read()).hexdigest(),
        "question_set_sha256": hashlib.sha256(open(os.path.join(root, "question_set.json"), "rb").read()).hexdigest(),
    }
    if args.aggregate == "eci-weighted" and member_weights is not None:
        provenance["weighting"] = {"method": "eci_gap_exp", "half_life": half_life}
        provenance["member_weights"] = {k: round(v, 6) for k, v in member_weights.items()}
        provenance["member_eci"] = member_eci
    json.dump(provenance, open(path + ".provenance.json", "w"), indent=1)
    print(f"{len(fs['forecasts'])} forecasts from {len(members)} member(s) -> {path}")
    errs = validate(fs, qset)
    cov = coverage(qset, results)
    for kind, (done, n) in cov.items():
        print(f"  {kind}: {done}/{n} complete")
    short = short_kinds(cov)
    # A cell is the mean of the members that answered it, so the set can be
    # complete while a member is missing from every mean: that is another
    # configuration than the name says, and is not ready either.
    short_members = [m for m, c in member_cov.items() if short_kinds(c)]
    everyone = bool(short) and len(short_members) == len(members)   # then the set's own lines say it
    for m in [] if everyone else short_members:
        print("  SHORT MEMBER " + m + ": " + ", ".join(f"{k} {done}/{n}" for k, (done, n) in member_cov[m].items()))
    for e in errs:
        print(f"  INVALID: {e}")
    if errs or short or short_members:
        why = (["invalid rows"] if errs else []) + (["below 95% on " + ", ".join(short)] if short else []) + \
              ([f"{len(short_members)} member(s) below 95%"] if short_members and not short else [])
        print(f"NOT READY TO UPLOAD: {' and '.join(why)}")
        return 1
    print("ready to upload")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="forecast every question with one member")
    r.add_argument("--root", required=True, help="the round's folder, shared by every member and arm")
    r.add_argument("--question-set", default="latest-llm.json", help="file name in forecastbench-datasets, a URL, or a local path")
    r.add_argument("--model", required=True, help="pi model id, e.g. openai-codex/gpt-6-astra")
    r.add_argument("--thinking", default=None, help="default: the model's top level for Baseline and variants, high for legacy modes")
    mode = r.add_mutually_exclusive_group()
    r.set_defaults(mode="airo-none")
    mode.add_argument("--baseline", dest="mode", action="store_const", const="airo-none",
                      help="use the shared Baseline condition with the ForecastBench question")
    mode.add_argument("--research", dest="mode", action="store_const", const="research",
                      help="use the original ForecastBench research prompt")
    mode.add_argument("--no-research", dest="mode", action="store_const", const="noresearch", help="no research tools, only submit_forecast")
    mode.add_argument("--airo", choices=AIRO_CONDITIONS, default=None,
                   help="ask under this AIRO condition instead of the ForecastBench prompt: no system prompt, "
                        "research offered and never required, the condition's instruction in the prompt")
    r.add_argument("--search", choices=[*BACKENDS, "all"],
                   help="research backend (default: exa); all runs one member for each")
    r.add_argument("--min-research", type=int, default=2, help="successful research calls before submitting")
    r.add_argument("--workers", type=int, default=8)
    r.add_argument("--limit", type=int, default=None, help="only the first N questions (smoke test)")
    r.add_argument("--sample", type=int, default=None, help="N questions, half market and half dataset (practice run)")
    r.add_argument("--sample-seed", type=int, default=None, help="if set with --sample, use deterministic stratified sampling with this seed")
    r.add_argument("--timeout", type=int, default=None, help="optional seconds per pi call (default: no limit)")
    r.add_argument("--pi", default=harness.DEFAULT_PI)
    b = sub.add_parser("build", help="combine members into a forecast set")
    b.add_argument("--root", required=True)
    b.add_argument("--aggregate", choices=("mean", "median", "eci-weighted"), default="mean")
    b.add_argument("--eci-snapshot", default=None, help="ECI snapshot CSV for --aggregate eci-weighted (default: latest)")
    b.add_argument("--eci-dir", default=None, help="ECI snapshot directory for --aggregate eci-weighted")
    b.add_argument("--half-life", type=float, default=panel.ECI_WEIGHT_HALF_LIFE,
                   help="ECI-gap weighting half-life H (default: 5.0, Rule B)")
    b.add_argument("--member", action="append", default=[],
                   help="MODEL[@THINKING][,MODE][,exa|tavily|keenable]; MODE is research, noresearch or airo-<condition>; "
                        "defaults to exa with research; repeat for an ensemble")
    b.add_argument("--member-dir", action="append", default=[],
                   help="Explicit member directory path containing manifest.json and results.jsonl (repeatable)")
    b.add_argument("--thinking", default=None, help="default thinking for --member")
    b.set_defaults(mode="airo-none")
    build_mode = b.add_mutually_exclusive_group()
    build_mode.add_argument("--no-research", dest="mode", action="store_const", const="noresearch",
                            help="default to legacy members run without research")
    build_mode.add_argument("--research", dest="mode", action="store_const", const="research",
                            help="default to legacy members run with required research")
    b.add_argument("--name", required=True, help="the leaderboard `model` field (cannot be changed later); 'ensemble' for ensembles")
    b.add_argument("--model-org", default=None, help="the leaderboard `model_organization` field (default: --org; ForecastBench asks for the team name unless the model is off the shelf)")
    b.add_argument("--org", required=True, help="the team name ForecastBench assigned at registration")
    b.add_argument("--set-number", type=int, required=True)
    b.add_argument("--reasoning", action="store_true", help="include rationales (single-member sets only)")
    args = ap.parse_args(argv)
    return cmd_run(args) if args.cmd == "run" else cmd_build(args)


if __name__ == "__main__":
    sys.exit(main())
