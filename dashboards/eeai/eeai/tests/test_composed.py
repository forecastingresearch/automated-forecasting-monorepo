"""The composed instrument: the definition, the cleaning, a run without calls, the metalog, the identities,
and the detailed forecast it gives the page."""
import copy
import json
import os
import sys
import tempfile
import unittest
import zipfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parent.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from eeai import config, runs as R
from eeai.instruments.composed import clean
from eeai.instruments.composed import forecasts
from eeai.instruments.composed import run, synthetic
from eeai.instruments.composed import spec as M

try:
    import numpy as np
except ImportError:                      # the simulation needs numpy (eeai[composed]); the rest does not
    np = None
needs_numpy = unittest.skipIf(np is None, "numpy is not installed (pip install -e 'dashboards/eeai[composed]')")

TODAY = date(2026, 11, 18)
MEMBERS = [{"key": "m-a", "label": "Model A", "model": "anthropic/m-a", "reasoning": "max"},
           {"key": "m-b", "label": "Model B", "model": "openai/m-b", "reasoning": "xhigh"}]


class TestDefinition(unittest.TestCase):
    def setUp(self):
        self.spec = M.load()

    def test_the_counts_are_the_design_notes(self):
        comps, bases = M.components(self.spec), M.baselines(self.spec)
        self.assertEqual(len(comps), 760)                      # per scenario and year
        self.assertEqual(len(bases), 711)
        self.assertEqual(M.n_sets(self.spec), 760 * 3 * 9 + 711)
        self.assertEqual(M.n_sets(self.spec), 21231)
        self.assertEqual(len({c["id"] for c in comps + bases}), 760 + 711)
        self.assertEqual(sum(1 for c in comps if c["per"] == "cell"), 484)

    def test_the_scenarios_are_its_own_and_every_transform_is_known(self):
        # The direct instrument has its own scenarios. The two need not agree.
        self.assertTrue(self.spec["scenarios"]["preamble"])
        for s in self.spec["scenarios"]["items"]:
            self.assertTrue(s["id"] and s["label"] and all(i["name"] and i["text"] for i in s["indicators"]))
        for c in M.components(self.spec) + M.baselines(self.spec):
            self.assertIn(c["transform"], ("none", "log", "logit"))


class TestCleaning(unittest.TestCase):
    def setUp(self):
        self.spec = M.load()

    def test_clean_cell_keeps_what_was_asked_and_names_the_rest(self):
        every = M.by_id(self.spec)
        share, index = every["sigma.retail.sales"], every["Q.retail"]
        pairs = [("2026", "slow"), ("2027", "slow"), ("2028", "slow"), ("2029", "slow")]
        raw = {"forecasts": {"2026": {"slow": {"q05": .1, "q25": .2, "q50": .3, "q75": .4, "q95": .5}},
                             "2027": {"slow": {"q05": 0, "q25": .2, "q50": .3, "q75": .4, "q95": .5}},
                             "2028": {"slow": {"q05": .1, "q25": .3, "q50": .3, "q75": .4, "q95": .5}}}}
        got, problems = clean.clean_cell(self.spec, share, raw, pairs)
        self.assertEqual(list(got), ["2026"])
        self.assertEqual(len(problems), 3)
        self.assertTrue(any("outside" in p for p in problems) and any("strictly" in p for p in problems)
                        and any("2029/slow: missing" in p for p in problems))
        neg = {"forecasts": {"2026": {"slow": {"q05": -1, "q25": .2, "q50": .3, "q75": .4, "q95": .5}}}}
        self.assertEqual(clean.clean_cell(self.spec, index, neg, pairs[:1])[0], {})

    def test_probabilities(self):
        self.assertEqual(clean.clean_probabilities(self.spec, {"scenario_probabilities": {"slow": 30, "moderate": 50, "rapid": 20.5}})[1], [])
        self.assertIsNone(clean.clean_probabilities(self.spec, {"scenario_probabilities": {"slow": 30, "moderate": 30, "rapid": 20}})[0])


