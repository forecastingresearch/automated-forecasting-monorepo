"""Tests for the EEAI economy model Phase 1 / Phase 2 phase-split runner."""
import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from eeai import config
from eeai.model import detailed as mdetailed
from eeai.model import export as mexport
from eeai.model import phase_split as PS
from eeai.model import run, synthetic
from eeai.model import spec as M

try:
    import numpy as np
except ImportError:
    np = None
needs_numpy = unittest.skipIf(np is None, "numpy is not installed")

TODAY = date(2026, 12, 8)
MEMBER = {
    "key": "claude-sonnet-5-5",
    "label": "Sonnet 5.5",
    "model": "anthropic/claude-sonnet-5-5",
    "reasoning": "max",
}


class TestPhaseSplitPlanning(unittest.TestCase):
    def setUp(self):
        self.spec = M.load()
        self.record = synthetic.placeholder_record(self.spec)

    def test_batches_partition_all_components_rationales_and_sets_exactly(self):
        batches = PS.plan_batches(self.spec)
        self.assertEqual(len(batches), 22)
        seen_cids = set()
        seen_whys = set()
        seen_pairs = set()
        by_id = {b["id"]: b for b in batches}
        for b in batches:
            self.assertIn(b["stage"], (1, 2, 3, 4))
            for dep in b["deps"]:
                if dep != "phase1":
                    self.assertIn(dep, by_id)
                    self.assertLess(by_id[dep]["stage"], b["stage"], f"{b['id']} depends on non-earlier {dep}")
            asked = PS.batch_asked(self.spec, b)
            for cid, pairs in asked.items():
                self.assertNotIn(cid, seen_cids, f"duplicate component {cid}")
                seen_cids.add(cid)
                for p in pairs:
                    self.assertNotIn((cid, p), seen_pairs)
                    seen_pairs.add((cid, p))
            for g, _ in b["rationales"]:
                self.assertNotIn(g, seen_whys, f"duplicate rationale {g}")
                seen_whys.add(g)
            # Every Phase 2 future batch stays compact (<= 77 components, <= 1,242 sets)
            if not b["baseline"]:
                self.assertLessEqual(len(b["components"]), 77, b["id"])
                self.assertLessEqual(PS.batch_n_sets(self.spec, b), 1242, b["id"])
        self.assertEqual(len(seen_cids), 1471)
        self.assertEqual(len(seen_whys), 211)
        self.assertEqual(len(seen_pairs), 21231)

    def test_prompts_are_flat_context_free_and_baseline_faithful(self):
        p1, p1_keys = PS.build_phase1_prompt(self.spec, self.record, TODAY)
        self.assertEqual(p1_keys, ["model_spec"])
        self.assertTrue(p1.startswith("Today is 2026-12-08."))
        self.assertIn("scenario_probabilities", p1)
        self.assertNotIn("get_cells", p1)
        self.assertNotIn("older calls are cut down", p1)
        for advice in ("base rate", "superforecast", "think step", "reference class"):
            self.assertNotIn(advice, p1.lower())

        batches = {b["id"]: b for b in PS.plan_batches(self.spec)}
        saved = {
            "Q.agriculture": {"2030": {"slow": {"q50": 1.08}, "moderate": {"q50": 1.12}, "rapid": {"q50": 1.25}}},
            "u.office": {"2030": {"slow": {"q50": 0.045}, "moderate": {"q50": 0.06}, "rapid": {"q50": 0.12}}},
            "sA.office": {"2030": {"slow": {"q50": 0.30}, "moderate": {"q50": 0.55}, "rapid": {"q50": 0.75}}},
        }
        mix_prompt, mix_keys = PS.build_batch_prompt(
            self.spec,
            batches["mix.01"],
            self.record,
            TODAY,
            phase1_spec="SHARED SPEC TEXT: rapid AI boosts software/info.",
            scenario_probabilities={"slow": 15, "moderate": 55, "rapid": 30},
            saved_forecasts=saved,
        )
        self.assertEqual(len(mix_keys), 44 + 6)
        self.assertIn("SHARED SPEC TEXT: rapid AI boosts software/info.", mix_prompt)
        self.assertIn("Phase 1 scenario probabilities: slow: 15%, moderate: 55%, rapid: 30%.", mix_prompt)
        self.assertIn("2025 sigma0 for agriculture:", mix_prompt)
        self.assertIn("Q.agriculture:", mix_prompt)
        self.assertIn("u.office:", mix_prompt)
        self.assertIn("sA.office:", mix_prompt)
        self.assertNotIn("get_cells", mix_prompt)
        self.assertNotIn("older calls are cut down", mix_prompt)
        self.assertIn("Do not precompute the entire batch before your first submit_cells call", mix_prompt)
        for advice in ("base rate", "superforecast", "think step", "reference class"):
            self.assertNotIn(advice, mix_prompt.lower())


