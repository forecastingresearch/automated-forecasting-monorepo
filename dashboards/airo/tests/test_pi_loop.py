"""redlines.pi_loop: call_workspace's contract with pi as the loop. A fake
`run` stands in for agent-box, so this needs neither pi nor the network."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from redlines import pi_loop, workspace_mode

REPO = Path(__file__).resolve().parent.parent


class FakeRun:
    """Records the harness.run call and plays back a finished pi workspace call."""

    def __init__(self, answer, usage=None, fatal=None):
        self.answer = answer
        self.usage = usage or {"turns": 5, "input_tokens": 100, "output_tokens": 20,
                               "cached_tokens": 900, "cost_usd": 0.25}
        self.fatal = fatal
        self.kw = None

    def __call__(self, **kw):
        self.kw = kw
        work = kw["workdir"]
        os.makedirs(work, exist_ok=True)
        return {"rc": 0, "seconds": 61.0, "answer": self.answer, "forced": False, "workdir": work,
                "fatal": self.fatal,
                "evidence": [{"tool": "web_search", "args": {"query": "q"}, "result": {"results": []}, "error": None}],
                "usage": dict(self.usage), "trace": os.path.join(work, "events.jsonl")}


class PiLoopTest(unittest.TestCase):
    def call(self, run, model="openai/responses/gpt-6-astra", **kw):
        usage = {"turns": 1, "cost_usd": 1.0}       # a failed earlier attempt's
        tmp = tempfile.mkdtemp()
        ws_dir = os.path.join(tmp, "ws")
        out = pi_loop.call_workspace(
            model,
            "Complete the AIRO forecasting survey inside your workspace.",
            files={"README.md": "# AIRO\n", "survey.md": "survey\n", "survey.json": "{}\n",
                   "validate.py": "print('OK')\n", "forecast.json": "{}\n"},
            readonly=workspace_mode.BASE_READONLY,
            submit_forecast=workspace_mode.workspace_submission_tool(),
            submit_validator=lambda: [],
            max_iters=40,
            usage=usage,
            workdir=tmp,
            workspace_dir=ws_dir,
            run=run,
            **kw,
        )
        return out, usage

    def test_runs_blind_workspace_through_pi(self):
        run = FakeRun({"rationale": "r", "key_sources": []})
        (answer, evidence, ws_dir), usage = self.call(run)
        kw = run.kw
        self.assertEqual(kw["model"], "openai/gpt-6-astra")          # pi's id, not the registry's route
        self.assertEqual(kw["thinking"], "xhigh")                    # redlines.llm.reasoning_for
        self.assertEqual(kw["max_turns"], 40)
        self.assertFalse(kw["cells_tool"])
        self.assertEqual(kw["research_tools"], ("web_search", "read_page"))
        self.assertNotIn("submit_cells", kw["tool_parameters"])
        self.assertIn("submit_forecast", kw["tool_parameters"])
        self.assertFalse(os.path.exists(os.path.join(ws_dir, "prior_history")))
        self.assertEqual(answer["rationale"], "r")
        self.assertEqual(evidence, [{"tool": "web_search", "args": {"query": "q"}, "result": {"results": []}}])
        self.assertEqual((usage["turns"], usage["cost_usd"]), (6, 1.25))             # added to the earlier attempt's
        self.assertEqual(usage["harness"]["name"], "pi")
        self.assertEqual(usage["harness"]["execution_mode"], "workspace")

    def test_default_workspace_call_has_no_turn_or_time_limit(self):
        run = FakeRun({"rationale": "r", "key_sources": []})
        tmp = tempfile.mkdtemp()
        pi_loop.call_workspace(
            "openai/responses/gpt-6-astra",
            "Complete the AIRO forecasting survey inside your workspace.",
            files={"README.md": "# AIRO\n", "survey.md": "survey\n", "survey.json": "{}\n",
                   "validate.py": "print('OK')\n", "forecast.json": "{}\n"},
            readonly=workspace_mode.BASE_READONLY,
            submit_forecast=workspace_mode.workspace_submission_tool(),
            submit_validator=lambda: [],
            workdir=tmp,
            workspace_dir=os.path.join(tmp, "ws"),
            run=run,
        )
        self.assertEqual(run.kw["max_turns"], 0)
        self.assertIsNone(run.kw["timeout"])

    def test_no_answer_raises_for_the_retry(self):
        with self.assertRaises(RuntimeError):
            self.call(FakeRun({}))

    def test_refused_call_surfaces_model_count_and_category_first(self):
        usage_in = {
            "turns": 12, "input_tokens": 100, "output_tokens": 50, "cached_tokens": 500, "cost_usd": 1.44,
            "refusals": 3, "refused": True,
            "refusal_details": [
                {"reply": 10, "stop_reason": "refusal", "stop_details_category": "bio"},
                {"reply": 11, "stop_reason": "refusal", "stop_details_category": "bio"},
                {"reply": 12, "stop_reason": "refusal", "stop_details_category": "bio"},
            ],
        }
        run = FakeRun({}, usage=usage_in, fatal="3 replies in a row failed (the last was refused by the provider)")
        with self.assertRaises(RuntimeError) as ctx:
            self.call(run, model="anthropic/claude-opus-5-6")
        msg = str(ctx.exception)
        self.assertTrue(
            msg.startswith(
                "provider refused 3 replies from anthropic/claude-opus-5-6 (category: bio); "
                "submit_forecast not called within 42 turns"
            )
        )
        self.assertIn("fatal: 3 replies in a row failed", msg)
        self.assertIn("'refusals': 3", msg)

    def test_malformed_refusal_fields_do_not_fail_an_answered_call(self):
        run = FakeRun({"rationale": "ok"}, usage={"turns": 5, "refusals": "many", "refusal_details": 5})
        (answer, _, _), usage = self.call(run)
        self.assertEqual(answer, {"rationale": "ok"})
        self.assertEqual(usage["turns"], 6)
        self.assertNotIn("refusals", usage)
        self.assertNotIn("refusal_details", usage)

    def test_the_calls_env_reaches_pi_without_touching_the_process(self):
        """The URL guard (redlines.tools.BLOCK_ENV) is per call: it goes to
        agent-box's harness.run(env=...), beside PI_CODING_AGENT_DIR, and never
        into os.environ, which the runner's workers share."""
        from redlines.tools import BLOCK_ENV
        run = FakeRun({"rationale": "r"})
        self.call(run, env={BLOCK_ENV: "airo\\.example"})
        self.assertEqual(run.kw["env"][BLOCK_ENV], "airo\\.example")
        self.assertIn("PI_CODING_AGENT_DIR", run.kw["env"])
        self.assertNotIn(BLOCK_ENV, os.environ)
        run = FakeRun({"rationale": "r"})
        self.call(run)
        self.assertNotIn(BLOCK_ENV, run.kw["env"])                       # off unless the call says so

    def test_redlines_reasoning_override_reaches_pi(self):
        run = FakeRun({"rationale": "r"})
        old = os.environ.get("REDLINES_REASONING")
        os.environ["REDLINES_REASONING"] = "low"
        try:
            _, usage = self.call(run, model="anthropic/claude-opus-5-6")
        finally:
            if old is None:
                os.environ.pop("REDLINES_REASONING", None)
            else:
                os.environ["REDLINES_REASONING"] = old
        self.assertEqual(run.kw["thinking"], "low")
        self.assertEqual(usage["reasoning_effort"], "low")


class HarnessSettingTest(unittest.TestCase):
    """The loop is a condition's setting (redlines/experiments.py)."""

    def test_the_published_experiment_runs_through_pi(self):
        from redlines import experiments
        airo = experiments.load("airo")
        self.assertEqual({c["harness"] for c in airo["conditions"].values()}, {"pi"})   # since combined-v9
        none = {k: airo["conditions"]["none"][k] for k in experiments.DEFAULTS}
        self.assertNotEqual(experiments.condition_sha256(none),                         # another loop is
                            experiments.condition_sha256(dict(none, harness="other")))    # another condition

    def test_the_runner_refuses_what_cannot_run(self):
        with tempfile.NamedTemporaryFile("w", suffix=".toml") as f:
            f.write('scenarios = "data/combined_conditions.json"\ninstrument = "minimal"\n'
                    'harness = "litellm"\n[conditions.a]\n')
            f.flush()
            r = subprocess.run([sys.executable, str(REPO / "code" / "run_unified.py"), "--experiment", f.name,
                                "--dry-run"], capture_output=True, text=True, cwd=REPO)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("harness 'litellm' is not one of ('pi',)", r.stderr)


if __name__ == "__main__":
    unittest.main()