class TestRun(unittest.TestCase):
    def setUp(self):
        self.spec = M.load()
        self.record = synthetic.placeholder_record(self.spec)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = mock.patch.dict("os.environ", {"EEAI_PI_DIR": str(self.tmp / "pi")})
        env.start()
        self.addCleanup(env.stop)

    def _rows(self, member, harness_run=None, synthetic_rows=True, **kw):
        return run.ask(member, self.spec, self.record, TODAY, "2026-11-18T0000Z",
                       harness_run=harness_run or synthetic.harness_run(self.spec, self.record, TODAY),
                       synthetic=synthetic_rows, **kw)

    def _spy(self, seen):
        full = synthetic.harness_run(self.spec, self.record, TODAY)

        def spy(**kw):
            seen.append(kw)
            return full(**kw)
        return spy

    def test_a_call_becomes_one_row_per_component(self):
        rows = self._rows(MEMBERS[0])
        self.assertEqual(len(rows), 760 + 711)
        call = rows[0]["call"]
        self.assertEqual((call["values"], call["values_asked"], call["attempts"]), (21231, 21231, {"workspace": 1}))
        self.assertEqual(call["split"], "workspace")
        self.assertTrue(all(r["call"] is None for r in rows[1:]))
        self.assertTrue(all(r["problems"] == [] for r in rows))
        self.assertEqual(len(call["rationales"]), 1 + 3 * 70)
        self.assertEqual(rows[0]["instrument"], "eeai-model-v0")
        self.assertEqual(call["blocked_urls"], list(config.BLOCKED_URLS))
        # synthetic rationales are placeholders, which validate.py rejects; the run says so
        self.assertFalse(call["validation"]["ok"])

    def test_the_call_gets_the_models_own_limits(self):
        seen = []
        self._rows(MEMBERS[0], self._spy(seen))
        (kw,) = seen
        self.assertEqual((kw["max_turns"], kw["timeout"]), (config.COMPOSED_MAX_TURNS, None))
        self.assertEqual(kw["system"], " ")
        self.assertEqual(kw["min_research"], 0)

    def test_the_call_works_in_a_workspace_not_with_cells(self):
        seen = []
        self._rows(MEMBERS[0], self._spy(seen))
        (kw,) = seen
        self.assertNotIn("flat_context", kw)
        self.assertFalse(kw["cells_tool"])
        self.assertNotIn("submit_cells", kw["tool_descriptions"])
        names = {t["name"] for t in kw["extra_tools"]}
        self.assertTrue({"read", "write", "edit", "ls", "grep", "run_python"} <= names)
        self.assertNotIn("bash", names)
        self.assertEqual(kw["submit_validator"]["module"], "eeai.instruments.composed.workspace")
        python = next(t for t in kw["extra_tools"] if t["name"] == "run_python")
        self.assertEqual(python["handler"]["kwargs"]["default_timeout"], 180.0)

    def test_a_call_the_harness_stopped_is_asked_again_and_says_why(self):
        full = synthetic.harness_run(self.spec, self.record, TODAY)
        prompts = []

        def stopped_then_full(**kw):
            prompts.append(kw["prompt"])
            if len(prompts) == 1:
                fatal = "the context is full and could not be compacted: 400 prompt is too long"
                return {"rc": 1, "evidence": [], "cells": {}, "answer": None, "fatal": fatal,
                        "usage": {"turns": 3, "cost_usd": 0.1, "fatal": fatal}, "workdir": kw["workdir"]}
            return full(**kw)
        # not synthetic rows: a synthetic run is never asked again
        rows = self._rows(MEMBERS[0], stopped_then_full, synthetic_rows=False)
        self.assertEqual(len(prompts), 2)
        self.assertIn("continuation attempt", prompts[1])
        call = rows[0]["call"]
        self.assertEqual((call["values"], call["attempts"]), (21231, {"workspace": 2}))
        self.assertIn("the context is full", call["usage"][0]["fatal"])
        self.assertIsNone(call["usage"][1].get("fatal"))

    def test_the_call_searches_with_the_backend_given_and_records_it(self):
        from fri_forecaster.tool_cli import SEARCH_ENV
        seen = []
        rows = self._rows(MEMBERS[0], self._spy(seen), env={SEARCH_ENV: "keenable"})
        self.assertEqual(seen[0]["env"][SEARCH_ENV], "keenable")
        self.assertEqual(rows[0]["call"]["search"], "keenable")

    def test_a_workspace_dir_keeps_the_files_and_is_not_reused_by_another_run(self):
        ws = run.workspace_for(str(self.tmp / "ws"), MEMBERS[0])
        rows = self._rows(MEMBERS[0], workspace_dir=ws)
        # the run file goes into the public download: no host paths in it
        self.assertNotIn(str(self.tmp), json.dumps(rows[0]["call"]))
        self.assertNotIn(os.path.realpath(self.tmp), json.dumps(rows[0]["call"]))
        for f in ("README.md", "spec/components.json", "data/baselines.csv", "validate.py",
                  "output/forecasts.csv", "output/rationales.json", "output/scenario_probabilities.json"):
            self.assertTrue((Path(ws) / f).is_file(), f)
        with self.assertRaises(SystemExit):
            run.workspace_for(str(self.tmp / "ws"), MEMBERS[0])
        self.assertEqual(run.workspace_for(str(self.tmp / "ws"), MEMBERS[0], resume=True), ws)
        self.assertNotEqual(run.workspace_for(str(self.tmp / "ws"), MEMBERS[1]), ws)

    def test_synthetic_rows_never_go_to_results(self):
        args = SimpleNamespace(synthetic=True, out=None, today=None, smoke=True, models=None)
        with self.assertRaises(SystemExit):
            run.main(args)

    def test_a_run_without_bwrap_stops_before_any_call(self):
        args = SimpleNamespace(synthetic=False, out=str(self.tmp / "runs"), today=None, smoke=True, models=None)
        with mock.patch("fri_forecaster.workspace.detect_sandbox_backend", return_value=None) as detect, \
                mock.patch.object(run, "ask") as ask, self.assertRaises(SystemExit) as stop:
            run.main(args)
        detect.assert_called_once_with("bwrap")
        ask.assert_not_called()
        self.assertIn("bwrap", str(stop.exception))
        self.assertFalse((self.tmp / "runs").exists())

    def test_one_model_outside_the_panel(self):
        members, provenance = run.off_panel("anthropic/claude-sonnet-5-5")
        self.assertEqual([(m["key"], m["label"], m["reasoning"]) for m in members],
                         [("claude-sonnet-5-5", "Sonnet 5.5", "max")])           # a known row's names
        self.assertTrue(provenance["off_panel"])
        self.assertEqual(provenance["members"], [{"label": "Sonnet 5.5", "eci": None, "rank": None}])
        members, _ = run.off_panel("anthropic/claude-haiku-5-5")
        self.assertEqual((members[0]["key"], members[0]["label"]), ("claude-haiku-5-5", "claude-haiku-5-5"))
        with self.assertRaises(SystemExit):
            run.off_panel("claude-sonnet-5-5")                                    # no provider
        with self.assertRaises(SystemExit):                                       # not with the panel's choices
            run.main(SimpleNamespace(synthetic=True, out="unused", today=None, smoke=True, models=None,
                                     model="anthropic/claude-sonnet-5-5"))

    def test_synthetic_answers_work_with_a_real_record(self):
        # The real baselines.csv offers no automation baselines and can hold an
        # empty CPS cell (a share of 0); made-up answers still cover every component.
        real = {k: v for k, v in self.record.items() if not k.split(".")[1] in ("sA0", "sM0", "rA0", "rM0")}
        cell = next(k for k in real if k.startswith("base.sigma0."))
        real[cell] = {**real[cell], "value": 0.0}
        keys = [c["id"] for c in M.components(self.spec) + M.baselines(self.spec)]
        cells, _ = synthetic.answer(self.spec, real, "Model A", keys, TODAY)
        self.assertEqual(len(cells), len(keys))
        q = cells[cell]["forecasts"]["2025"]["base"]
        self.assertTrue(0 < q["q05"] < q["q95"] < 1)


