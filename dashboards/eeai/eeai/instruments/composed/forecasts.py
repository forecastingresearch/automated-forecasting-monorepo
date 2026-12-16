"""The composed instrument's forecasts: the page's detailed forecasts.

A detailed forecast is one the page builds up from parts instead of asking
for it directly: real GDP growth is computed from each industry's forecast
output and prices (identities.compute). This module takes the simulation's
summary of one run (simulate.py writes simulation.json in the run's folder) and
returns what the GDP growth question's dialog draws -- the `detailed` field
build.py puts on that question:

    ensemble, by_model   GDP growth by date and scenario, in the survey's own
                         cell shape {date: {scenario: {p10, p50, p90}}}, so the
                         page's charts and tables take it as they are
    sectors              each industry's growth and contribution to GDP growth: the
                         ensemble's cells, and each model's medians
    diagram              the medians the "how it's built" diagram shows
    rationales           each model's rationale for each industry's output
    probabilities        each model's scenario probabilities, which weight its
                         unconditional forecast
    human                the forecast restated as the human survey asked it

Pure: takes the summary and the run's rows, calls nothing, needs no numpy.
"""
import json

from ... import config, runs as R
from . import spec as M


def scenarios():
    """The instrument's own AI scenarios, in full."""
    return M.load()["scenarios"]


def labels():
    """The instrument versions whose runs this module reads."""
    return [M.load()["instrument"]]


def load_sims(root, runs):
    """[(run_id, summary)] of the composed `runs` ([(run_id, rows)] under `root`) that have been simulated,
    oldest first. Names the ones that have not."""
    out = []
    for run_id, _ in runs:
        path = R.simulation_path(root or config.RUNS, run_id)
        if path.is_file():
            out.append((run_id, json.loads(path.read_text(encoding="utf-8"))))
        else:
            print(f"run {run_id} is left out: it has not been simulated (python3 -m eeai simulate {run_id})")
    return out


def check_publishable(sims, root=None, runs=()):
    """Raise ValueError unless every summary is real (not synthetic), from the panel (not a
    `--model` test), complete (no model skipped) and up to date: made from the run's
    answers as they are now. runs: [(run_id, rows)], the composed runs under `root`."""
    rows_of = dict(runs)
    for run_id, s in sims:
        if s.get("synthetic"):
            raise ValueError(f"EEAI publication: the simulation of {run_id} is synthetic")
        if s.get("off_panel"):
            raise ValueError(f"EEAI publication: the simulation of {run_id} is of a test of one model "
                             "outside the panel (run --model)")
        if s.get("skipped") or not s.get("systems"):
            raise ValueError(f"EEAI publication: the simulation of {run_id} is incomplete "
                             f"(skipped: {', '.join(s.get('skipped') or {}) or 'every model'})")
        # Simulations made before December 2026 have no fingerprint: only their models are compared.
        again = f"simulate it again (python3 -m eeai simulate {run_id})"
        if "answers_sha256" in s and s["answers_sha256"] != R.fingerprint(R.answers_path(root or config.RUNS, run_id)):
            raise ValueError(f"EEAI publication: the answers of {run_id} changed after it was simulated: {again}")
        if {r["label"] for r in rows_of.get(run_id, [])} != set(s["systems"]):
            raise ValueError(f"EEAI publication: the simulation of {run_id} is not of the models that answered: {again}")


def conditions(summary):
    """The forecasts a simulation has: the unconditional one, then one per scenario, in the instrument's order."""
    return [M.UNCONDITIONAL] + [sc for sc in M.scenario_ids(M.load()) if sc in summary["summaries"].get("ensemble", {})]


def _num(v, places=3):
    return None if v is None else round(v, places)


class _Reader:
    """Reads one summary's cells: a cell is one year's values, one per percentile in `percentiles`."""

    def __init__(self, summary):
        if "percentiles" not in summary:
            raise ValueError(f"the simulation of {summary.get('run_id')} predates the 10th and 90th "
                             "percentiles: simulate the run again")
        self.pcts = summary["percentiles"]
        self.years = [str(y) for y in summary["years"]]
        self.base = self.years[0]
        self.scenarios = conditions(summary)

    def at(self, cell, p):
        return cell[self.pcts.index(p)]

    def survey_cell(self, cell):
        """One year's values -> the survey's {p10, p50, p90}, or None when there is no median (2025's growth)."""
        if cell is None or self.at(cell, 50) is None:
            return None
        return {f"p{p}": _num(self.at(cell, p)) for p in (10, 50, 90)}

    def by_date(self, per_scenario, outcome):
        """{scenario: {outcome: [cell per year]}} -> {date: {scenario: survey cell}}, 2025 left out."""
        out = {}
        for sc in self.scenarios:
            for year, cell in zip(self.years, (per_scenario.get(sc) or {}).get(outcome) or []):
                c = self.survey_cell(cell)
                if year != self.base and c:
                    out.setdefault(year, {})[sc] = c
        return out


