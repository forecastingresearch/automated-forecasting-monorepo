"""The run files -> the page's data (window.__EEAI__) and the page.

    python3 -m eeai build                       # eeai/results/runs -> eeai/site/ (index.html, eeai-data.zip, web/)
    python3 -m eeai build --runs DIR --site DIR # other run files, another folder
    python3 -m eeai build --out FILE            # only the page (and the download beside it)

The site folder is self-contained: any static web server can serve it.

Pure: reads eeai/data and the run files, calls nothing. The ensemble is the
median across the panel of each value on its own -- of the medians, and of the
10th and of the 90th percentiles -- within a run. A run's rows are the ones
under the current instrument or one it continues (survey.instruments).

A question is asked at several dates. The page shows, for each date, the
forecast of the latest run that asked about it: a run stops asking once a
date has passed, so a past date keeps its last forecast. A stored question resolution supplies the observed outcome.

The page is assembled from eeai/web/ by the dashboard kit (packages/dashboard).
"""
import io
import json
import statistics
from pathlib import Path

from fri_forecaster import panel as forecaster_panel

from . import config, export
from .instruments.direct import questions as S
from .outcomes import past_values

# The questions the page builds up from parts: id -> how (eeai/model/detailed.py).
DETAILED = {"gdp_growth": "gdp"}


def load_runs(runs_dir=None, instrument=None):
    """[(run_id, rows)] oldest first, rows under `instrument` (a name or a list of names) only."""
    instrument = [instrument] if isinstance(instrument, str) else instrument
    runs = []
    for p in sorted(Path(runs_dir or config.RUNS).glob("*.jsonl")):
        # split("\n"), not splitlines(): fetched pages carry U+2028 and the like inside strings.
        rows = [json.loads(line) for line in p.read_text(encoding="utf-8").split("\n") if line.strip()]
        rows = [r for r in rows if instrument is None or r.get("instrument") in instrument]
        if rows:
            runs.append((p.stem, rows))
    return runs


def _asked_at(run_id, run_date):
    """When a run was made, as an ISO time: from its id (2026-11-11T2258Z), else its date."""
    from datetime import datetime
    try:
        return datetime.strptime(run_id, "%Y-%m-%dT%H%MZ").strftime("%Y-%m-%dT%H:%M:00Z")
    except ValueError:
        return f"{run_date}T00:00:00Z"


def _median(values):
    values = [v for v in values if v is not None]
    return round(statistics.median(values), 4) if values else None


def _is_eci_weighted(panel_meta):
    if not isinstance(panel_meta, dict):
        return False
    return (panel_meta.get("rule") == forecaster_panel.RULE_LAB
            or panel_meta.get("set") == forecaster_panel.PANEL_SET_RULE_B
            or bool(panel_meta.get("weighting")))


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
    weighted = _is_eci_weighted(panel_meta)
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


def _part1(survey, calls, panel_meta=None):
    weighted = _is_eci_weighted(panel_meta)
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