@needs_numpy
class TestMetalog(unittest.TestCase):
    def test_the_fit_passes_through_the_quantiles_and_draws_reproduce_them(self):
        from eeai.instruments.composed import metalog
        q = np.array([[0.9, 0.97, 1.0, 1.03, 1.12], [0.01, 0.02, 0.03, 0.05, 0.09], [-1.0, 0.0, 0.5, 1.0, 3.0]])
        f = metalog.Fit(q, np.array([1, 2, 0]))
        self.assertTrue(f.metalog.all())
        np.testing.assert_allclose(f.quantile(np.tile(f.probs[:, None], (1, 3))), q.T, rtol=1e-9, atol=1e-12)
        d = f.draw(np.random.default_rng(1), 200000)
        np.testing.assert_allclose(np.quantile(d, f.probs, axis=0).T, q, rtol=0.01, atol=0.01)
        self.assertTrue((d[:, 0] > 0).all() and ((d[:, 1] > 0) & (d[:, 1] < 1)).all())

    def test_a_metalog_that_is_not_increasing_falls_back(self):
        from eeai.instruments.composed import metalog
        q = np.array([[0.1, 0.2, 0.3, 0.31, 0.9]])               # nearly flat, then a long tail
        f = metalog.Fit(q, np.array([2]))
        self.assertFalse(f.metalog[0])
        self.assertEqual(f.fallback_rate, 1.0)
        d = f.draw(np.random.default_rng(2), 200000)
        np.testing.assert_allclose(np.quantile(d[:, 0], f.probs), q[0], atol=0.01)

    def test_quantiles_must_increase(self):
        from eeai.instruments.composed import metalog
        with self.assertRaises(ValueError):
            metalog.Fit(np.array([[1, 1, 2, 3, 4]]), np.array([0]))


