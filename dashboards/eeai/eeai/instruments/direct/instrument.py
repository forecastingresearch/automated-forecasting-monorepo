"""The direct instrument: survey formatting helpers and answer cleaning.

One workspace call per model answers everything (eeai/instruments/direct/workspace.py):
the AI progress questions (the probability of each AI scenario and three short items)
and every economic question, unconditionally and under each scenario, at every date
still ahead (the survey's 2030 and 2050, and the nearer dates FRI added), with a
rationale per question as the survey asks.

Every answer is in the question's unit, percentages as numbers of percent.
"""
import math

from . import questions as S


def _percentile_words(ps):
    return {("p50",): "the 50th percentile", S.PERCENTILES: "the 10th, 50th and 90th percentiles"}[tuple(ps)]


def _asks(survey, q):
    """One line saying which values the question wants."""
    by = {}
    for s in S.scenario_ids(survey):
        by.setdefault(_percentile_words(S.percentiles(q, s)), []).append(s)
    parts = [f"{words} for {', '.join(scen)}" for words, scen in by.items()]
    return "Asked: " + "; ".join(parts) + "."


def _history_lines(series):
    if not series:
        return "none"
    return "\n".join(f"{d}: {v:g}" for d, v in series)


# ── cleaning ─────────────────────────────────────────────────────────────────

def _number(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def clean_cell(survey, question, raw, today=None):
    """A question's raw answer -> (forecasts, rationale, problems). Keeps
    exactly the values asked for (at `today`: the dates still ahead); a value that is missing, not a number,
    outside the question's bounds, or out of order (p10 <= p50 <= p90) is
    left out and named in `problems`, never repaired."""
    problems, out = [], {}
    given = raw.get("forecasts") if isinstance(raw, dict) else None
    given = given if isinstance(given, dict) else {}
    lo, hi = question["bounds"]
    for h in S.horizons(question, today):
        for s in S.scenario_ids(survey):
            cell = (given.get(h["id"]) or {}).get(s) if isinstance(given.get(h["id"]), dict) else None
            cell = cell if isinstance(cell, dict) else {}
            vals = {}
            for p in S.percentiles(question, s):
                v = _number(cell.get(p))
                if v is None:
                    problems.append(f"{h['id']}/{s}/{p}: missing")
                elif not lo <= v <= hi:
                    problems.append(f"{h['id']}/{s}/{p}: {v:g} is outside [{lo:g}, {hi:g}]")
                else:
                    vals[p] = v
            order = [vals[p] for p in S.PERCENTILES if p in vals]
            if order != sorted(order):
                problems.append(f"{h['id']}/{s}: percentiles out of order {order}")
                vals = {}
            if vals:
                out.setdefault(h["id"], {})[s] = vals
    rationale = raw.get("rationale") if isinstance(raw, dict) else None
    return out, rationale if isinstance(rationale, str) and rationale.strip() else None, problems


def clean_part1(survey, answer):
    """-> (part1, problems). A set of percentages that should sum to 100 is
    kept as given when it is within one point of it, and refused otherwise."""
    out, problems = {}, []
    for p in survey["part1"]:
        raw = (answer or {}).get(p["id"])
        if p["kind"] in ("probabilities", "allocation"):
            vals = {f: _number((raw or {}).get(f)) if isinstance(raw, dict) else None for f in p["fields"]}
            if any(v is None or not 0 <= v <= 100 for v in vals.values()):
                problems.append(f"{p['id']}: missing or out of range")
            elif abs(sum(vals.values()) - p["sum"]) > 1:
                problems.append(f"{p['id']}: sums to {sum(vals.values()):g}, not {p['sum']}")
            else:
                out[p["id"]] = vals
        else:
            v = _number(raw)
            if v is None or not 0 <= v <= 100:
                problems.append(f"{p['id']}: missing or out of range")
            else:
                out[p["id"]] = v
    return out, problems
