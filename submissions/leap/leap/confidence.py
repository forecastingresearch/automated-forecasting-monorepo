"""Resolution confidence: each member rates the pooled predictions, and the ratings are pooled.

A submission entry may carry `resolution_confidence`: low, medium or high, how
sure the system is that the entry will match the question's eventual
resolution. It is asked for after the forecasts, about the forecasts the file
will actually carry: every member of the run is shown the question set, the
pooled entries and its own rationales from the run, and rates every entry. One
call per member, Baseline like the forecasts (fri_forecaster.baseline).

The entries are numbered 1, 2, ... in the submission's order, across the whole
file, and a member answers by those numbers. A member's ratings are kept whole
or not at all: one entry unrated or rated anything else and the member is
asked again, then fails.

The system's rating for an entry is the LOWER MEDIAN of the members' ratings
on the ordered scale low < medium < high: with four members, the second
lowest. Two against two therefore takes the lower rating, never the higher.

Ratings go to <out>/<run id>.ratings.jsonl, one row per member, as each call
lands. Asking again for the same run asks only the members it lacks.
"""
import concurrent.futures as cf
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import build, config, run

FIELD = "resolution_confidence"
LEVELS = ("low", "medium", "high")

INSTRUCTIONS = """Review the final ensemble predictions below using current evidence. Assign one resolution_confidence per numbered entry. For quantities and dates judge proximity to the median (or point forecast). For yes/no questions judge whether the outcome will be on the forecast side of 50%. For a mutually exclusive set of outcomes judge whether the highest-probability option will happen. High means already known or as good as determined. Medium means undetermined but current information makes an outcome close to the answer likely. Low means the outcome is open and the answer could be substantially off. Use submit_cells or submit_forecast to deliver a low, medium or high rating for every entry. Keep all forecast values fixed.
"""


# ── the instrument ───────────────────────────────────────────────────────────

def numbered(forecasts):
    """{"1": entry, "2": entry, ...} in the submission's order."""
    return {str(i): entry for i, entry in enumerate(forecasts, 1)}


def build_prompt(question_set, forecasts, rationales):
    """What one member is asked: the instructions, the question set as sent,
    the pooled entries by number, and that member's own rationales from the
    run ({question id: rationale})."""
    return (INSTRUCTIONS + json.dumps(question_set, ensure_ascii=False)
            + "\nPooled predictions:\n" + json.dumps(numbered(forecasts), ensure_ascii=False)
            + "\nYour earlier research and reasoning for this survey:\n" + json.dumps(rationales)
            + "\nUse this research to rate the pooled predictions. Search again only if needed.")


def cell_schema(entry_ids):
    return {"type": "object",
            "properties": {"entry": {"type": "string", "enum": list(entry_ids)},
                           FIELD: {"type": "string", "enum": list(LEVELS)}},
            "required": ["entry", FIELD]}


def tool(entry_ids):
    """The one answer tool, offered as both submit_cells and submit_forecast."""
    return {"description": "Submit ratings in forecasts.",
            "parameters": {"type": "object",
                           "properties": {"forecasts": {"type": "array", "items": cell_schema(entry_ids)}},
                           "required": ["forecasts"]}}


def clean_ratings(cells, entry_ids):
    """A call's cells -> ({entry number: level}, problems). Only a rating that
    is exactly one of LEVELS is kept; nothing is repaired or defaulted."""
    ratings, problems = {}, []
    cells = cells if isinstance(cells, dict) else {}
    for k in entry_ids:
        cell = cells.get(k)
        level = cell.get(FIELD) if isinstance(cell, dict) else None
        if cell is None:
            problems.append(f"{k}: missing")
        elif not isinstance(level, str) or level not in LEVELS:
            problems.append(f"{k}: {level!r} is not one of {', '.join(LEVELS)}")
        else:
            ratings[k] = level
    return ratings, problems