@needs_numpy
class TestIdentities(unittest.TestCase):
    def _world(self, Q2, P2=(1.0, 1.0)):
        """Two industries, one year (2026), one occupation; every other input neutral."""
        W, T, I_, O = 1, 1, 2, 1
        one = lambda *shape: np.ones(shape)
        base = {"N0": np.array([[60.0, 40.0]]), "H0": np.array([[100.0, 100.0]]), "E0": np.array([[0.05, 0.05]]),
                "lambda0": np.full((W, I_), 0.6), "sigma0": one(W, I_, O), "u0": np.full((W, O), 0.05),
                "n0": np.array([0.01]), "Pop0": np.array([0.2]), "omega0": one(W, O), "p10_0": np.array([500.0]),
                "p50_0": np.array([1000.0]), "p90_0": np.array([2500.0]), "ECI0": one(W), "C0": one(W),
                "sA0": np.full((W, O), 0.1), "sM0": np.full((W, O), 0.0), "rA0": np.full((W, O), 0.5), "rM0": np.full((W, O), 0.2)}
        fut = {"Q": np.array([[Q2]]), "P": np.array([[P2]]), "pi": one(W, T, I_), "h": np.full((W, T, I_), 2000.0),
               "K": one(W, T, I_), "lambda": np.full((W, T, I_), 0.6), "sigma": one(W, T, I_, O), "u": np.full((W, T, O), 0.05),
               "n": np.full((W, T), 0.01), "Pop": np.full((W, T), 0.2), "omega": one(W, T, O), "p10": np.full((W, T), 500.0),
               "p50": np.full((W, T), 1000.0), "p90": np.full((W, T), 2500.0), "ECI": one(W, T), "C": one(W, T),
               "sA": np.full((W, T, O), 0.1), "sM": np.full((W, T, O), 0.0), "rA": np.full((W, T, O), 0.5), "rM": np.full((W, T, O), 0.2)}
        return base, fut

    def test_the_fisher_chain_against_a_hand_computation(self):
        from eeai.instruments.composed import identities
        base, fut = self._world((1.10, 1.00), (0.80, 1.00))
        out, _ = identities.compute(base, fut, [1])
        # Weights 0.6/0.4 in 2025; in 2026 nominal 60*1.1*0.8 = 52.8 and 40, so 0.569/0.431.
        lasp = 0.6 * 1.10 + 0.4 * 1.00
        w1 = np.array([52.8, 40.0]) / 92.8
        paas = 1 / (w1[0] / 1.10 + w1[1] / 1.00)
        self.assertAlmostEqual(out["gdp_growth"][0, 1], (np.sqrt(lasp * paas) - 1) * 100, places=10)
        self.assertTrue(np.isnan(out["gdp_growth"][0, 0]))
        # Contributions (growth x average share) add up to the total approximately: here, with a 20%
        # price fall, to within 0.15 points of 5.73%.
        self.assertLess(abs(np.nansum(out["sector_contribution"][0, 1]) - out["gdp_growth"][0, 1]), 0.15)

    def test_real_pay_splits_exactly_into_its_three_factors(self):
        from eeai.instruments.composed import identities
        base, fut = self._world((1.07, 1.02), (1.05, 0.98))
        fut["lambda"] = np.array([[[0.55, 0.62]]])
        fut["pi"] = np.array([[[1.03, 1.01]]])
        fut["C"] = np.array([[1.03]])
        out, _ = identities.compute(base, fut, [1])
        lhs = out["real_pay_index"][0, 1]
        rhs = out["real_pay_lp"][0, 1] * out["real_pay_labor_share"][0, 1] * out["real_pay_price_gap"][0, 1]
        self.assertAlmostEqual(lhs, rhs, places=12)

    def test_growth_over_a_long_gap_is_the_average_annual_rate(self):
        from eeai.instruments.composed import identities
        base, fut = self._world((1.0, 1.0))
        fut = {k: np.concatenate([v, v], axis=1) for k, v in fut.items()}
        fut["Q"][0, 1] = 1.0 * 1.02 ** 5                     # 2035: five years of 2% from 2030
        out, _ = identities.compute(base, fut, [1, 5])
        self.assertAlmostEqual(out["gdp_growth"][0, 2], 2.0, places=8)

    def test_the_2025_identities_reproduce_the_placeholder_totals(self):
        from eeai.instruments.composed import simulate
        spec = M.load()
        record = synthetic.placeholder_record(spec)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict("os.environ", {"EEAI_PI_DIR": tmp}):
            rows = run.ask(MEMBERS[0], spec, record, TODAY, "x", harness_run=synthetic.harness_run(spec, record, TODAY),
                           synthetic=True)
        _, diag = simulate.simulate_system(spec, rows, 200, np.random.default_rng(0), np)
        official = {k.removeprefix("official."): v["value"] for k, v in record.items() if k.startswith("official.")}
        for k, v in diag["baseline_totals"].items():
            self.assertAlmostEqual(v, official[k], delta=abs(official[k]) * 1e-6, msg=k)


