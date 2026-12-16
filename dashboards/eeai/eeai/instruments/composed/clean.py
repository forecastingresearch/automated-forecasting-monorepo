"""The composed instrument's inputs and answers: the 2025 values it offers, and the cleaning of what comes back.

An answer is checked value by value. What does not pass is left out and named,
never repaired.
"""
import csv
import math

from ... import config
from . import spec as M


def load_baselines(path=None):
    """data/baselines.csv -> {id: {value, source, vintage}}; {} when it is not there yet.
    Ids are baseline component ids (base.N0.construction) or official totals (official.nominal_gdp)."""
    path = path or config.COMPOSED_BASELINES
    try:
        with open(path, encoding="utf-8", newline="") as f:
            return {r["id"]: {"value": float(r["value"]), "source": r.get("source") or "", "vintage": r.get("vintage") or ""}
                    for r in csv.DictReader(f)}
    except FileNotFoundError:
        return {}


def _g(v):
    """A 2025 value as the workspace's README shows it."""
    return f"{v:,.6g}" if abs(v) < 1e6 else f"{v:,.0f}"


def _number(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def clean_cell(spec, component, raw, pairs):
    """A component's raw answer -> (forecasts {year: {scenario: {q..}}}, problems). Keeps exactly the
    (year, scenario) pairs asked; a set with a value missing, not a number, outside the component's bounds,
    or not strictly increasing is left out and named in `problems`, never repaired."""
    given = raw.get("forecasts") if isinstance(raw, dict) else None
    given = given if isinstance(given, dict) else {}
    out, problems = {}, []
    for y, s in pairs:
        by_s = given.get(y) if isinstance(given.get(y), dict) else {}
        cell = by_s.get(s) if isinstance(by_s.get(s), dict) else None
        if cell is None:
            problems.append(f"{y}/{s}: missing")
            continue
        vals = [_number(cell.get(k)) for k in spec["quantiles"]]
        if any(v is None for v in vals):
            problems.append(f"{y}/{s}: a quantile is missing or not a number")
        elif not all(M.bounds_ok(component, v) for v in vals):
            problems.append(f"{y}/{s}: outside the bounds of {component['unit']}: {vals}")
        elif any(b <= a for a, b in zip(vals, vals[1:])):
            problems.append(f"{y}/{s}: quantiles not strictly increasing {vals}")
        else:
            out.setdefault(y, {})[s] = dict(zip(spec["quantiles"], vals))
    return out, problems


def clean_probabilities(spec, answer):
    """-> (probabilities or None, problems). Kept as given when within one point of 100."""
    raw = (answer or {}).get("scenario_probabilities")
    vals = {s: _number((raw or {}).get(s)) if isinstance(raw, dict) else None for s in M.scenario_ids(spec)}
    if any(v is None or not 0 <= v <= 100 for v in vals.values()):
        return None, ["scenario_probabilities: missing or out of range"]
    if abs(sum(vals.values()) - 100) > 1:
        return None, [f"scenario_probabilities: sum to {sum(vals.values()):g}, not 100"]
    return vals, []