def build(survey=None, history=None, runs=None, outcomes=None, detailed=None):
    """-> the page's data. detailed: {question id: its detailed forecast (eeai/model/detailed.py)}, for
    the questions the page builds up from parts; such a question opens the detailed dialog even
    without one (it says no model run has been published yet)."""
    outcomes = outcomes or {}
    detailed = detailed or {}
    survey = survey or S.load()
    history = history if history is not None else past_values.history()
    runs = runs if runs is not None else load_runs(instrument=S.instruments(survey))
    scenarios = [{"id": S.UNCONDITIONAL, "label": "Unconditional", "summary": None}] + [
        {"id": s["id"], "label": s["label"], "summary": s["indicators"][0]["text"]} for s in survey["scenarios"]["items"]]
    blob = {"instrument": survey["instrument"], "source": survey["source"], "scenarios": scenarios,
            # The scenarios in full, as the panel reads them: the detailed dialog's Scenarios view.
            "scenario_text": {k: survey["scenarios"].get(k) for k in ("preamble", "items", "footnote")},
            # The human survey's own questions that a panel question is not identical to (as_surveyed false):
            # the detailed dialog quotes one beside the human forecasts it compares with.
            "survey_questions": [{k: sq.get(k) for k in ("id", "title", "stem", "horizons", "details", "unit", "decimals")}
                                 for sq in survey.get("survey_questions", [])
                                 if any(q.get("survey_question") == sq["id"] and not q.get("as_surveyed", True)
                                        for q in survey["questions"])],
            "synthetic": any(r.get("synthetic") for _, rows in runs for r in rows),
            # The zip main() writes beside the page; the "Download data" button's link.
            "download": export.NAME if runs else None,
            "runs": [], "latest": None, "part1": None, "questions": []}
    scenario_rule = survey["scenarios"].get("resolution")
    scenario = outcomes.get(("ai_scenario", "2030", scenario_rule["version"])) if scenario_rule else None
    blob["realized_scenario"] = scenario["value"] if scenario else None
    blob["latest_realized_scenario"] = (scenario.get("revisions") or [scenario])[-1]["value"] if scenario else None
    per_run = []
    for run_id, rows in runs:
        calls = [(r["label"], r["call"]) for r in rows if r.get("call")]
        by_q = {}
        for r in rows:
            by_q.setdefault(r["question_id"], []).append(r)
        per_run.append((run_id, rows[0]["run_date"], by_q, calls))
        blob["runs"].append({"run_id": run_id, "date": rows[0]["run_date"],
                             "models": sorted({r["label"] for r in rows})})
    latest = per_run[-1] if per_run else None
    if latest:
        run_id, run_date, by_q, calls = latest
        panel = next((r.get("panel") for rows in by_q.values() for r in rows if r.get("panel")), None) or {}
        order = [m["label"] for m in panel.get("members") or []]
        labels = sorted({r["label"] for rows in by_q.values() for r in rows},
                        key=lambda x: (order.index(x) if x in order else len(order), x))
        blob["latest"] = {"run_id": run_id, "date": run_date, "models": labels,
                          "panel_snapshot": panel.get("snapshot"),
                          "grounded": all(c.get("grounded") for _, c in calls) if calls else None}
        blob["part1"] = _part1(survey, calls, panel_meta=panel)
    for q in survey["questions"]:
        item = {k: q[k] for k in ("id", "title", "short", "category", "unit", "decimals", "uncertainty", "stem", "details")}
        item["preamble"] = q.get("preamble")
        item["period"] = q.get("period")
        # The human forecasts drawn beside this question's are the survey question's, when it is this one as worded.
        item["survey_question"] = q.get("survey_question", q["id"])
        item["human_question"] = item["survey_question"] if q.get("as_surveyed", True) else None
        # "detailed": built up from parts by the economy model (its dialog shows how); null until a model run is published.
        item["basis"] = "detailed" if q["id"] in DETAILED else None
        item["detailed"] = detailed.get(q["id"])
        item["resolution_text"] = S.resolution_text(q["resolution"])
        series = history.get(q["history"], [])
        item["history"] = [[d, v] for d, v in series]
        item["ensemble"], item["models"], item["series"] = {}, [], []
        asked_on = {}
        forecast_rules = {}
        for run_id, run_date, by_q, _ in per_run:
            ens = ensemble(survey, q, by_q.get(q["id"], []))
            if ens:
                # `models`: each model's own answers in that run, for the tooltips' breakdown.
                item["series"].append({"run_id": run_id, "date": run_date, "at": _asked_at(run_id, run_date),
                                       "ensemble": ens,
                                       "models": {r["label"]: r["forecasts"] for r in by_q.get(q["id"], [])}})
                # Each date keeps the forecast of the latest run that asked about it.
                item["ensemble"].update(ens)
                for horizon in ens:
                    versions = [r.get("resolution_rule") for r in by_q[q["id"]]
                                if horizon in r["forecasts"]]
                    default_rule = q.get("resolution")
                    if None in versions and default_rule and default_rule["version"] != 1:
                        default_rule = q.get("previous_rules", {}).get("1")
                        if default_rule is None:
                            raise ValueError(f"Missing original resolution rule for {q['id']}")
                    rules = [r or default_rule for r in versions]
                    if any(r != rules[0] for r in rules):
                        raise ValueError(f"Mixed resolution rules for {q['id']} in {run_id}")
                    forecast_rules[horizon] = rules[0]
                item["series"][-1]["rule_versions"] = {h: forecast_rules[h]["version"] for h in ens
                                                       if forecast_rules[h]}
                asked_on.update({h: run_date for h in ens})
        # `actual`: the record's value for the date, once there is one -- the
        # outcome its forecast (made on `asked`) is set against.
        item["horizons"] = []
        for h in q["horizons"]:
            rule = forecast_rules.get(h["id"], q.get("resolution"))
            got = outcomes.get((q["id"], h["id"], rule["version"])) if rule else None
            if got and got["rule"] != rule:
                raise ValueError(f"Resolution rule mismatch for {q['id']}")
            item["horizons"].append({"id": h["id"], "text": h["text"], "added": bool(h.get("added")),
                                     "date": f"{h['id']}-01-01", "asked": asked_on.get(h["id"]),
                                     "resolution_rule": rule,
                                     "status": "resolved" if got else ("needs_adjudication" if rule and rule["method"] == "adjudicated" else "awaiting_evidence"),
                                     "actual": {"date": f"{h['id']}-01-01", **got} if got else None})
        if latest:
            rows = next((by_q[q["id"]] for _, _, by_q, _ in reversed(per_run)
                         if any(r["forecasts"] for r in by_q.get(q["id"], []))), [])
            rank = {label: i for i, label in enumerate(blob["latest"]["models"])}
            item["models"] = [{"label": r["label"], "forecasts": r["forecasts"], "rationale": r["rationale"],
                               "problems": r.get("problems") or []}
                              for r in sorted(rows, key=lambda r: rank.get(r["label"], 99))]
        blob["questions"].append(item)
    # Made-up model results make the page placeholder data too (and a publication refuses it).
    blob["synthetic"] = blob["synthetic"] or any(d.get("synthetic") for d in detailed.values())
    return blob