def _rationales(rows, industries):
    """{model: {scenario: {industry: text}}}: each model's rationale for an industry's output (real value
    added, its price and labor productivity, asked together), from the first row of its call."""
    out = {}
    for row in rows:
        for key, text in ((row.get("call") or {}).get("rationales") or {}).items():
            parts = key.split(".")                      # why.<scenario>.<block>[.<industry>], or why.base
            if len(parts) == 4 and parts[2] == "output" and parts[3] in industries:
                out.setdefault(row["label"], {}).setdefault(parts[1], {})[parts[3]] = text
    return out


def gdp(sim, rows=(), history=(), horizons=None):
    """One simulation summary (run_id, summary) and its run's rows -> GDP growth's `detailed` field (module docstring).
    history: the question's annual record [(date, value)]; its 2025 point restates the forecast for
    the survey's 2030 window. horizons: the question's dates, which must be the model's."""
    run_id, s = sim
    spec = M.load()
    r = _Reader(s)
    years = r.years[1:]
    if horizons is not None and list(horizons) != years:
        raise ValueError(f"the composed instrument's years {years} are not the question's {list(horizons)}")
    summaries = s["summaries"]
    ens = summaries.get("ensemble") or {}
    industries = [i["id"] for i in spec["industries"]]

    def sector(per_scenario, full):
        """{scenario: {"growth"|"contribution": [per industry: [per year: a cell, or the median]]}}."""
        out = {}
        for sc in r.scenarios:
            got = per_scenario.get(sc)
            if not got:
                continue
            out[sc] = {name: [[(r.survey_cell(cell) if full else _num((r.survey_cell(cell) or {}).get("p50")))
                               for cell in rows[1:]] for rows in got[outcome]]
                       for name, outcome in (("growth", "sector_growth"), ("contribution", "sector_contribution"))}
        return out

    return {
        "run_id": run_id, "date": s["run_date"], "synthetic": bool(s.get("synthetic")),
        "models": s["systems"], "skipped": s.get("skipped") or {}, "worlds": s["worlds"], "years": years,
        "industries": [{"id": i["id"], "name": i["name"]} for i in spec["industries"]],
        "ensemble": r.by_date(ens, "gdp_growth"),
        "by_model": {label: r.by_date(summaries[label], "gdp_growth") for label in s["systems"]},
        "sectors": {"ensemble": sector(ens, True),
                    "models": {label: sector(summaries[label], False) for label in s["systems"]}},
        # Medians, one per year with 2025 first (the real GDP index is 1 then; nominal GDP is the record's).
        "diagram": {sc: {"gdp_index": [_num(r.at(c, 50)) for c in by["gdp_index"]],
                         "nominal_gdp": [_num(r.at(c, 50), 2) for c in by["nominal_gdp"]]}
                    for sc, by in ens.items()},
        "rationales": _rationales(rows, set(industries)),
        "probabilities": s.get("probabilities") or {},
        "human": human_windows(r, ens, dict(history).get("2025-01-01")),
    }


# The outcomes the page can show: question id -> how its `detailed` field is made.
OUTCOMES = {"gdp_growth": gdp}


def forecast(question, sim, rows=(), history=(), horizons=None):
    return OUTCOMES[question](sim, rows, history, horizons)


def human_windows(r, ens, growth_2025):
    """The ensemble's forecast restated for the human survey's GDP question, for each scenario.

    The experts were asked for real GDP growth annualized over five years, "between the beginning
    of 2025 and the beginning of 2030" (and of 2045 and 2050). Its resolution compounds the annual
    growth rates of 2025 to 2029 (and of 2045 to 2049): growth from 2024's level to 2029's.

    2030 is exact: the model's real GDP index G is 1 in 2025, so that window's growth factor is
    (1 + 2025's published growth) * G in 2029, annualized. The step is increasing, so each
    percentile of G gives the same percentile of the window. Without 2025's figure it is left out.
    2050 is approximate: the model's nearest window is 2046 to 2050, one year later than the survey's.
    """
    out = {"2030": {}, "2050": {}, "growth_2025": growth_2025}
    i2029, i2050 = r.years.index("2029"), r.years.index("2050")
    for sc in r.scenarios:
        by = ens.get(sc)
        if not by:
            continue
        if growth_2025 is not None:
            window = [None if g is None else (((1 + growth_2025 / 100) * g) ** (1 / 5) - 1) * 100
                      for g in by["gdp_index"][i2029]]
            out["2030"][sc] = r.survey_cell(window)
        out["2050"][sc] = r.survey_cell(by["gdp_growth"][i2050])
    return out