class TestPhaseSplitExecution(unittest.TestCase):
    def setUp(self):
        self.spec = M.load()
        self.record = synthetic.placeholder_record(self.spec)

    def test_end_to_end_synthetic_phase_split_never_uses_flat_context(self):
        seen_calls = []
        full = synthetic.harness_run(self.spec, self.record, TODAY)

        def spy(**kw):
            seen_calls.append({
                "flat_context": kw.get("flat_context"),
                "allowed_keys": list(kw["allowed_keys"]),
                "max_turns": kw.get("max_turns"),
            })
            return full(**kw)

        with tempfile.TemporaryDirectory() as d:
            rows = run.ask(
                MEMBER,
                self.spec,
                self.record,
                TODAY,
                "2026-12-08T1800Z",
                split="phase",
                harness_run=spy,
                synthetic=True,
                checkpoint_dir=d,
                batch_workers=4,
            )
            self.assertEqual(len(seen_calls), 23)  # Phase 1 + 22 Phase 2 batches
            self.assertTrue(all(c["flat_context"] is None for c in seen_calls))
            self.assertEqual(seen_calls[0]["max_turns"], PS.PHASE1_MAX_TURNS)
            self.assertTrue(all(c["max_turns"] == PS.PHASE_MAX_TURNS for c in seen_calls[1:]))
            self.assertEqual(len(rows), 1471)
            call = rows[0]["call"]
            self.assertEqual(call["split"], "phase")
            self.assertEqual(call["values"], 21231)
            self.assertEqual(call["values_asked"], 21231)
            self.assertEqual(len(call["rationales"]), 211)
            self.assertIn("Synthetic Phase 1", call["phase1_spec"])
            self.assertTrue(all(r["problems"] == [] for r in rows))
            self.assertTrue(all(r["call"] is None for r in rows[1:]))
            # Checkpoints written atomically on disk
            ckpt = PS.CheckpointStore(d, "2026-12-08T1800Z", MEMBER["key"])
            self.assertTrue(ckpt.phase1_path.is_file())
            self.assertTrue(ckpt.spec_md_path.is_file())
            self.assertEqual(len(list(ckpt.batches_dir.glob("*.json"))), 22)

    def test_smoke_subset_and_resume_skips_completed_checkpoints_and_retries_refusal(self):
        full = synthetic.harness_run(self.spec, self.record, TODAY)
        invocations = []
        fail_once = {"done": False}

        def flaky(**kw):
            keys = list(kw["allowed_keys"])
            invocations.append(keys)
            res = full(**kw)
            # Fail mix.01 on its first call with a simulated Anthropic frontier_llm refusal
            if any(k.startswith("sigma.agriculture.") for k in keys) and not fail_once["done"]:
                fail_once["done"] = True
                res["cells"] = {}
                res["fatal"] = "refused"
                res["usage"] = {
                    **res["usage"],
                    "refusals": 1,
                    "refused": True,
                    "refusal_details": [{
                        "reply": 5,
                        "response_id": "msg_fake_refusal_01",
                        "stop_reason": "refusal",
                        "stop_details": {"type": "refusal", "category": "frontier_llm"},
                        "stop_details_category": "frontier_llm",
                    }],
                }
            return res

        with tempfile.TemporaryDirectory() as d:
            # Step 1: smoke subset (phase1 + output.01 + mix.01) with retries=0 so mix.01 stops incomplete
            rows_smoke = PS.ask_phase_split(
                MEMBER,
                self.spec,
                self.record,
                TODAY,
                "smoke-run-1",
                harness_run=flaky,
                synthetic=True,
                checkpoint_dir=d,
                batch_workers=1,
                only_batches=["output.01", "mix.01"],
                retries=0,
            )
            self.assertEqual(len(invocations), 3)  # phase1, output.01, mix.01 (failed)
            ckpt = PS.CheckpointStore(d, "smoke-run-1", MEMBER["key"])
            self.assertEqual(ckpt.load_phase1()["status"], "complete")
            self.assertEqual(ckpt.load_batch("output.01")["status"], "complete")
            self.assertEqual(ckpt.load_batch("mix.01")["status"], "incomplete")
            self.assertEqual(rows_smoke[0]["call"]["refusal_details"][0]["stop_details_category"], "frontier_llm")

            # Step 2: resume the same subset — phase1 and output.01 MUST NOT be re-run; only mix.01 runs!
            invocations.clear()
            rows_resumed = PS.ask_phase_split(
                MEMBER,
                self.spec,
                self.record,
                TODAY,
                "smoke-run-1",
                harness_run=flaky,
                synthetic=True,
                checkpoint_dir=d,
                batch_workers=1,
                only_batches=["output.01", "mix.01"],
                retries=0,
            )
            self.assertEqual(len(invocations), 1)  # ONLY mix.01!
            self.assertTrue(any(k.startswith("sigma.agriculture.") for k in invocations[0]))
            self.assertEqual(ckpt.load_batch("mix.01")["status"], "complete")
            # Refusal detail from prior incomplete attempt is preserved in checkpoint & assembled metadata
            self.assertEqual(rows_resumed[0]["call"]["refusal_details"][0]["response_id"], "msg_fake_refusal_01")

    @needs_numpy
    def test_phase_split_output_simulates_and_exports_identically(self):
        from eeai.model import simulate
        with tempfile.TemporaryDirectory() as d:
            runs_dir = Path(d) / "runs"
            ckpt_dir = Path(d) / "ckpts"
            runs_dir.mkdir()
            rows = run.ask(
                MEMBER,
                self.spec,
                self.record,
                TODAY,
                "2026-12-08T1800Z",
                split="phase",
                panel={"members": [{"label": MEMBER["label"]}]},
                harness_run=synthetic.harness_run(self.spec, self.record, TODAY),
                synthetic=True,
                checkpoint_dir=ckpt_dir,
                batch_workers=4,
            )
            run_file = runs_dir / "2026-12-08T1800Z.jsonl"
            run_file.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            sim = simulate.run(run_file, worlds=100, seed=42)
            self.assertEqual(sim["systems"], ["Sonnet 5.5"])
            self.assertEqual(sim["skipped"], {})
            det = mdetailed.gdp((sim["run_id"], sim), runs_dir)
            self.assertEqual(det["models"], ["Sonnet 5.5"])
            self.assertEqual(len(det["rationales"]["Sonnet 5.5"]["moderate"]), 22)
            files = dict(mexport.files((sim["run_id"], sim), runs_dir))
            self.assertIn("quantiles.csv", files)
            self.assertIn("rationales.csv", files)

    def test_forecastd_runner_adapter_sends_explicit_model_and_parses_stream_diagnostics(self):
        submitted_specs = []

        class FakeClient:
            def submit(self, spec, *, confirm_over_budget=False):
                submitted_specs.append((spec, confirm_over_budget))
                return {"job_id": "job_20261208T180000Z_abc123"}

            def wait_for_job(self, job_id, **_kw):
                return {"job_id": job_id, "status": "succeeded", "total_cost_usd": 1.25}

            def result(self, job_id):
                return {
                    "models": [{
                        "model_key": "claude-sonnet-5-5",
                        "status": "succeeded",
                        "cost_usd": 1.25,
                        "cells": {"model_spec": {"question_id": "model_spec", "spec": "Compact spec"}},
                        "answer": {
                            "scenario_probabilities": {"slow": 20, "moderate": 50, "rapid": 30},
                            "rationale": "ok",
                            "key_sources": ["https://example.com"],
                        },
                        "usage": {"turns": 3, "cost_usd": 1.25},
                    }],
                }

            def artifact(self, job_id, name):
                if name == "events.jsonl":
                    lines = [
                        json.dumps({
                            "type": "provider_stream_diagnostic",
                            "reply": 2,
                            "response_id": "msg_fd_01",
                            "stop_reason": "refusal",
                            "stop_details": {"type": "refusal", "category": "frontier_llm"},
                            "stop_details_category": "frontier_llm",
                            "refusal": True,
                        }),
                        json.dumps({
                            "type": "message_end",
                            "message": {
                                "role": "assistant",
                                "responseId": "msg_fd_01",
                                "stopReason": "error",
                                "rawStopReason": "refusal",
                                "errorMessage": "Blocked (test)",
                                "usage": {"input": 100, "output": 50, "cost": {"total": 0.1}},
                            },
                        }),
                    ]
                    return ("\n".join(lines) + "\n").encode("utf-8")
                if name == "evidence.json":
                    return json.dumps([{"tool": "web_search", "args": {"query": "US GDP"}, "result": {"results": [{"url": "u"}]}}]).encode("utf-8")
                raise FileNotFoundError(name)

        with tempfile.TemporaryDirectory() as d:
            runner = PS.make_forecastd_runner(client=FakeClient(), explicit_model=True, trace_dir=d)
            res = runner(
                "anthropic/claude-sonnet-5-5",
                "Test prompt",
                workdir=str(Path(d) / "phase1"),
                cell_schema=PS.phase1_cell_schema(),
                key_fields=["question_id"],
                allowed_keys=["model_spec"],
                submit_forecast={"description": "final"},
                flat_context=None,
            )
            self.assertEqual(len(submitted_specs), 1)
            job_spec, confirmed = submitted_specs[0]
            self.assertTrue(confirmed)
            self.assertEqual(job_spec["mode"], "raw_prompt")
            self.assertEqual(job_spec["ensemble"], {
                "rule": "explicit",
                "models": ["anthropic/claude-sonnet-5-5"],
                "require_all_keys": True,
            })
            self.assertNotIn("flat_context", job_spec)
            self.assertEqual(res["cells"]["model_spec"]["spec"], "Compact spec")
            self.assertEqual(res["usage"]["refusals"], 1)
            self.assertEqual(res["usage"]["refusal_details"][0]["stop_details_category"], "frontier_llm")
            self.assertEqual(res["usage"]["refusal_details"][0]["response_id"], "msg_fd_01")


if __name__ == "__main__":
    unittest.main()
