"""EEAI's economy model: the definition, the instrument, a run without calls, the metalog, the identities,
and the detailed forecast it gives the page."""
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

from eeai import config
from eeai.instruments.composed import clean as I
from eeai.instruments.composed import forecasts as mdetailed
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

    def test_the_scenarios_are_copied_in_and_every_transform_is_known(self):
        survey = json.loads((config.QUESTIONS).read_text(encoding="utf-8"))
        # The wording, verbatim; the survey's resolution rule for the scenario question is not the model's.
        wording = {k: v for k, v in survey["scenarios"].items() if k != "resolution"}
        self.assertEqual(self.spec["scenarios"], wording)
        for c in M.components(self.spec) + M.baselines(self.spec):
            self.assertIn(c["transform"], ("none", "log", "logit"))


class TestInstrument(unittest.TestCase):
    def setUp(self):
        self.spec = M.load()
        self.record = synthetic.placeholder_record(self.spec)

    def test_one_call_asks_everything_and_a_split_partitions_it(self):
        (one,) = I.calls(self.spec)
        everything = I.asked(self.spec, one)
        self.assertEqual(sum(len(p) for p in everything.values()), 21231)
        for split in ("scenario", "block"):
            seen = {}
            for call in I.calls(self.spec, split):
                for cid, pairs in I.asked(self.spec, call).items():
                    for p in pairs:
                        self.assertNotIn((cid, p), seen, f"{split}: {cid} {p} asked twice")
                        seen[(cid, p)] = call["id"]
            self.assertEqual(len(seen), 21231, split)

    def test_the_prompt_carries_the_definitions_and_no_advice(self):
        prompt, keys = I.build_prompt(self.spec, I.calls(self.spec)[0], self.record, TODAY)
        self.assertTrue(prompt.startswith("Today is 2026-11-18."))
        for needle in ("--- Q.<industry id>: Real value added", "--- sigma.<industry id>.<occupation id>",
                       "base.N0.construction: 1,320", "submit_forecast ONCE", "scenario_probabilities"):
            self.assertIn(needle, prompt)
        for advice in ("base rate", "superforecast", "think step", "reference class"):
            self.assertNotIn(advice, prompt.lower())
        self.assertEqual(len(keys), 760 + 711 + 1 + 3 * 70)
        # A retry asks only for what is missing.
        retry, rkeys = I.build_prompt(self.spec, I.calls(self.spec)[0], self.record, TODAY, only={"Q.retail", "why.base"})
        self.assertEqual(rkeys, ["Q.retail", "why.base"])
        self.assertIn("Still needed: Q.retail", retry)
        self.assertNotIn("sigma.<industry id>", retry)

    def test_a_delivery_is_bounded_well_under_a_replys_output_limit(self):
        """2026-12-03: nothing told the model how much one call could hold. The retry lost a 128,000-token
        reply whole, and the first run's calls stayed in a context that then overflowed."""
        (one,) = I.calls(self.spec)
        prompt, keys = I.build_prompt(self.spec, one, self.record, TODAY)
        submit_cells, submit_forecast = I.tools(self.spec, one)
        for tool in (submit_cells, submit_forecast):
            self.assertEqual(tool["parameters"]["properties"]["forecasts"]["maxItems"], I.MAX_CELLS_PER_CALL)
        self.assertIn(f"at most {I.MAX_CELLS_PER_CALL}", submit_cells["description"])
        per_cell = max(len(p) for p in I.asked(self.spec, one).values())
        self.assertEqual(per_cell, len(self.spec["years"]) * 3)
        # the largest call the schema lets through, against the smallest output limit on the panel
        # (Gemini 3.1 Pro's 65,536; the Claude and GPT models have 128,000), reasoning left room for
        self.assertLess(I.MAX_CELLS_PER_CALL * per_cell * I.TOKENS_PER_SET, 0.6 * 65536)
        # what the prompt asks for is a third of that again
        self.assertLess(I.SETS_PER_CALL * I.TOKENS_PER_SET, 20000)
        for needle in (f"at most {I.MAX_CELLS_PER_CALL} cells (components or rationales) per call",
                       f"about {I.SETS_PER_CALL} sets of quantiles, which is {I.SETS_PER_CALL // per_cell} components "
                       f"that have {per_cell} sets each",
                       "is refused whole", "is cut off and nothing in it is received",
                       "Your latest call stays whole", "older calls are cut down to their ids and rationales",
                       "only repeats them unchanged is refused", "every call must carry whole cells",
                       "get_cells reads saved cells back", "When nothing is missing, call submit_forecast ONCE"):
            self.assertIn(needle, prompt)
        for gone in ("as many calls as you like", "any cells not yet delivered"):
            self.assertNotIn(gone, prompt + submit_cells["description"] + submit_forecast["description"])
        # a retry for baselines only (one set each) does not speak of components with many sets
        retry, _ = I.build_prompt(self.spec, one, self.record, TODAY, only={"base.N0.retail"})
        self.assertIn(f"about {I.SETS_PER_CALL} sets of quantiles. A call", retry)

    def test_each_section_ends_with_its_rationales(self):
        """Asked at the end, as on the third run (2026-12-07), a rationale came after the reasoning behind
        it had left the conversation: one arrived of 211. Each is now asked where its numbers are."""
        (one,) = I.calls(self.spec)
        prompt, keys = I.build_prompt(self.spec, one, self.record, TODAY)
        self.assertNotIn("===== RATIONALES =====", prompt)
        for needle in ("Deliver section by section in the order above, each with its rationales",
                       "Send each rationale in the call that completes the components it covers"):
            self.assertIn(needle, prompt)
        why = [k for k in keys if k.startswith("why.")]
        self.assertEqual(len(why), 211)
        sections = prompt.split("\n===== ")
        listed = {s: [i for ln in s.split("\n") if ln.startswith("Rationales for this section: ")
                      for i in ln.removeprefix("Rationales for this section: ").split(", ")] for s in sections}
        for g in why:
            (home,) = [s for s in sections if g in listed[s]]  # listed once
            if g == "why.base":
                self.assertTrue(home.startswith("2025 BASELINES"))
            else:
                block = next(b for b in self.spec["blocks"] if b["id"] == g.split(".")[2])
                self.assertTrue(home.startswith(block["name"].upper()))
        # a retry for components alone asks for no rationales
        retry, keys = I.build_prompt(self.spec, one, self.record, TODAY, only={"Q.retail"})
        self.assertNotIn("Rationales for this section", retry)
        self.assertEqual(keys, ["Q.retail"])

    def test_the_estimate_is_the_first_runs_measure(self):
        """Sonnet 5.5, 2026-12-03: 6,572 sets took 377,620 tokens of cells (57 a set) and 413,125 of
        reasoning between them (63 a set); the estimate had 45 and none."""
        self.assertTrue(55 <= I.TOKENS_PER_SET <= 65)
        self.assertTrue(55 <= I.REASONING_PER_SET <= 70)
        (one,) = I.calls(self.spec)
        est = I.estimate(self.spec, one, "p" * 400)
        self.assertEqual(est["input_tokens"], 100)
        self.assertEqual(est["output_tokens"], 21231 * (I.TOKENS_PER_SET + I.REASONING_PER_SET) + 211 * 120)

    def test_clean_cell_keeps_what_was_asked_and_names_the_rest(self):
        every = M.by_id(self.spec)
        share, index = every["sigma.retail.sales"], every["Q.retail"]
        pairs = [("2026", "slow"), ("2027", "slow"), ("2028", "slow"), ("2029", "slow")]
        raw = {"forecasts": {"2026": {"slow": {"q05": .1, "q25": .2, "q50": .3, "q75": .4, "q95": .5}},
                             "2027": {"slow": {"q05": 0, "q25": .2, "q50": .3, "q75": .4, "q95": .5}},
                             "2028": {"slow": {"q05": .1, "q25": .3, "q50": .3, "q75": .4, "q95": .5}}}}
        got, problems = I.clean_cell(self.spec, share, raw, pairs)
        self.assertEqual(list(got), ["2026"])
        self.assertEqual(len(problems), 3)
        self.assertTrue(any("outside" in p for p in problems) and any("strictly" in p for p in problems)
                        and any("2029/slow: missing" in p for p in problems))
        neg = {"forecasts": {"2026": {"slow": {"q05": -1, "q25": .2, "q50": .3, "q75": .4, "q95": .5}}}}
        self.assertEqual(I.clean_cell(self.spec, index, neg, pairs[:1])[0], {})

    def test_probabilities(self):
        self.assertEqual(I.clean_probabilities(self.spec, {"scenario_probabilities": {"slow": 30, "moderate": 50, "rapid": 20.5}})[1], [])
        self.assertIsNone(I.clean_probabilities(self.spec, {"scenario_probabilities": {"slow": 30, "moderate": 30, "rapid": 20}})[0])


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
        (cls.dir / "runs").mkdir()
        cls.run_file = cls.dir / "runs" / "2026-11-18T0000Z.jsonl"
        panel = {"members": [{"label": m["label"]} for m in MEMBERS]}
        with open(cls.run_file, "w", encoding="utf-8") as f, \
                mock.patch.dict("os.environ", {"EEAI_PI_DIR": str(cls.dir / "pi")}):
            for m in reversed(MEMBERS):                         # rows land in the order calls finish
                for r in run.ask(m, spec, record, TODAY, cls.run_file.stem, panel=panel,
                                 harness_run=synthetic.harness_run(spec, record, TODAY), synthetic=True):
                    f.write(json.dumps(r) + "\n")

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
        rows = [json.loads(line) for line in self.run_file.read_text().splitlines()]
        for r in rows:
            if r["label"] == "Model B" and r["question_id"] == "Q.retail":
                r["forecasts"] = {}
        broken = self.dir / "broken.jsonl"
        broken.write_text("".join(json.dumps(r) + "\n" for r in rows))
        blob = simulate.run(broken, worlds=100)
        self.assertEqual(blob["systems"], ["Model A"])
        self.assertIn("Model B", blob["skipped"])

    def summary(self, worlds=200):
        from eeai.instruments.composed import simulate
        if not hasattr(type(self), "_summary"):
            type(self)._summary = simulate.run(self.run_file, worlds=worlds)
        return type(self)._summary

    def test_the_detailed_forecast_is_in_the_surveys_cell_shape(self):
        s = self.summary()
        horizons = [h["id"] for h in next(q for q in json.loads(config.QUESTIONS.read_text())["questions"]
                                          if q["id"] == "gdp_growth")["horizons"]]
        d = mdetailed.gdp((s["run_id"], s), self.dir / "runs", [("2025-01-01", 2.0)], horizons)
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
            mdetailed.gdp((s["run_id"], s), self.dir / "runs", [], horizons[:-1])

    def test_each_models_industry_rationales_come_from_its_run(self):
        s = self.summary()
        d = mdetailed.gdp((s["run_id"], s), self.dir / "runs")
        self.assertEqual(set(d["rationales"]), {"Model A", "Model B"})
        self.assertEqual(set(d["rationales"]["Model A"]), {"slow", "moderate", "rapid"})
        self.assertEqual(set(d["rationales"]["Model A"]["moderate"]), {i["id"] for i in M.load()["industries"]})
        self.assertEqual(mdetailed.gdp((s["run_id"], s), self.dir / "no-runs")["rationales"], {})

    def test_the_human_windows_restate_the_forecast_as_the_survey_asked(self):
        s = self.summary()
        d = mdetailed.gdp((s["run_id"], s), self.dir / "runs", [("2024-01-01", 2.8), ("2025-01-01", 2.0)])
        pcts, ens = s["percentiles"], s["summaries"]["ensemble"]
        # 2030: the survey's window is growth from 2024 to 2029 -- 2025's published growth, then the model's 2025 to 2029.
        g = ens["rapid"]["gdp_index"][s["years"].index("2029")][pcts.index(50)]
        self.assertAlmostEqual(d["human"]["2030"]["rapid"]["p50"], ((1.02 * g) ** (1 / 5) - 1) * 100, places=3)
        self.assertEqual(d["human"]["growth_2025"], 2.0)
        # 2050: the model's own 2046-2050 average, the nearest window it has.
        self.assertEqual(d["human"]["2050"]["slow"]["p50"],
                         round(ens["slow"]["gdp_growth"][s["years"].index("2050")][pcts.index(50)], 3))
        # Without 2025's figure, 2030 is left out.
        self.assertEqual(mdetailed.gdp((s["run_id"], s), self.dir / "runs")["human"]["2030"], {})

    def test_the_site_carries_the_detailed_forecast_and_the_models_files(self):
        from eeai import build
        from dashboard import page as kit
        s = self.summary()
        sims = self.dir / "sims"
        sims.mkdir(exist_ok=True)
        (sims / f"{s['run_id']}.json").write_text(json.dumps(s))
        site = self.dir / "site"
        build.main(SimpleNamespace(runs=str(self.dir / "no-survey-runs"), out=None, site=str(site), json=None,
                                   model_sims=str(sims), model_runs=str(self.dir / "runs")))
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
        self.assertIn("model/quantiles.csv", names)
        self.assertIn("model/runs/2026-11-18T0000Z.jsonl", names)

    def test_the_download_leaves_out_the_2025_record(self):
        # baselines.csv holds IPUMS CPS totals, which may need IPUMS's permission to publish.
        from unittest.mock import patch
        from eeai.instruments.composed import export as mexport
        s = self.summary()
        record = self.dir / "baselines.csv"
        record.write_text("id,value,source,vintage\n")
        with patch.object(config, "COMPOSED_BASELINES", record):
            names = [name for name, _ in mexport.files((s["run_id"], s), self.dir / "runs")]
        self.assertIn("quantiles.csv", names)
        self.assertNotIn("baselines.csv", names)

    def test_a_publication_refuses_synthetic_or_incomplete_model_summaries(self):
        s = self.summary()
        with self.assertRaisesRegex(ValueError, "synthetic"):
            mdetailed.check_publishable([(s["run_id"], s)])
        with self.assertRaisesRegex(ValueError, "incomplete"):
            mdetailed.check_publishable([(s["run_id"], {**s, "synthetic": False, "skipped": {"Model B": "incomplete"}})])
        mdetailed.check_publishable([(s["run_id"], {**s, "synthetic": False})])

    def test_a_run_outside_the_panel_is_never_published(self):
        from eeai.instruments.composed import simulate
        _, provenance = run.off_panel("anthropic/claude-sonnet-5-5")
        rows = [json.loads(line) for line in self.run_file.read_text().splitlines()]
        rows = [{**r, "panel": provenance} for r in rows if r["label"] == "Model A"]
        test = self.dir / "off-panel.jsonl"
        test.write_text("".join(json.dumps(r) + "\n" for r in rows))
        blob = simulate.run(test, worlds=50)
        self.assertTrue(blob["off_panel"])
        self.assertFalse(self.summary()["off_panel"])
        with self.assertRaisesRegex(ValueError, "outside the panel"):
            mdetailed.check_publishable([(blob["run_id"], {**blob, "synthetic": False})])

    def test_a_summary_from_before_the_10th_and_90th_percentiles_is_refused(self):
        s = self.summary()
        old = {k: v for k, v in s.items() if k != "percentiles"}
        with self.assertRaisesRegex(ValueError, "simulate its run file again"):
            mdetailed.gdp((s["run_id"], old))

    def test_a_synthetic_run_is_never_simulated_into_results(self):
        from eeai.instruments.composed import simulate
        with self.assertRaises(SystemExit):
            simulate.main(SimpleNamespace(run_file=str(self.run_file), out=None, worlds=10, seed=1))


if __name__ == "__main__":
    unittest.main()
