#!/usr/bin/env python3
"""Count the calls in which a model was shown, or read, a page that publishes
answers to the survey's own questions. Reads run logs; changes nothing.

    python code/audit_self_lookup.py results/conditional_runs_combined/2026-12-04T1200Z.jsonl
    python code/audit_self_lookup.py --json results/runs/*.jsonl

The pages are the ones experiments/airo.toml's self-lookup guard names
(`url_block_patterns` of the pooled conditions: LEAP's results, AIRO's own
forecasts); --patterns audits against another list. A row's `evidence` holds
every search result its call was given and every page it asked for, so the
count is exact for the URLs and titles, and it is the same test the guard
applies (fri_forecaster.tools.is_blocked, BLOCK_TITLES).

Per run, per model and per condition, of the calls:
    shown    a search returned at least one such page (its title and snippet);
    read     read_page returned the text of one;
    refused  read_page was asked for one and returned no text (the guard, or
             a page that failed to load);
    quoted   a search result on some OTHER page names LEAP or AIRO in its
             title or snippet. No URL guard stops this; it is counted so the
             size of what is left can be seen.

On a guarded call `shown` and `read` must be zero. --fail-on-guarded exits 1
when a call whose rows carry a guard was shown or read a page that its own
guard names, which would mean the guard did not hold.
"""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from redlines import experiments                                   # noqa: E402
from redlines.tools import BLOCK_TITLES, is_blocked                # noqa: E402

# LEAP or AIRO by name in a third party's title or snippet.
MENTION = re.compile(r"\bLEAP\b|Longitudinal Expert AI Panel|\bAIRO\b|"
                     r"Automated Artificial Intelligence Risk Outlook")
KINDS = ("shown", "read", "refused", "quoted")


def compiled(raw):
    return [re.compile(p.strip(), re.I) for p in re.split(r"[\n,]", raw or "") if p.strip()]


def default_patterns():
    airo = experiments.load("airo")
    guards = {c["url_block_patterns"] for c in airo["conditions"].values() if c["pooled"]}
    if len(guards) != 1 or not next(iter(guards)):
        raise SystemExit("experiments/airo.toml: the pooled conditions share no URL guard; give --patterns")
    return guards.pop()


def call_flags(evidence, patterns):
    """{kind: [urls]} for one call's evidence."""
    out = {k: [] for k in KINDS}
    for e in evidence or []:
        result = e.get("result") if isinstance(e.get("result"), dict) else {}
        if e.get("tool") == "web_search":
            for r in result.get("results") or []:
                url, title = r.get("url") or "", r.get("title") or ""
                if is_blocked(url, patterns) or any(t in title for t in BLOCK_TITLES):
                    out["shown"].append(url)
                elif MENTION.search(title) or MENTION.search(r.get("content") or ""):
                    out["quoted"].append(url)
        elif e.get("tool") == "read_page":
            url = (e.get("args") or {}).get("url") or ""
            if is_blocked(url, patterns) or is_blocked(result.get("url"), patterns):
                out["read" if result.get("text") else "refused"].append(url)
    return out


def audit(paths, raw_patterns):
    """[{run, calls, by_model, by_condition, urls, guard_breaches}] for the logs."""
    patterns = compiled(raw_patterns)
    reports = []
    for path in paths:
        seen, breaches = set(), []
        by = {"model": defaultdict(Counter), "condition": defaultdict(Counter)}
        urls = {k: Counter() for k in KINDS}
        with open(path) as f:
            for line in f:
                if not line.strip():
                    continue
                r = json.loads(line)
                cid = r.get("call_id")
                if cid is None or cid in seen:   # a call's evidence repeats on each of its rows
                    continue
                seen.add(cid)
                flags = call_flags(r.get("evidence"), patterns)
                guard = r.get("url_block_patterns")
                own = call_flags(r.get("evidence"), compiled(guard)) if guard else None
                if own and (own["shown"] or own["read"]):
                    breaches.append({"call_id": cid, "urls": sorted(set(own["shown"] + own["read"]))})
                keys = (("model", r.get("label") or r.get("model") or "?"),
                        ("condition", (r.get("condition") or r.get("variant") or "none")
                         + (" (guarded)" if guard else "")))
                for dim, key in keys:
                    c = by[dim][key]
                    c["calls"] += 1
                    for k in KINDS:
                        c[k] += bool(flags[k])
                for k in KINDS:
                    urls[k].update(set(flags[k]))
        reports.append({"run": Path(path).name, "calls": len(seen),
                        **{f"by_{dim}": {key: {"calls": c["calls"], **{k: c[k] for k in KINDS}}
                                         for key, c in sorted(rows.items())} for dim, rows in by.items()},
                        "urls": {k: dict(c.most_common()) for k, c in urls.items()},
                        "guard_breaches": breaches})
    return reports


def render(report, top=8):
    lines = [f"== {report['run']}: {report['calls']} calls"]
    for dim in ("model", "condition"):
        for key, c in report[f"by_{dim}"].items():
            lines.append(f"  {dim:9} {key:32} calls {c['calls']:3}  " +
                         "  ".join(f"{k} {c[k]:3}" for k in KINDS))
    for k in ("read", "shown"):
        for url, n in list(report["urls"][k].items())[:top]:
            lines.append(f"  {k:5} in {n:2} calls  {url}")
    for b in report["guard_breaches"]:
        lines.append(f"  GUARD DID NOT HOLD  {b['call_id']}  {' '.join(b['urls'])}")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("logs", nargs="+", type=Path, help="run logs (.jsonl) whose rows carry `evidence`")
    ap.add_argument("--patterns", help="regexes separated by commas or newlines (default: airo.toml's guard)")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    ap.add_argument("--fail-on-guarded", action="store_true",
                    help="exit 1 if a guarded call was shown or read a page its own guard names")
    args = ap.parse_args(argv)
    raw = args.patterns if args.patterns is not None else default_patterns()
    try:
        experiments.check_patterns(raw)
    except re.error as e:
        ap.error(f"bad pattern: {e}")
    reports = audit(args.logs, raw)
    print(json.dumps(reports, indent=1) if args.json else "\n".join(render(r) for r in reports))
    return 1 if args.fail_on_guarded and any(r["guard_breaches"] for r in reports) else 0


if __name__ == "__main__":
    sys.exit(main())
