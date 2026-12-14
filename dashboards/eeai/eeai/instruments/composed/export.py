"""The composed instrument's part of the download: the files under composed/ in eeai-data.zip.

    README.md          what is in here
    quantiles.csv      one line per quantile set a model gave: run, model, component, year, scenario, q05..q95
    probabilities.csv  each model's scenario probabilities
    rationales.csv     each model's rationale per group
    summary.json       the simulation's summaries of every outcome, with the diagnostics
    components.json    the definition (industries, occupations, components)
    runs/<run>.jsonl   the run file: every row, with each call's prompt, searches and page reads

The 2025 record (data/baselines.csv) is left out: it holds totals
tabulated from IPUMS CPS, which may need IPUMS's permission to publish
(see the README).
"""
import json

from dashboard import download

from ... import config
from . import spec as M

QUANTILE_COLUMNS = ["run_id", "run_date", "model", "model_id", "component", "year", "scenario", "q05", "q25", "q50", "q75", "q95"]
README = """# EEAI composed instrument: the data

{note}A panel of frontier AI models forecasts the components of an
accounting model of the US economy ({industries} industries, {occupations} occupation groups),
each as five quantiles, for {scenarios} AI progress scenarios. The page's detailed
forecasts are computed from the components by the model's identities in
{worlds:,} simulated worlds per scenario and model, every component drawn
independently (so intervals understate uncertainty). Run {run_id}; models: {models}.
"""


def files(sim, rows=(), path=None):
    """One run's simulation (run_id, summary), its rows and its file of answers -> [(name, text or path)] for the download."""
    run_id, s = sim
    spec = M.load()
    q, probs, why = [], [], []
    for r in rows:
        for y, by in (r.get("forecasts") or {}).items():
            for scen, v in by.items():
                q.append([r["run_id"], r["run_date"], r["label"], r["model"], r["question_id"], y, scen,
                          *(v[k] for k in ("q05", "q25", "q50", "q75", "q95"))])
        call = r.get("call") or {}
        for scen, p in (call.get("scenario_probabilities") or {}).items():
            probs.append([r["run_id"], r["label"], r["model"], scen, p])
        for g, text in (call.get("rationales") or {}).items():
            why.append([r["run_id"], r["label"], r["model"], g, text])
    note = "PLACEHOLDER DATA: these numbers are made up to show the layout.\n\n" if s.get("synthetic") else ""
    out = [("README.md", README.format(note=note, worlds=s["worlds"], run_id=run_id, models=", ".join(s["systems"]),
                                         industries=len(spec["industries"]), occupations=len(spec["occupations"]),
                                         scenarios=len(M.scenario_ids(spec)))),
             ("quantiles.csv", download.csv_text(QUANTILE_COLUMNS, q)),
             ("probabilities.csv", download.csv_text(["run_id", "model", "model_id", "scenario", "percent"], probs)),
             ("rationales.csv", download.csv_text(["run_id", "model", "model_id", "group", "rationale"], why)),
             ("summary.json", json.dumps(s, ensure_ascii=False, indent=1)),
             ("components.json", config.COMPONENTS)]
    if path and path.exists():
        out.append((f"runs/{run_id}.jsonl", path))
    return out