@needs_numpy
class TestSimulationAndDetailedForecast(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        spec = M.load()
        record = synthetic.placeholder_record(spec)
        run_id, cls.run_file = R.start(cls.dir / "runs", "composed", TODAY, synthetic=True)
        panel = {"k": len(MEMBERS), "members": [{"label": m["label"]} for m in MEMBERS]}
        with mock.patch.dict("os.environ", {"EEAI_PI_DIR": str(cls.dir / "pi")}):
            for m in reversed(MEMBERS):                         # rows land in the order calls finish
                R.append(cls.run_file, run.ask(m, spec, record, TODAY, run_id, panel=panel,
                                               harness_run=synthetic.harness_run(spec, record, TODAY), synthetic=True))
        cls.rows = R.read(cls.run_file)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_the_simulation_is_reproducible_and_complete(self):
        from eeai.instruments.composed import simulate
        a = simulate.run(self.run_file, worlds=300, seed=7)
        b = simulate.run(self.run_file, worlds=300, seed=7)
        self.assertEqual(json.dumps(a), json.dumps(b))
        self.assertEqual(a["systems"], ["Model A", "Model B"])      # panel order, not finish order
        self.assertEqual(set(a["summaries"]), {"Model A", "Model B", "ensemble"})
        self.assertEqual(set(a["summaries"]["ensemble"]), {"unconditional", "slow", "moderate", "rapid"})
        gdp = a["summaries"]["ensemble"]["unconditional"]["gdp_growth"]
        self.assertEqual(len(gdp), 10)                               # 2025, then the nine years asked
        self.assertEqual(a["percentiles"], [5, 10, 25, 50, 75, 90, 95])
        self.assertEqual(gdp[0], [None] * 7)
        self.assertTrue(all(c == sorted(c) for c in gdp[1:]))
        self.assertEqual(len(a["summaries"]["Model A"]["rapid"]["sector_growth"]), 22)
        self.assertTrue(a["synthetic"])

    def test_an_incomplete_model_is_skipped_and_named(self):
        from eeai.instruments.composed import simulate
        rows = copy.deepcopy(self.rows)
        for r in rows:
            if r["label"] == "Model B" and r["question_id"] == "Q.retail":
                r["forecasts"] = {}
        broken = self.dir / "broken.jsonl"
        broken.write_text("".join(json.dumps(r) + "\n" for r in rows))
        blob = simulate.run(broken, worlds=100)
        self.assertEqual(blob["systems"], ["Model A"])
        self.assertIn("Model B", blob["skipped"])

    def test_the_ensemble_is_the_weighted_mean_of_the_models(self):
        from eeai.instruments.composed import simulate
        panel = {"k": 2, "members": [{"label": "Model A", "weight": 3}, {"label": "Model B", "weight": 1}]}
        rows = [{**r, "panel": panel} for r in self.rows]
        weighted = self.dir / "weighted.jsonl"
        weighted.write_text("".join(json.dumps(r) + "\n" for r in rows))
        blob = simulate.run(weighted, worlds=100)
        self.assertEqual(blob["weights"], {"Model A": 0.75, "Model B": 0.25})
        a, b, ens = (blob["summaries"][k] for k in ("Model A", "Model B", "ensemble"))
        for at in (lambda s: s["unconditional"]["gdp_growth"][3][3],       # 2028's median
                   lambda s: s["rapid"]["sector_growth"][0][5][1]):          # the first industry, 2030's 10th
            self.assertAlmostEqual(at(ens), 0.75 * at(a) + 0.25 * at(b), delta=abs(at(ens)) * 1e-4)
        pa, pb = blob["probabilities"]["Model A"], blob["probabilities"]["Model B"]
        self.assertEqual(blob["probabilities"]["ensemble"],
                         {s: round(0.75 * pa[s] + 0.25 * pb[s], 2) for s in pa})
        # A skipped model gets no weight: the ensemble is the other model.
        for r in rows:
            if r["label"] == "Model B" and r["question_id"] == "Q.retail":
                r["forecasts"] = {}
        weighted.write_text("".join(json.dumps(r) + "\n" for r in rows))
        blob = simulate.run(weighted, worlds=100)
        self.assertEqual(blob["weights"], {"Model A": 1.0})
        self.assertEqual(blob["summaries"]["ensemble"], blob["summaries"]["Model A"])

    def summary(self, worlds=200):
        from eeai.instruments.composed import simulate
        if not hasattr(type(self), "_summary"):
            type(self)._summary = simulate.run(self.run_file, worlds=worlds)
        return type(self)._summary

    def test_the_detailed_forecast_is_in_the_surveys_cell_shape(self):
        s = self.summary()
        horizons = [h["id"] for h in next(q for q in json.loads(config.QUESTIONS.read_text())["questions"]
                                          if q["id"] == "gdp_growth")["horizons"]]
        d = forecasts.gdp((s["run_id"], s), self.rows, [("2025-01-01", 2.0)], horizons)
        self.assertEqual(d["years"], horizons)                                     # the question's dates are the model's
        self.assertEqual(d["models"], ["Model A", "Model B"])
        cell = d["ensemble"]["2030"]["moderate"]
        self.assertEqual(set(cell), {"p10", "p50", "p90"})
        self.assertLessEqual(cell["p10"], cell["p50"])
        self.assertLessEqual(cell["p50"], cell["p90"])
        pcts = s["percentiles"]
        self.assertEqual(cell["p50"], round(s["summaries"]["ensemble"]["moderate"]["gdp_growth"][5][pcts.index(50)], 3))
        self.assertEqual(set(d["by_model"]["Model A"]["2050"]), {"unconditional", "slow", "moderate", "rapid"})
        # Industries: the ensemble's cells and each model's medians, [industry][date].
        growth = d["sectors"]["ensemble"]["rapid"]["growth"]
        self.assertEqual((len(growth), len(growth[0])), (len(d["industries"]), len(horizons)))
        self.assertIsInstance(d["sectors"]["models"]["Model B"]["slow"]["contribution"][0][0], float)
        self.assertEqual(d["diagram"]["moderate"]["gdp_index"][0], 1.0)            # 2025 first, an index with 2025 = 1
        with self.assertRaisesRegex(ValueError, "not the question's"):
            forecasts.gdp((s["run_id"], s), self.rows, [], horizons[:-1])

    def test_each_models_industry_rationales_come_from_its_run(self):
        s = self.summary()
        d = forecasts.gdp((s["run_id"], s), self.rows)
        self.assertEqual(set(d["rationales"]), {"Model A", "Model B"})
        self.assertEqual(set(d["rationales"]["Model A"]), {"slow", "moderate", "rapid"})
        self.assertEqual(set(d["rationales"]["Model A"]["moderate"]), {i["id"] for i in M.load()["industries"]})
        self.assertEqual(forecasts.gdp((s["run_id"], s))["rationales"], {})

    def test_the_human_windows_restate_the_forecast_as_the_survey_asked(self):
        s = self.summary()
        d = forecasts.gdp((s["run_id"], s), self.rows, [("2024-01-01", 2.8), ("2025-01-01", 2.0)])
        pcts, ens = s["percentiles"], s["summaries"]["ensemble"]
        # 2030: the survey's window is growth from 2024 to 2029 -- 2025's published growth, then the model's 2025 to 2029.
        g = ens["rapid"]["gdp_index"][s["years"].index("2029")][pcts.index(50)]
        self.assertAlmostEqual(d["human"]["2030"]["rapid"]["p50"], ((1.02 * g) ** (1 / 5) - 1) * 100, places=3)
        self.assertEqual(d["human"]["growth_2025"], 2.0)
        # 2050: the model's own 2046-2050 average, the nearest window it has.
        self.assertEqual(d["human"]["2050"]["slow"]["p50"],
                         round(ens["slow"]["gdp_growth"][s["years"].index("2050")][pcts.index(50)], 3))
        # Without 2025's figure, 2030 is left out.
        self.assertEqual(forecasts.gdp((s["run_id"], s), self.rows)["human"]["2030"], {})

    def test_the_site_carries_the_detailed_forecast_and_the_models_files(self):
        from eeai import build
        from dashboard import page as kit
        s = self.summary()
        R.simulation_path(self.dir / "runs", s["run_id"]).write_text(json.dumps(s))
        site = self.dir / "site"
        build.main(SimpleNamespace(runs=str(self.dir / "runs"), out=None, site=str(site), json=None))
        self.assertEqual(sorted(p.name for p in site.iterdir() if p.is_file()), ["eeai-data.zip", "index.html"])
        html = (site / "index.html").read_bytes()
        data = json.loads(kit.blocks(html)["EEAI_DATA"].split(b"= ", 1)[1].rsplit(b";</script>", 1)[0])
        gdp = next(q for q in data["questions"] if q["id"] == "gdp_growth")
        self.assertEqual(gdp["basis"], "detailed")
        self.assertEqual(gdp["detailed"]["run_id"], s["run_id"])
        self.assertIsNone(gdp["human_question"])                    # its survey question asks something else
        self.assertTrue(data["synthetic"])                          # made-up model results make the page placeholder data
        self.assertTrue(all(q["basis"] is None and q["detailed"] is None for q in data["questions"] if q["id"] != "gdp_growth"))
        with zipfile.ZipFile(site / "eeai-data.zip") as z:
            names = z.namelist()
        self.assertIn("composed/quantiles.csv", names)
        self.assertIn("composed/runs/2026-11-18T0000Z-composed.jsonl", names)

    def test_the_download_leaves_out_the_2025_record(self):
        # baselines.csv holds IPUMS CPS totals, which may need IPUMS's permission to publish.
        from unittest.mock import patch
        from eeai.instruments.composed import export as mexport
        s = self.summary()
        record = self.dir / "baselines.csv"
        record.write_text("id,value,source,vintage\n")
        with patch.object(config, "COMPOSED_BASELINES", record):
            names = [name for name, _ in mexport.files((s["run_id"], s), self.rows)]
        self.assertIn("quantiles.csv", names)
        self.assertNotIn("baselines.csv", names)

    def test_a_publication_refuses_synthetic_or_incomplete_model_summaries(self):
        s = self.summary()
        with self.assertRaisesRegex(ValueError, "synthetic"):
            forecasts.check_publishable([(s["run_id"], s)])
        with self.assertRaisesRegex(ValueError, "incomplete"):
            forecasts.check_publishable([(s["run_id"], {**s, "synthetic": False, "skipped": {"Model B": "incomplete"}})])
        forecasts.check_publishable([(s["run_id"], {**s, "synthetic": False})], self.dir / "runs",
                                    [(s["run_id"], self.rows)])

    def test_a_publication_refuses_a_simulation_older_than_its_answers(self):
        from eeai.instruments.composed import simulate
        runs = self.dir / "stale"
        run_id = self.rows[0]["run_id"]
        first = [r for r in self.rows if r["label"] == "Model A"]
        R.append(R.answers_path(runs, run_id), first)
        s = {**simulate.run(R.answers_path(runs, run_id), worlds=50), "synthetic": False}
        forecasts.check_publishable([(run_id, s)], runs, [(run_id, first)])
        # run --resume adds Model B; the run is not simulated again
        R.append(R.answers_path(runs, run_id), [r for r in self.rows if r["label"] == "Model B"])
        with self.assertRaisesRegex(ValueError, "changed after it was simulated"):
            forecasts.check_publishable([(run_id, s)], runs, [(run_id, self.rows)])
        # a simulation from before the fingerprint: its models are compared
        old = {k: v for k, v in s.items() if k != "answers_sha256"}
        with self.assertRaisesRegex(ValueError, "not of the models that answered"):
            forecasts.check_publishable([(run_id, old)], runs, [(run_id, self.rows)])

    def test_a_model_with_no_scenario_probabilities_is_skipped(self):
        from eeai.instruments.composed import simulate
        rows = copy.deepcopy(self.rows)
        for r in rows:
            if r["label"] == "Model B" and r.get("call"):
                r["call"]["scenario_probabilities"] = None
        broken = self.dir / "no-probabilities.jsonl"
        broken.write_text("".join(json.dumps(r) + "\n" for r in rows))
        blob = simulate.run(broken, worlds=50)
        self.assertEqual(blob["skipped"], {"Model B": "no scenario probabilities"})
        with self.assertRaisesRegex(ValueError, "incomplete"):
            forecasts.check_publishable([(blob["run_id"], {**blob, "synthetic": False})])

    def test_a_run_outside_the_panel_is_never_published(self):
        from eeai.instruments.composed import simulate
        _, provenance = run.off_panel("anthropic/claude-sonnet-5-5")
        rows = [{**r, "panel": provenance} for r in self.rows if r["label"] == "Model A"]
        test = self.dir / "off-panel.jsonl"
        test.write_text("".join(json.dumps(r) + "\n" for r in rows))
        blob = simulate.run(test, worlds=50)
        self.assertTrue(blob["off_panel"])
        self.assertFalse(self.summary()["off_panel"])
        with self.assertRaisesRegex(ValueError, "outside the panel"):
            forecasts.check_publishable([(blob["run_id"], {**blob, "synthetic": False})])

    def test_a_summary_from_before_the_10th_and_90th_percentiles_is_refused(self):
        s = self.summary()
        old = {k: v for k, v in s.items() if k != "percentiles"}
        with self.assertRaisesRegex(ValueError, "simulate the run again"):
            forecasts.gdp((s["run_id"], old))

    def test_the_simulation_is_stored_in_the_runs_folder(self):
        from eeai.instruments.composed import simulate
        args = SimpleNamespace(run_id=self.run_file.parent.name, runs=str(self.dir / "runs"), worlds=50, seed=1)
        self.assertEqual(simulate.main(args), 0)
        self.assertEqual(json.loads((self.run_file.parent / "simulation.json").read_text())["run_id"], args.run_id)
        with self.assertRaises(SystemExit):
            simulate.main(SimpleNamespace(**{**vars(args), "run_id": "no-such-run"}))


if __name__ == "__main__":
    unittest.main()