def fingerprint(forecasts):
    """Names the pooled entries a rating was given for, values included."""
    return hashlib.sha256(json.dumps(forecasts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


# ── pooling ──────────────────────────────────────────────────────────────────

def lower_median(levels):
    """The lower median of some ratings on LEVELS' order: the middle one of an
    odd number, the lower of the middle two of an even number."""
    levels = list(levels)
    if not levels:
        raise ValueError("no ratings to pool")
    return LEVELS[sorted(LEVELS.index(level) for level in levels)[(len(levels) - 1) // 2]]


def pool(ratings_by_member, entry_ids):
    """{member: {entry number: level}} -> {entry number: level}. Every member
    must have rated every entry."""
    return {k: lower_median(r[k] for r in ratings_by_member.values()) for k in entry_ids}


def merge(forecasts, pooled):
    """The submission's entries with the system's rating on each. The entry
    schema of a wave that asks for the rating also requires `rationale`; the
    ensemble has no one rationale, so it is null."""
    return [{**entry, FIELD: pooled[k], "rationale": entry.get("rationale")}
            for k, entry in numbered(forecasts).items()]


def check(forecasts):
    """Problems with the ratings on a submission's entries: all or none of the
    entries carry one, and each is one of LEVELS. (The organisers' validator
    does not look at this field.)"""
    rated = [FIELD in e for e in forecasts]
    if not any(rated):
        return []
    problems = [f"forecasts[{i}]: no {FIELD}" for i, has in enumerate(rated) if not has]
    problems += [f"forecasts[{i}]: {FIELD}={e[FIELD]!r} is not one of {', '.join(LEVELS)}"
                 for i, e in enumerate(forecasts) if FIELD in e and e[FIELD] not in LEVELS]
    return problems


def for_build(question_set, run_rows, rating_rows, forecasts):
    """The pooled rating per entry number for a build, from a ratings file's
    rows; exits when the ratings are not every member's ratings of exactly
    these pooled entries."""
    rating_rows = [r for r in rating_rows if r["question_set"] == question_set["question_set"]]
    members = list(dict.fromkeys(r["key"] for r in run_rows))
    by_member = {r["key"]: r for r in rating_rows}
    missing = [m for m in members if m not in by_member]
    extra = sorted(set(by_member) - set(members))
    if missing or extra:
        sys.exit("not built: the ratings are not the run's members'"
                 + (f"; no ratings from {', '.join(missing)}" if missing else "")
                 + (f"; ratings from {', '.join(extra)}, not in the run" if extra else ""))
    want = fingerprint(forecasts)
    stale = [m for m in members if by_member[m]["pooled_sha256"] != want]
    if stale:
        sys.exit(f"not built: the ratings from {', '.join(stale)} are for other pooled predictions than this run's. "
                 "Rate this run (python -m leap rate).")
    entry_ids = list(numbered(forecasts))
    for m in members:
        _, problems = clean_ratings({k: {FIELD: v} for k, v in by_member[m]["ratings"].items()}, entry_ids)
        if problems:
            sys.exit(f"not built: the ratings from {m} are incomplete ({'; '.join(problems[:5])})")
    return pool({m: by_member[m]["ratings"] for m in members}, entry_ids)


# ── asking ───────────────────────────────────────────────────────────────────

def members_of(rows):
    """The run's members, in the run's order, from its rows."""
    out = {}
    for r in rows:
        out.setdefault(r["key"], {"key": r["key"], "label": r["label"], "model": r["model"]})
    return list(out.values())


def ask(member, question_set, forecasts, run_rows, *, retries=1, harness_run=None, env=None):
    """One member's ratings of every pooled entry, asked again (up to
    `retries` times) while any is missing. -> one row."""
    from fri_forecaster import baseline

    entry_ids = list(numbered(forecasts))
    rationales = {r["question_id"]: r["rationale"] for r in run_rows if r["key"] == member["key"]}
    prompt = build_prompt(question_set, forecasts, rationales)
    answer_tool = tool(entry_ids)
    base = os.environ.get("LEAP_PI_DIR") or os.path.join(tempfile.gettempdir(), "leap-pi")
    attempts, usage = 0, []
    while True:
        attempts += 1
        res = baseline.run(member["model"], prompt,
                           workdir=os.path.join(base, f"{member['key']}-rate-{time.time_ns()}"),
                           cell_schema=cell_schema(entry_ids), key_fields=["entry"], allowed_keys=entry_ids,
                           submit_cells=answer_tool, submit_forecast=answer_tool, env=env, harness_run=harness_run)
        usage.append(res.get("usage") or {})
        ratings, problems = clean_ratings(res.get("cells"), entry_ids)
        if not problems:
            break
        if attempts > retries:
            raise RuntimeError(f"incomplete confidence ratings after {attempts} attempt(s): {len(ratings)}/"
                               f"{len(entry_ids)} entries ({'; '.join(problems[:5])}; trace {res.get('trace')})")
        print(f"  retry  {member['label']:16} attempt {attempts}: {len(ratings)}/{len(entry_ids)} ratings", flush=True)
    return {"run_id": run_rows[0]["run_id"], "rated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "benchmark": question_set["benchmark"], "question_set": question_set["question_set"],
            "condition": config.CONDITION, "model": member["model"], "key": member["key"], "label": member["label"],
            "ratings": ratings, "pooled_sha256": fingerprint(forecasts),
            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
            "call": {"usage": usage, "cost_usd": round(sum(u.get("cost_usd") or 0 for u in usage), 6),
                     "attempts": attempts, "prompt": prompt}}


def main(args, harness_run=None):
    with open(args.questions, encoding="utf-8") as f:
        question_set = json.load(f)
    run_rows = [r for r in run.load_rows(args.run) if r["question_set"] == question_set["question_set"]]
    if not run_rows:
        sys.exit(f"{args.run}: no rows for question set {question_set['question_set']}")
    forecasts, short = build.pool(question_set, run_rows)
    if short:
        sys.exit(f"not rated: {len(short)} entries lack a member, so there is no pooled prediction to rate. "
                 "Ask again first (run --resume).")
    members = members_of(run_rows)
    if args.models:
        want = [m.strip() for m in args.models.split(",")]
        by = {m["key"]: m for m in members} | {m["label"]: m for m in members}
        unknown = [w for w in want if w not in by]
        if unknown:
            sys.exit(f"not in the run: {', '.join(unknown)} (the run has {', '.join(m['key'] for m in members)})")
        members = [by[w] for w in want]
    path = os.path.join(args.out, f"{Path(args.run).stem}.ratings.jsonl")
    if os.path.exists(path):
        have = run.load_rows(path)
        want = fingerprint(forecasts)
        if any(r["pooled_sha256"] != want for r in have):
            sys.exit(f"{path} rates other pooled predictions than this run's. Move it aside to rate again.")
        done = {r["key"] for r in have}
        members = [m for m in members if m["key"] not in done]
        if not members:
            print(f"{path}: every selected member has already rated")
            return 0
    if args.dry_run:
        m = members[0]
        print(build_prompt(question_set, forecasts,
                           {r["question_id"]: r["rationale"] for r in run_rows if r["key"] == m["key"]}))
        return 0
    os.makedirs(args.out, exist_ok=True)
    env = None
    if harness_run is None:
        from fri_forecaster import keys
        from fri_forecaster.tool_cli import SEARCH_ENV, SEARCH_KEYS, search_name
        call = next((r["call"] for r in run_rows if r.get("call")), None) or {}
        search = call.get("search") or search_name()      # the run's search backend
        key = SEARCH_KEYS.get(search)
        if key and key not in keys.load_keys() and not args.allow_ungrounded:
            sys.exit(f"{key} is not set. Set it or pass --allow-ungrounded.")
        env = {SEARCH_ENV: search}
    print(f"LEAP {question_set['question_set']} / {FIELD}: {len(forecasts)} entries, {len(members)} model(s): "
          f"{', '.join(m['label'] for m in members)}", flush=True)
    lock, failed, spent = threading.Lock(), [], 0.0

    def one(member):
        row = ask(member, question_set, forecasts, run_rows, retries=args.retries, harness_run=harness_run, env=env)
        with lock, open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return row

    with cf.ThreadPoolExecutor(max_workers=args.workers) as pool_:
        futures = {pool_.submit(one, m): m for m in members}
        for fut in cf.as_completed(futures):
            m = futures[fut]
            try:
                row = fut.result()
            except Exception as exc:
                failed.append(m["label"])
                print(f"  FAILED {m['label']:16} {type(exc).__name__}: {str(exc)[:300]}", flush=True)
                continue
            spent += row["call"]["cost_usd"]
            counts = ", ".join(f"{sum(v == level for v in row['ratings'].values())} {level}" for level in LEVELS)
            print(f"  done   {m['label']:16} {len(row['ratings'])} ratings ({counts}), ${row['call']['cost_usd']:.2f}",
                  flush=True)
    print(f"{path}: {len(members) - len(failed)} of {len(members)} calls, ${spent:.2f}"
          + (f"; FAILED: {', '.join(failed)}" if failed else ""), flush=True)
    return 1 if failed else 0
