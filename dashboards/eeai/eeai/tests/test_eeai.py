"""EEAI: the question set, the prompt, the cleaning, a run without calls, the page's data, the site."""
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from eeai import build, config, runs as runs_  # noqa: E402
from eeai.instruments.direct import forecasts as direct_forecasts, instrument, questions as S, run, synthetic  # noqa: E402
from eeai.instruments.human import human  # noqa: E402
from eeai.outcomes import past_values  # noqa: E402
from fri_forecaster import baseline, panel  # noqa: E402

TODAY = date(2026, 11, 11)
MEMBERS = [{"key": "m-a", "label": "Model A", "model": "anthropic/m-a", "reasoning": "max"},
           {"key": "m-b", "label": "Model B", "model": "openai/m-b", "reasoning": "xhigh"},
           {"key": "m-c", "label": "Model C", "model": "openai/m-c", "reasoning": "xhigh"}]


class TestQuestionSet(unittest.TestCase):
    def setUp(self):
        self.survey, self.history = S.load(), past_values.history()
        self.by_id = {q["id"]: q for q in self.survey["questions"]}

    def test_what_is_asked(self):
        s = self.survey
        self.assertEqual(len(s["questions"]), 15)
        self.assertEqual(S.n_values(s), 464)
        # The survey's own questions, as the experts were asked them: its 156 values.
        self.assertEqual(sum(len(S.asked(s, q)) for q in human.questions()), 156)
        self.assertEqual(S.scenario_ids(s), ["unconditional", "slow", "moderate", "rapid"])
        lfpr = self.by_id["lfpr"]
        self.assertEqual(S.percentiles(lfpr, "rapid"), ("p10", "p50", "p90"))
        self.assertEqual(S.percentiles(lfpr, "slow"), ("p50",))
        self.assertEqual({q["id"] for q in s["questions"] if q["uncertainty"]},
                         {"gdp_growth", "lfpr", "unemployment", "wealth_inequality", "median_household_income"})
        hours = self.by_id["work_hours_assisted"]
        self.assertEqual([h["id"] for h in hours["horizons"]], ["2027", "2028", "2029", "2030"])
        tfp = self.by_id["tfp"]
        self.assertEqual([(h["id"], h["added"]) for h in tfp["horizons"]],
                         [("2027", True), ("2028", True), ("2029", True), ("2030", False), ("2050", False)])
        # A near date is the survey's 2030 wording moved back; a five-year window stays five years.
        self.assertEqual(tfp["horizons"][0]["text"], "the beginning of 2022 and the beginning of 2027?")
        self.assertEqual(tfp["horizons"][3]["text"], "the beginning of 2025 and the beginning of 2030?")
        self.assertEqual([p["id"] for p in s["part1"]],
                         ["scenario_probabilities", "indicator_importance", "household_robot", "reliability"])

    def test_gdp_growth_is_asked_by_year_in_place_of_the_surveys_five_year_question(self):
        s, gdp = self.survey, self.survey["questions"][0]
        self.assertEqual(gdp["id"], "gdp_growth")
        self.assertEqual([h["id"] for h in gdp["horizons"]], ["2026", "2027", "2028", "2029", "2030", "2035", "2040", "2045", "2050"])
        # The composed instrument's years, so the detailed and the direct forecast are of one quantity.
        from eeai.instruments.composed import spec as M
        self.assertEqual([h["id"] for h in gdp["horizons"]], M.load()["years"])
        self.assertTrue(all(S.percentiles(gdp, c) == ("p10", "p50", "p90") for c in S.scenario_ids(s)))
        self.assertEqual((gdp["survey_question"], gdp["as_surveyed"]), ("gdp", False))
        # The survey's own question stays, as the experts answered it: its two dates, its wording.
        surveyed = {q["id"]: q for q in human.questions()}
        self.assertEqual([h["id"] for h in surveyed["gdp"]["horizons"]], ["2030", "2050"])
        self.assertEqual(surveyed["gdp"]["resolution"]["method"], "five_year_growth")
        # Every other question is its survey question as worded.
        for q in s["questions"][1:]:
            self.assertEqual((q["survey_question"], q["as_surveyed"]), (q["id"], True))
            self.assertEqual(surveyed[q["id"]]["stem"], q["stem"])

    def test_a_date_that_has_passed_is_no_longer_asked(self):
        s, tfp, gdp = self.survey, self.by_id["tfp"], self.by_id["gdp_growth"]
        self.assertEqual([h["id"] for h in S.horizons(tfp, date(2026, 11, 11))], ["2027", "2028", "2029", "2030", "2050"])
        self.assertEqual([h["id"] for h in S.horizons(tfp, date(2027, 1, 1))], ["2027", "2028", "2029", "2030", "2050"])
        self.assertEqual([h["id"] for h in S.horizons(tfp, date(2027, 2, 1))], ["2028", "2029", "2030", "2050"])
        # A whole year is asked about until it is over.
        self.assertEqual(S.horizons(gdp, date(2026, 12, 31))[0]["id"], "2026")
        self.assertEqual(S.horizons(gdp, date(2027, 1, 1))[0]["id"], "2027")
        later = date(2028, 6, 1)
        from eeai.instruments.direct import workspace as workspace_mode
        files = workspace_mode.build_workspace_files(s, self.history, later)
        survey_md = files["survey.md"]
        self.assertNotIn("- 2027:", survey_md)
        self.assertNotIn("- 2028: the beginning", survey_md)
        self.assertIn("- 2028: in 2028?", survey_md)
        self.assertIn(f"{S.n_values(s, later)} numbers in all", survey_md)
        full = synthetic.answer(s, self.history, later, "m")[0]["tfp"]
        out, _, problems = instrument.clean_cell(s, tfp, full, later)
        self.assertEqual((sorted(out), problems), (["2029", "2030", "2050"], []))

    def test_first_complete_vintage_is_reproducible(self):
        from eeai.outcomes import resolve
        from dashboard import resolutions

        def observations(series, periods, as_of, **options):
            if series == "UNRATE":
                return [dict(date="2026-12-01", value="4.0", realtime_start="2027-01-10",
                             realtime_end=as_of)]
            # TFP's five annual rates, and GDP growth by year (which asks about 2026 itself).
            if series not in ("MPU4910013", "A191RL1A225NBEA"):
                return []
            rows = [dict(date=p, value="2", realtime_start="2027-02-15", realtime_end=as_of)
                    for p in periods]
            rows[0]["realtime_end"] = "2027-03-01"
            rows.append(dict(date=periods[0], value="5", realtime_start="2027-03-02",
                             realtime_end=as_of))
            return rows

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "outcomes.sqlite"
            for day in (15, 16):
                self.assertEqual(resolve.refresh(date(2027, 3, day), observations, path), 3)
            records = resolutions.snapshot(path)
            self.assertEqual(sorted(records), [("gdp_growth", "2026", 1), ("gdp_growth", "2027", 1), ("tfp", "2027", 1)])
            result = records[("tfp", "2027", 1)]
            self.assertAlmostEqual(result["value"], 2)
            self.assertEqual(result["vintage"], "2027-02-15")
            self.assertEqual(sorted(result["inputs"]), [f"{y}-01-01" for y in range(2022, 2027)])
            # The first complete vintage, not the revision: 2026's growth stays 2.
            self.assertAlmostEqual(records[("gdp_growth", "2026", 1)]["value"], 2)

    def test_january_requires_a_published_january_observation(self):
        from eeai.outcomes import resolve

        q = next(q for q in self.survey["questions"] if q["id"] == "unemployment")
        periods = resolve.dates(q["resolution"]["method"], 2027)
        rows = [dict(date="2027-01-01", value="4.1", realtime_start="2027-02-05",
                     realtime_end="9999-12-31")]
        self.assertIsNone(resolve.outcome_for(q, periods, {q["resolution"]["series"]: rows}, "2027-02-04"))
        self.assertEqual(resolve.outcome_for(q, periods, {q["resolution"]["series"]: rows}, "2027-02-05")["value"], 4.1)

    def test_every_question_has_its_history_and_no_markdown_left(self):
        for q in self.survey["questions"]:
            # (a series FRI added has no seed: eeai refresh reads it whole from FRED, and a real run refuses to start without it)
            if "history_start" not in q:
                self.assertTrue(self.history.get(q["history"]), q["id"])
            for text in (q["stem"], q["details"]):
                self.assertNotIn("![", text)
                self.assertNotIn("\\", text)
                self.assertNotIn("**", text)

    def test_generated_files_match_the_survey_documents(self):
        if not all((config.SURVEY_SOURCE / name).exists() for name in ("survey.md", "supplementary.md", "history.csv")):
            self.skipTest("internal survey documents not present; the tracked set stands")
        r = subprocess.run([sys.executable, str(REPO / "eeai" / "make_questions.py"), "--check"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


class TestInstrument(unittest.TestCase):
    def setUp(self):
        self.survey, self.history = S.load(), past_values.history()

    def test_survey_md_carries_the_survey_and_nothing_about_how_to_forecast(self):
        from eeai.instruments.direct import workspace as workspace_mode
        history = dict(self.history, gdp_annual=[("2024-01-01", 2.8), ("2025-01-01", 2.1)])
        files = workspace_mode.build_workspace_files(self.survey, history, TODAY)
        survey_md = files["survey.md"]
        self.assertEqual(survey_md, workspace_mode.build_workspace_files(self.survey, history, TODAY)["survey.md"])
        self.assertTrue(survey_md.startswith("Today is 2026-11-11."))
        for q in self.survey["questions"]:
            self.assertIn(f"--- {q['id']} ({q['title']}) ---", survey_md)
            self.assertIn(q["stem"], survey_md)
        for s in ("--- slow: Slow Progress ---", "--- rapid: Rapid Progress ---", "The most commonly selected option is the assumed scenario."):
            self.assertIn(s, survey_md)
        self.assertIn("2025-01-01: 2.1", survey_md)                   # GDP growth's record, a year at a time
        self.assertNotIn("2025-01-01: 2.39", survey_md)               # (not the survey's five-year chart)
        self.assertIn("Asked: the 10th, 50th and 90th percentiles for unconditional, slow, moderate, rapid.", survey_md)
        self.assertIn("464 numbers in all", survey_md)
        self.assertNotIn("superforecaster\n", survey_md)
        self.assertNotIn("base rate", survey_md.lower())
        spec = json.loads(files["survey.json"])
        self.assertEqual(len(spec["questions"]), 15)

    def test_workspace_template_schema(self):
        from eeai.instruments.direct import workspace as workspace_mode
        files = workspace_mode.build_workspace_files(self.survey, self.history, TODAY)
        template = json.loads(files["forecast.json"])
        self.assertEqual(set(template), {"part1", "questions"})
        self.assertEqual(set(template["part1"]),
                         {"scenario_probabilities", "indicator_importance", "household_robot", "reliability"})
        all_horizons = {h for q in template["questions"].values() for h in q["forecasts"]}
        self.assertEqual(all_horizons,
                         {"2026", "2027", "2028", "2029", "2030", "2035", "2040", "2045", "2050"})

    def test_clean_cell_keeps_what_was_asked_and_names_the_rest(self):
        q = next(q for q in self.survey["questions"] if q["id"] == "lfpr")      # (ranges asked for unconditional and rapid only)
        cells, _ = synthetic.answer(self.survey, self.history, TODAY, "m")
        raw = copy.deepcopy(cells["lfpr"])
        raw["forecasts"]["2030"]["slow"].update(p10=0.1, p90=9.0)       # not asked: dropped
        raw["forecasts"]["2030"]["rapid"] = {"p10": 5, "p50": 4, "p90": 6}  # out of order: refused
        raw["forecasts"]["2050"]["moderate"] = {"p50": 5000}             # out of bounds
        del raw["forecasts"]["2050"]["unconditional"]["p90"]
        out, rationale, problems = instrument.clean_cell(self.survey, q, raw)
        self.assertEqual(set(out["2030"]["slow"]), {"p50"})
        self.assertNotIn("rapid", out["2030"])
        self.assertNotIn("moderate", out["2050"])
        self.assertEqual(set(out["2050"]["unconditional"]), {"p10", "p50"})
        self.assertEqual(rationale, synthetic.NOTE)
        self.assertEqual(len(problems), 3)
        self.assertEqual(instrument.clean_cell(self.survey, q, {})[0], {})

    def test_clean_part1(self):
        ok = {"scenario_probabilities": {"slow": 30, "moderate": 50, "rapid": 20.5},
              "indicator_importance": {"research": 20, "problem_solving": 20, "creativity": 20, "agency": 20, "robotics": 20},
              "household_robot": 5, "reliability": 150}
        out, problems = instrument.clean_part1(self.survey, ok)
        self.assertEqual(set(out), {"scenario_probabilities", "indicator_importance", "household_robot"})
        self.assertEqual(problems, ["reliability: missing or out of range"])
        bad = dict(ok, scenario_probabilities={"slow": 0.3, "moderate": 0.5, "rapid": 0.2})
        self.assertIn("scenario_probabilities: sums to 1, not 100", instrument.clean_part1(self.survey, bad)[1])


class TestRunAndBuild(unittest.TestCase):
    def setUp(self):
        self.survey, self.history = S.load(), past_values.history()

    def _rows(self, day, members=MEMBERS, harness_run=None):
        fake = harness_run or synthetic.harness_run(self.survey, self.history, day)
        rows = []
        for m in members:
            rows += run.ask(m, self.survey, self.history, day, f"{day}T0000Z", panel={"members": [{"label": x["label"]} for x in members]},
                            harness_run=fake, synthetic=True)
        return rows

    def test_resolved_targets_are_excluded_before_call_and_cleaning(self):
        from dashboard.resolutions import Target
        q = self.survey["questions"][0]
        first, second = q["horizons"][:2]
        closed = {Target(q["id"], first["id"], q["resolution"]["version"]),
                  Target("ai_scenario", "2030", 1)}
        with patch("dashboard.resolutions.resolved_targets", return_value=closed):
            rows = self._rows(TODAY, MEMBERS[:1])
        call = rows[0]["call"]
        selected = call["question_set"]
        self.assertNotIn(first, selected["questions"][0]["horizons"])
        self.assertIn(second, selected["questions"][0]["horizons"])
        self.assertNotIn(first["id"], rows[0]["forecasts"])
        self.assertNotIn("scenario_probabilities", call["part1"])
        self.assertEqual(call["attempts"], 1)

    def test_only_progress_open_and_then_no_targets(self):
        from dashboard.resolutions import Target
        closed = {Target(q["id"], h["id"], q["resolution"]["version"])
                  for q in self.survey["questions"] for h in q["horizons"]}
        with patch("dashboard.resolutions.resolved_targets", return_value=closed):
            rows = self._rows(TODAY, MEMBERS[:1])
            self.assertTrue(all(not r["forecasts"] for r in rows))
            self.assertTrue(rows[0]["call"]["part1"])
            self.assertEqual(self._rows(date(2051, 1, 1), MEMBERS[:1],
                                        harness_run=lambda **kw: self.fail("unexpected call")), [])

    def test_a_call_becomes_one_row_per_question(self):
        rows = self._rows(TODAY, MEMBERS[:1])
        self.assertEqual([r["question_id"] for r in rows], [q["id"] for q in self.survey["questions"]])
        self.assertTrue(rows[0]["call"] and all(r["call"] is None for r in rows[1:]))
        call = rows[0]["call"]
        self.assertEqual((call["values"], call["values_asked"], call["attempts"]), (464, 464, 1))
        self.assertEqual(call["system_prompt"], " ")
        self.assertEqual(rows[0]["condition"], "baseline")
        self.assertEqual(rows[0]["instrument"], self.survey["instrument"])
        self.assertTrue(all(r["problems"] == [] for r in rows))

    def test_the_models_cannot_read_fris_own_pages(self):
        import re
        from fri_forecaster import tools
        seen = {}
        full = synthetic.harness_run(self.survey, self.history, TODAY)

        def spy(**kw):
            seen.update(kw["env"])
            return full(**kw)

        rows = self._rows(TODAY, MEMBERS[:1], harness_run=spy)
        self.assertEqual(rows[0]["call"]["blocked_urls"], list(config.BLOCKED_URLS))
        guard = [re.compile(p, re.I) for p in seen[tools.BLOCK_ENV].split("\n")]
        for url in ("https://forecastingresearch.org/research/economic-effects-of-ai",
                    "https://leap.forecastingresearch.org/forecasts/baseline-scenarios",
                    "https://forecastingresearch.substack.com/p/anything",
                    "https://web.archive.org/web/2026/https://forecastingresearch.org/research",
                    "https://github.com/forecastingresearch/automated-forecasting-monorepo/blob/main/x.py",
                    "https://raw.githubusercontent.com/forecastingresearch/automated-forecasting-monorepo/main/x.py"):
            self.assertTrue(tools.is_blocked(url, guard), url)
        for url in ("https://www.bls.gov/news.release/empsit.nr0.htm", "https://metr.org/blog/x",
                    "https://github.com/other-org/forecasting"):
            self.assertFalse(tools.is_blocked(url, guard), url)

    def test_a_thin_answer_is_asked_again_and_an_empty_one_fails(self):
        from fri_forecaster import workspace as ws_mod
        full = synthetic.harness_run(self.survey, self.history, TODAY)
        calls = []

        def thin_then_full(**kw):
            calls.append(1)
            res = full(**kw)
            if len(calls) == 1:
                tools_by_name = {t["name"]: t for t in kw["extra_tools"]}
                ws_dir = Path(tools_by_name["write"]["handler"]["kwargs"]["workspace_dir"])
                ro = tools_by_name["write"]["handler"]["kwargs"]["readonly"]
                data = json.loads((ws_dir / "forecast.json").read_text(encoding="utf-8"))
                data["questions"] = dict(list(data["questions"].items())[:3])
                ws_mod.tool_write(
                    {"path": "forecast.json", "content": json.dumps(data)},
                    workspace_dir=str(ws_dir),
                    readonly=ro,
                )
            return res
        rows = self._rows(TODAY, MEMBERS[:1], thin_then_full)
        self.assertEqual((len(calls), rows[0]["call"]["attempts"], rows[0]["call"]["values"]), (2, 2, 464))

        def empty(**kw):
            return {"rc": 0, "seconds": 0.0, "evidence": [], "cells": {},
                    "answer": {"rationale": "empty", "key_sources": []},
                    "usage": {"turns": 0, "cost_usd": 0.0}, "delivery": {"mode": "workspace"},
                    "forced": False, "debrief": None, "trace": None, "workdir": kw["workdir"]}
        with self.assertRaises(RuntimeError):
            self._rows(TODAY, MEMBERS[:1], empty)

    def test_the_page_data_is_the_panel_median_and_the_page_carries_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            for day in (date(2026, 11, 4), TODAY):
                with open(Path(tmp) / f"{day}T0000Z.jsonl", "w") as f:
                    f.writelines(json.dumps(r) + "\n" for r in self._rows(day))
            runs = runs_.load(tmp, self.survey["instrument"])
            blob = build.build(self.survey, self.history, runs)
        self.assertTrue(blob["synthetic"])
        self.assertEqual(blob["latest"]["date"], "2026-11-11")
        self.assertEqual(blob["latest"]["models"], ["Model A", "Model B", "Model C"])
        gdp = next(q for q in blob["questions"] if q["id"] == "tfp")
        mids = sorted(m["forecasts"]["2030"]["unconditional"]["p50"] for m in gdp["models"])
        self.assertAlmostEqual(gdp["ensemble"]["2030"]["unconditional"]["p50"], mids[1], places=3)
        self.assertEqual([s["date"] for s in gdp["series"]], ["2026-11-04", "2026-11-11"])
        # The history view places a run by when it was asked.
        self.assertEqual([s["at"] for s in gdp["series"]], ["2026-11-04T00:00:00Z", "2026-11-11T00:00:00Z"])
        self.assertEqual(build._asked_at("2026-11-11T2258Z", "2026-11-11"), "2026-11-11T22:58:00Z")
        self.assertEqual(build._asked_at("2026-12-14T0905Z-direct", "2026-12-14"), "2026-12-14T09:05:00Z")
        self.assertEqual(build._asked_at("r1", "2026-11-11"), "2026-11-11T00:00:00Z")
        # ... and carries each model's own answers, for the tooltips' breakdown.
        last = gdp["series"][-1]["models"]
        self.assertEqual(sorted(last), sorted(m["label"] for m in MEMBERS))
        self.assertEqual({m["label"]: m["forecasts"] for m in gdp["models"]}, last)
        self.assertEqual(set(gdp["ensemble"]["2030"]["slow"]), {"p50"})
        probs = blob["part1"]["scenario_probabilities"]["ensemble"]
        self.assertAlmostEqual(sum(probs.values()), 100, places=1)
        # GDP growth by year opens the detailed dialog, which says so until a model run is published;
        # its human forecasts are the survey's five-year question's, so none are drawn beside it.
        growth = blob["questions"][0]
        self.assertEqual((growth["id"], growth["basis"], growth["detailed"], growth["human_question"]),
                         ("gdp_growth", "detailed", None, None))
        self.assertEqual(gdp["human_question"], "tfp")
        self.assertEqual([q["id"] for q in blob["survey_questions"]], ["gdp"])
        self.assertEqual([len(i["indicators"]) for i in blob["scenario_text"]["items"]], [6, 6, 6])
        page = build.page(blob)
        self.assertIn("window.__EEAI__ = {", page)
        self.assertEqual(page.count("<!--EEAI_DATA-->"), 1)
        self.assertEqual(build.build(self.survey, self.history, [])["latest"], None)

    def test_a_settled_date_keeps_its_last_forecast_beside_the_outcome(self):
        # Asked in 2026 about 2027..2050 and in 2027 (after the date) about 2028..2050;
        # the record then gets its 2027 value.
        early, late = date(2026, 11, 11), date(2027, 3, 1)
        runs = [("r1", self._rows(early)), ("r2", self._rows(late))]
        history = {k: list(v) for k, v in self.history.items()}
        history["tfp"].append(("2027-01-01", 2.0))
        tfp = lambda blob: next(q for q in blob["questions"] if q["id"] == "tfp")
        self.assertIsNone(tfp(build.build(self.survey, history, runs))["horizons"][0]["actual"])
        outcome = {"rule": next(q for q in self.survey["questions"] if q["id"] == "tfp")["resolution"], "value": 2.0}
        gdp = tfp(build.build(self.survey, history, runs, {("tfp", "2027", 1): outcome}))
        h27 = gdp["horizons"][0]
        self.assertEqual((h27["id"], h27["asked"], h27["actual"]), ("2027", "2026-11-11", {"date": "2027-01-01", **outcome}))
        self.assertEqual((gdp["horizons"][1]["asked"], gdp["horizons"][1]["actual"]), ("2027-03-01", None))
        first, second = (s["ensemble"] for s in gdp["series"])
        self.assertNotIn("2027", second)
        self.assertEqual(gdp["ensemble"]["2027"], first["2027"])
        self.assertEqual(gdp["ensemble"]["2030"], second["2030"])

    def test_rows_of_the_instrument_it_continues_still_count(self):
        import tempfile
        rows = self._rows(TODAY, MEMBERS[:1])
        for r in rows:
            r["instrument"] = "eeai-survey-v1"
            r["forecasts"] = {h: v for h, v in r["forecasts"].items() if h in ("2030", "2050")}
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "old.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            self.assertEqual(len(runs_.load(tmp, S.instruments(self.survey))), 1)
            self.assertEqual(runs_.load(tmp, "some-other-instrument"), [])
            gdp = build.build(self.survey, self.history, runs_.load(tmp, S.instruments(self.survey)))["questions"][0]
            self.assertEqual(sorted(gdp["ensemble"]), ["2030", "2050"])

    def test_the_site_folder_is_self_contained(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            rows = self._rows(TODAY, MEMBERS[:1])
            runs = Path(tmp) / "runs"
            runs.mkdir()
            (runs / "r1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            site = Path(tmp) / "site"
            import contextlib, io
            with contextlib.redirect_stdout(io.StringIO()):
                build.main(SimpleNamespace(runs=str(runs), out=None, json=None, site=str(site)))
            # (a box that has the licensed fonts under web/fonts gets them too)
            have = sorted(str(p.relative_to(site)) for p in site.rglob("*") if p.is_file() and "fonts" not in p.parts)
            self.assertEqual(have, ["eeai-data.zip", "index.html", "web/img/fri-logo.svg"])
            page = (site / "index.html").read_text(encoding="utf-8")
            self.assertIn('"download": "eeai-data.zip"', page)
            self.assertIn("web/img/fri-logo.svg", page)

    def test_the_download_holds_every_number(self):
        import csv, io, tempfile, zipfile
        from eeai import export
        with tempfile.TemporaryDirectory() as tmp:
            rows = self._rows(TODAY)
            (Path(tmp) / "r1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            runs = runs_.load(tmp)
            self.assertEqual(build.build(self.survey, self.history, runs)["download"], export.NAME)
            self.assertEqual(build.build(self.survey, self.history, [])["download"], None)
            names = export.bundle(Path(tmp) / export.NAME, self.survey, runs, tmp)
            self.assertEqual(names, ["README.md", "forecasts.csv", "rationales.csv", "ai_progress.csv",
                                     "questions.json", "human_questions.json", "history.csv", "runs/r1.jsonl"])
            with zipfile.ZipFile(Path(tmp) / export.NAME) as z:
                lines = list(csv.DictReader(io.StringIO(z.read("forecasts.csv").decode())))
                self.assertEqual(len(lines), len(MEMBERS) * S.n_values(self.survey))
                self.assertEqual(len(list(csv.reader(io.StringIO(z.read("rationales.csv").decode())))) - 1,
                                 len(MEMBERS) * len(self.survey["questions"]))
                self.assertIn("PLACEHOLDER", z.read("README.md").decode())
                probs = [l for l in csv.DictReader(io.StringIO(z.read("ai_progress.csv").decode()))
                         if l["item"] == "scenario_probabilities" and l["model"] == MEMBERS[0]["label"]]
                self.assertAlmostEqual(sum(float(l["value"]) for l in probs), 100, places=1)

    def test_synthetic_rows_never_go_to_results(self):
        args = SimpleNamespace(today="2026-11-11", smoke=True, models=None, synthetic=True, out=None,
                               allow_ungrounded=False, retries=0, workers=1, resume=None)
        with self.assertRaises(SystemExit):
            run.main(args)

    def test_resume_adds_only_the_models_a_run_lacks(self):
        import contextlib, io, tempfile
        with tempfile.TemporaryDirectory() as out, contextlib.redirect_stdout(io.StringIO()):
            args = SimpleNamespace(today="2026-11-11", smoke=True, models=None, synthetic=True, out=out,
                                   allow_ungrounded=False, retries=0, workers=1, resume=None)
            self.assertEqual(run.main(args), 0)
            args.smoke, args.resume, args.today = False, "2026-11-11T0000Z-direct", "2026-11-12"
            self.assertEqual(run.main(args), 0)
            # A fetched page can carry U+2028 inside a string: still one row per line.
            path = runs_.answers_path(out, "2026-11-11T0000Z-direct")
            first, _, rest = path.read_text(encoding="utf-8").partition("\n")
            row = json.loads(first)
            row["call"]["evidence"] = [{"tool": "read_page", "args": {}, "result": {"text": "a\u2028b\x85c"}}]
            path.write_text(json.dumps(row, ensure_ascii=False) + "\n" + rest, encoding="utf-8")
            runs = runs_.load(out)
            self.assertEqual(len(runs), 1)
            rows = runs[0][1]
            self.assertEqual(len({r["key"] for r in rows}), panel.PANEL_K)
            self.assertEqual(len(rows), panel.PANEL_K * len(self.survey["questions"]))
            self.assertEqual({(r["run_id"], r["run_date"]) for r in rows}, {("2026-11-11T0000Z-direct", "2026-11-11")})
            self.assertEqual(len({r["prompt_sha256"] for r in rows}), 1)
            with self.assertRaises(SystemExit):
                run.main(args)

    def test_rule_b_eci_weighted_mean_for_questions_and_part1(self):
        # Three distinct labs with ECI gaps 0, 5, 10 -> exact H=5 weights 4/7, 2/7, 1/7.
        ecis = [170.0, 165.0, 160.0]
        ws = panel.eci_weights(ecis, half_life=5.0)
        prov = {
            "set": panel.PANEL_SET_RULE_B,
            "rule": panel.RULE_LAB,
            "k": 3,
            "snapshot": TODAY.isoformat(),
            "weighting": {"method": "eci_gap_exp", "half_life": 5.0},
            "members": [{"label": m["label"], "model": m["model"], "eci": e, "weight": w}
                        for m, e, w in zip(MEMBERS, ecis, ws)],
        }
        base_cells, base_final = synthetic.answer(self.survey, self.history, TODAY, "m")
        shifts = {"anthropic/m-a": (5.0, {"slow": 60, "moderate": 30, "rapid": 10}, 5.0),
                  "openai/m-b": (2.0, {"slow": 20, "moderate": 50, "rapid": 30}, 12.0),
                  "openai/m-c": (0.0, {"slow": 10, "moderate": 20, "rapid": 70}, 26.0)}

        def scripted(**kw):
            from fri_forecaster import workspace as ws_mod
            gdp_p50, sp, robot = shifts[kw["model"]]
            payload = synthetic.forecast_payload(self.survey, self.history, TODAY, "m")
            payload["questions"]["gdp_growth"]["forecasts"]["2030"]["unconditional"] = {
                "p10": gdp_p50 - 1.0, "p50": gdp_p50, "p90": gdp_p50 + 1.0,
            }
            payload["part1"]["scenario_probabilities"] = sp
            payload["part1"]["household_robot"] = robot
            tools_by_name = {t["name"]: t for t in kw["extra_tools"]}
            ws_dir = tools_by_name["write"]["handler"]["kwargs"]["workspace_dir"]
            ro = tools_by_name["write"]["handler"]["kwargs"]["readonly"]
            ws_mod.tool_write(
                {"path": "forecast.json", "content": json.dumps(payload)},
                workspace_dir=ws_dir,
                readonly=ro,
            )
            return {"rc": 0, "cells": {}, "answer": {"rationale": "ok", "key_sources": []},
                    "usage": {"cost_usd": 0.1}, "evidence": []}

        rows = []
        for m in MEMBERS:
            rows += run.ask(m, self.survey, self.history, TODAY, f"{TODAY}T0000Z", panel=prov,
                            harness_run=scripted, synthetic=True)
        blob = build.build(self.survey, self.history, [(f"{TODAY}T0000Z", rows)])
        gdp = blob["questions"][0]
        expected_gdp = round((5.0 * 4 + 2.0 * 2 + 0.0 * 1) / 7, 4)
        self.assertAlmostEqual(gdp["ensemble"]["2030"]["unconditional"]["p50"], expected_gdp, places=4)
        self.assertNotAlmostEqual(expected_gdp, 2.0)  # median would be 2.0
        expected_robot = round((5.0 * 4 + 12.0 * 2 + 26.0 * 1) / 7, 4)
        self.assertAlmostEqual(blob["part1"]["household_robot"]["ensemble"], expected_robot, places=4)
        sp_ens = blob["part1"]["scenario_probabilities"]["ensemble"]
        self.assertAlmostEqual(sp_ens["slow"], round((60 * 4 + 20 * 2 + 10 * 1) / 7, 2), places=2)
        self.assertAlmostEqual(sum(sp_ens.values()), 100.0, places=1)

    def test_select_members_enforces_keys_and_alerts_on_live_run(self):
        seen = {}

        def fake_panel(**kw):
            seen.update(kw)
            return MEMBERS, {"snapshot": TODAY.isoformat()}

        with patch("fri_forecaster.panel.panel", fake_panel):
            run.select_members(SimpleNamespace(synthetic=False, smoke=False, models=None))
        self.assertTrue(seen["require_today"])
        self.assertTrue(seen["require_keys"])
        self.assertEqual(seen["alert_deployment"], "eeai")

    def test_part1_weighted_guards_none_probability_fields(self):
        prov = {
            "set": panel.PANEL_SET_RULE_B,
            "rule": panel.RULE_LAB,
            "weighting": {"method": "eci_gap_exp", "half_life": 5.0},
            "members": [{"label": "Model A", "eci": 170.0}, {"label": "Model B", "eci": 165.0}],
        }
        calls = [
            ("Model A", {"part1": {"scenario_probabilities": {"slow": None, "moderate": 60, "rapid": 40}}}),
            ("Model B", {"part1": {"scenario_probabilities": {"slow": None, "moderate": 30, "rapid": 70}}}),
        ]
        out = direct_forecasts.part1(self.survey, calls, panel_meta=prov)
        sp = out["scenario_probabilities"]["ensemble"]
        self.assertIsNone(sp["slow"])
        self.assertAlmostEqual(sp["moderate"], 50.0, places=2)
        self.assertAlmostEqual(sp["rapid"], 50.0, places=2)

    def test_publication_accepts_keyed_subset_rule_b_run_and_rejects_unexplained_short_run(self):
        import contextlib, io
        ecis = [172.87, 171.58, 171.38]
        ws = panel.eci_weights(ecis, half_life=5.0)
        rule_b_3_of_4 = {
            "set": panel.PANEL_SET_RULE_B,
            "rule": panel.RULE_LAB,
            "k": 4,
            "snapshot": TODAY.isoformat(),
            "weighting": {"method": "eci_gap_exp", "half_life": 5.0},
            "members": [{"label": m["label"], "model": m["model"], "eci": e, "weight": w}
                        for m, e, w in zip(MEMBERS, ecis, ws)],
            "missing_keys": [{"seat": 4, "model": "Muse Wonder", "lab": "Meta",
                              "eci": 161.66, "env_vars": ["META_API_KEY"]}],
        }
        fake = synthetic.harness_run(self.survey, self.history, TODAY)
        rows = []
        for m in MEMBERS:
            rows += run.ask(m, self.survey, self.history, TODAY, f"{TODAY}T0000Z",
                            panel=rule_b_3_of_4, harness_run=fake, synthetic=False)
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / "runs"
            runs_dir.mkdir()
            (runs_dir / f"{TODAY}T0000Z.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8",
            )
            site = Path(tmp) / "site"
            with contextlib.redirect_stdout(io.StringIO()):
                rc = build.main(SimpleNamespace(runs=str(runs_dir), out=None, json=None,
                                                site=str(site), publication=True))
            self.assertEqual(rc, 0)
            self.assertTrue((site / "index.html").exists())

            # Without missing_keys explaining seat #4, a 3-of-4 Rule B run is still refused.
            unexplained = copy.deepcopy(rows)
            for r in unexplained:
                r["panel"] = dict(rule_b_3_of_4, missing_keys=[])
            (runs_dir / f"{TODAY}T0000Z.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in unexplained), encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "complete real panel"):
                build.main(SimpleNamespace(runs=str(runs_dir), out=None, json=None,
                                           site=str(site), publication=True))

            # A legacy non-Rule-B run with 3 of 4 members is still refused.
            legacy_short = copy.deepcopy(rows)
            for r in legacy_short:
                r["panel"] = {"set": panel.PANEL_SET, "k": 4,
                              "members": [{"label": m["label"]} for m in MEMBERS]}
            (runs_dir / f"{TODAY}T0000Z.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in legacy_short), encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "complete real panel"):
                build.main(SimpleNamespace(runs=str(runs_dir), out=None, json=None,
                                           site=str(site), publication=True))


if __name__ == "__main__":
    unittest.main()