def page(blob):
    """The page's text: eeai/web/'s chunks with the data spliced in."""
    from dashboard import page as kit
    return kit.render(config.PAGE_DIR, {"EEAI": blob})


def _panel_size_complete(panel_meta):
    """True when the panel has all k members, or (for Rule B) all keyed labs
    from the ideal top-k roster with unkeyed seats explicitly recorded."""
    members = panel_meta.get("members") or []
    k = panel_meta.get("k")
    if not members:
        return False
    if len(members) == k:
        return True
    if _is_eci_weighted(panel_meta):
        missing = panel_meta.get("missing_keys") or []
        return bool(missing) and len(members) + len(missing) == k
    return False


def main(args):
    survey = S.load()
    runs = load_runs(args.runs, S.instruments(survey))
    if getattr(args, "publication", False):
        if not runs:
            raise ValueError("EEAI publication requires a completed run")
        questions = {q["id"] for q in survey["questions"]}
        for run_id, rows in runs:
            panel = rows[0]["panel"]
            expected = {(member["label"], q) for member in panel["members"] for q in questions}
            actual = {(row["label"], row["question_id"]) for row in rows}
            if (actual != expected or len(rows) != len(expected)
                    or not _panel_size_complete(panel)
                    or any(row.get("synthetic") or row["run_id"] != run_id for row in rows)):
                raise ValueError(f"EEAI publication requires a complete real panel for {run_id}")
    from dashboard import resolutions
    snapshot_id, histories = resolutions.history(config.RESULTS / "resolutions.sqlite")
    outcomes = resolutions.project(histories)
    baseline, history_bytes = past_values.snapshot()
    history = past_values.read_history(io.StringIO(history_bytes.decode()))
    # The detailed forecasts: the economy model's latest simulation summary (a
    # publication refuses synthetic or incomplete ones, as it does survey runs).
    from .instruments.composed import export as model_export, forecasts as model_detailed
    sims = model_detailed.load_sims(getattr(args, "model_sims", None))
    if getattr(args, "publication", False):
        model_detailed.check_publishable(sims)
    model_runs = getattr(args, "model_runs", None)
    detailed = {}
    if sims:
        for q in survey["questions"]:
            if q["id"] in DETAILED:
                detailed[q["id"]] = getattr(model_detailed, DETAILED[q["id"]])(
                    sims[-1], model_runs, history.get(q["history"], []), [h["id"] for h in q["horizons"]])
    blob = build(survey, history=history, runs=runs, outcomes=outcomes, detailed=detailed)
    blob["outcome_snapshot_id"] = snapshot_id
    from .instruments.human.human import load as load_human_summary
    vintage, human = load_human_summary()
    blob["human"] = human
    blob["human_extracted_on"] = vintage
    if human:
        blob["download"] = export.NAME
    blob["baseline"] = baseline
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(page(blob), encoding="utf-8")
    else:
        # The whole site in one folder: the page as index.html, the download
        # (written below), and the files the page links to (the logo; the
        # licensed fonts when a box has them under eeai/web/fonts).
        from dashboard import site as kit
        out = kit.write_site(Path(args.site) if args.site else config.SITE, page(blob),
                             assets={f"web/{sub}": config.PAGE_DIR / sub for sub in ("img", "fonts")}) / "index.html"
    if runs or human:
        export.bundle(out.with_name(export.NAME), survey, runs, args.runs, outcomes, history_bytes, human=human, vintage=vintage,
                      baseline=baseline, model_files=model_export.files(sims[-1], model_runs) if sims else ())
    if args.json:
        Path(args.json).write_text(json.dumps(blob, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{out}: {len(runs)} run(s), {len(blob['questions'])} questions"
          + (f", latest {blob['latest']['date']} ({', '.join(blob['latest']['models'])})" if blob["latest"] else ", no runs yet")
          + (" -- SYNTHETIC DATA" if blob["synthetic"] else ""))
    print("detailed forecasts: " + (f"economy model run {sims[-1][0]} ({', '.join(sims[-1][1]['systems'])})"
                                     + (" -- SYNTHETIC DATA" if sims[-1][1].get("synthetic") else "") if sims else "no model run yet"))
    return 0
