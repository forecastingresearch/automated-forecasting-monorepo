"""The direct instrument's forecasts: its runs' answers, and the panel's ensemble of them.

forecasts() gives every question's forecasts in the page's shape,
{date: {scenario: {p10, p50, p90}}}, for the ensemble and for each LLM. The
ensemble is taken within a run, of each value on its own: of the medians, and
of the 10th and of the 90th percentiles.
"""
import statistics

from ... import runs as R
from fri_forecaster import panel as forecaster_panel

from . import questions as S


def labels(survey=None):
    """The instrument versions whose runs this module reads: the current one and those it continues."""
    return S.instruments(survey or S.load())


def forecasts(survey, runs):
    """[(run_id, rows)] -> {question id: [one entry per run that answered it, oldest first]}.
    An entry: {run_id, date, ensemble, models: {LLM: its forecasts}, rows}."""
    out = {q["id"]: [] for q in survey["questions"]}
    for run_id, rows in runs:
        by_q = {}
        for r in rows:
            by_q.setdefault(r["question_id"], []).append(r)
        for q in survey["questions"]:
            answers = by_q.get(q["id"], [])
            ens = ensemble(survey, q, answers)
            if ens:
                out[q["id"]].append({"run_id": run_id, "date": rows[0]["run_date"], "ensemble": ens,
                                     "models": {r["label"]: r["forecasts"] for r in answers}, "rows": answers})
    return out


def _median(values):
    values = [v for v in values if v is not None]
    return round(statistics.median(values), 4) if values else None


def _weights_by_label(panel_meta, labels):
    ordered = list(dict.fromkeys(labels))
    weights = forecaster_panel.member_weights([{"label": lbl} for lbl in ordered], panel_meta)
    return dict(zip(ordered, weights))


def ensemble(survey, question, rows, panel_meta=None):
    """{horizon: {scenario: {percentile: ensemble value}}} for one run's rows of one question.

    Rule B runs aggregate via H=5 ECI-gap weighted mean; legacy pre-Rule-B runs
    retain their historical unweighted median.
    """
    if panel_meta is None and rows:
        panel_meta = next((r.get("panel") for r in rows if r.get("panel")), None)
    weighted = R.is_eci_weighted(panel_meta)
    wmap = _weights_by_label(panel_meta, [r["label"] for r in rows]) if weighted and rows else None
    out = {}
    for h, s, p in S.asked(survey, question):
        vals = [((r["forecasts"].get(h) or {}).get(s) or {}).get(p) for r in rows]
        if weighted and wmap is not None:
            raw = forecaster_panel.weighted_mean(vals, weights=[wmap[r["label"]] for r in rows])
            v = round(raw, 4) if raw is not None else None
        else:
            v = _median(vals)
        if v is not None:
            out.setdefault(h, {}).setdefault(s, {})[p] = v
    return out


def part1(survey, calls, panel_meta=None):
    weighted = R.is_eci_weighted(panel_meta)
    wmap = _weights_by_label(panel_meta, [label for label, _ in calls]) if weighted and calls else None
    out = {}
    for p in survey["part1"]:
        answers = {label: c["part1"][p["id"]] for label, c in calls if p["id"] in c["part1"]}
        if p["kind"] in ("probabilities", "allocation"):
            if answers:
                if weighted and wmap is not None:
                    ws = [wmap[lbl] for lbl in answers]
                    ens = {}
                    for f in p["fields"]:
                        raw = forecaster_panel.weighted_mean([a.get(f) for a in answers.values()], weights=ws)
                        ens[f] = round(raw, 4) if raw is not None else None
                else:
                    ens = {f: _median([a.get(f) for a in answers.values()]) for f in p["fields"]}
            else:
                ens = None
            # Rescale shares so rounding preserves the exact target sum (100).
            if ens:
                total = sum(v for v in ens.values() if v is not None)
                if total:
                    ens = {f: (round(v * p["sum"] / total, 2) if v is not None else None) for f, v in ens.items()}
        else:
            if weighted and wmap is not None and answers:
                raw = forecaster_panel.weighted_mean(list(answers.values()),
                                                     weights=[wmap[lbl] for lbl in answers])
                ens = round(raw, 4) if raw is not None else None
            else:
                ens = _median(list(answers.values()))
        out[p["id"]] = {"title": p["title"], "kind": p["kind"], "ensemble": ens, "models": answers}
    return out
