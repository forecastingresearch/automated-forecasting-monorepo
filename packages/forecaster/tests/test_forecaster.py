"""fri_forecaster: the shared pi harness, against a fake `pi` (no network, no spend)."""
import json
import os
import stat
import sys
import tempfile
import textwrap
import unittest
import unittest.mock

from fri_forecaster import harness

FAKE_PI = textwrap.dedent("""\
    #!{py}
    import json, os, sys
    out = os.environ["FORECASTER_OUT"]
    open(os.path.join(out, "stdin.txt"), "w").write(sys.stdin.read())   # the prompt, as pi would read it
    json.dump({{k: os.environ.get(k) for k in ("PI_CODING_AGENT_DIR", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_OAUTH_TOKEN", "ANTHROPIC_API_KEY")}},
              open(os.path.join(out, "env.json"), "w"))
    if os.environ.get("FAKE_API_ERROR"):   # a provider error: pi ends the turn, exit 0, no cells
        print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "stopReason": "error",
                                                             "errorMessage": os.environ["FAKE_API_ERROR"], "usage": {{"input": 3}}}}}}))
        sys.exit(0)
    spec = json.load(open(os.path.join(out, "spec.json")))
    keys = spec["allowed_keys"]
    field = spec["key_fields"][0]
    if spec["tools"].get("submit_cells"):
        with open(os.path.join(out, "pieces.jsonl"), "w") as f:
            f.write(json.dumps({{"forecasts": [{{field: keys[0], "probability": 0.1}}, {{field: "bogus", "probability": 0.9}}]}}) + "\\n")
    p = float(os.environ.get("FAKE_P", "0.3"))
    final = [{{field: k, "probability": p}} for k in keys[(0 if os.environ.get("FAKE_ALL") else 1):]]
    json.dump({{"answer": {{"forecasts": final, "rationale": "because", "key_sources": ["u"]}}}}, open(os.path.join(out, "final.json"), "w"))
    ev = [{{"type": "tool_execution_start", "toolCallId": "c1", "toolName": "web_search", "args": {{"query": "q"}}}},
          {{"type": "tool_execution_end", "toolCallId": "c1", "toolName": "web_search", "result": {{"details": {{"results": [1, 2]}}}}}},
          {{"type": "tool_execution_start", "toolCallId": "c2", "toolName": "read_page", "args": {{"url": "u"}}}},
          {{"type": "tool_execution_end", "toolCallId": "c2", "toolName": "read_page", "result": {{"details": {{"text": "", "error": "page read failed"}}}}}},
          {{"type": "tool_execution_end", "toolName": "submit_forecast", "args": {{}}, "result": {{}}}},
          {{"type": "message_end", "message": {{"role": "assistant", "usage": {{"input": 10, "output": 5, "cacheRead": 2, "cost": {{"total": 0.01}}}}}}}},
          {{"type": "message_end", "message": {{"role": "assistant", "usage": {{"input": 1, "output": 1, "cost": {{"total": 0.02}}}}}}}}]
    for e in ev:
        print(json.dumps(e))
    """)


def fake_pi(d):
    p = os.path.join(d, "pi")
    open(p, "w").write(FAKE_PI.format(py=sys.executable))
    os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
    return p


SCHEMA = {"type": "object", "properties": {"k": {"type": "string"}, "probability": {"type": "number"}}}
DESC = {"web_search": "s", "read_page": "r", "submit_cells": "c", "submit_forecast": "f"}


class HarnessTest(unittest.TestCase):
    def test_run_merges_pieces_and_final(self):
        with tempfile.TemporaryDirectory() as d:
            res = harness.run(model="m/x", system="S", prompt="P", workdir=os.path.join(d, "w"),
                              cell_schema=SCHEMA, key_fields=["k"], allowed_keys=["a", "b", "c"],
                              tool_descriptions=DESC, pi=fake_pi(d))
            self.assertEqual(res["rc"], 0)
            self.assertEqual(open(os.path.join(res["workdir"], "stdin.txt")).read(), "P")   # the prompt, on stdin
            self.assertEqual(res["cells"]["a"]["probability"], 0.1)   # from a piece
            self.assertEqual(res["cells"]["c"]["probability"], 0.3)   # from the final
            self.assertIsNone(res["usage"]["api_error"])
            self.assertEqual(os.listdir(os.path.join(d, "w")), ["attempt-1"])   # one call, no retry
            self.assertNotIn("bogus", res["cells"])                   # pieces filtered to allowed keys
            self.assertEqual(res["delivery"], {"cells_calls": 1, "cells_in_pieces": 1, "cells_in_final": 2})
            self.assertEqual(len(res["evidence"]), 2)                 # submit tools are not evidence
            self.assertEqual(res["evidence"][0]["args"], {"query": "q"})   # args joined from the start event
            self.assertEqual(res["evidence"][1]["error"], "page read failed")
            self.assertEqual((res["usage"]["research_ok"], res["usage"]["research_failed"]), (1, 1))
            self.assertTrue(res["workdir"].endswith("attempt-1"))
            u = res["usage"]
            self.assertEqual((u["turns"], u["input_tokens"], u["output_tokens"], u["cached_tokens"]), (2, 11, 6, 2))
            self.assertAlmostEqual(u["cost_usd"], 0.03)
            self.assertEqual(res["answer"]["rationale"], "because")

    def test_retry_gets_a_fresh_attempt(self):
        """A second call never reads the first call's final.json."""
        with tempfile.TemporaryDirectory() as d:
            kw = dict(model="m/x", system="S", prompt="P", workdir=os.path.join(d, "w"), cell_schema=SCHEMA,
                      key_fields=["k"], allowed_keys=["a", "b"], tool_descriptions=DESC)
            harness.run(pi=fake_pi(d), **kw)
            broken = os.path.join(d, "broken")
            open(broken, "w").write("#!/bin/sh\nexit 1\n")
            os.chmod(broken, 0o755)
            res = harness.run(pi=broken, **kw)
            self.assertTrue(res["workdir"].endswith("attempt-2"))
            self.assertEqual(res["cells"], {})
            self.assertEqual(res["answer"], {})

    def test_final_cells_outside_allowed_dropped(self):
        with tempfile.TemporaryDirectory() as d:
            json.dump({"answer": {"forecasts": [{"k": "a", "probability": 0.2}, {"k": "zzz", "probability": 0.9}]}},
                      open(os.path.join(d, "final.json"), "w"))
            cells, _, _ = harness.collect(d, ["k"], ["a"])
            self.assertEqual(list(cells), ["a"])

    def test_spec_offers_only_requested_tools(self):
        with tempfile.TemporaryDirectory() as d:
            spec = harness.write_spec(d, cell_schema=SCHEMA, key_fields=["k"], allowed_keys=["a"],
                                      tool_descriptions={"submit_forecast": "f"}, research_tools=(),
                                      cells_tool=False)
            self.assertEqual(list(spec["tools"]), ["submit_forecast"])
            self.assertEqual(spec["research_tools"], [])

    def test_command_loads_extension_without_builtins(self):
        cmd = harness.pi_command("m/x", "/w/system.txt", thinking="max", pi="pi")
        for flag in ("--no-builtin-tools", "--no-extensions", "--no-skills", "--no-prompt-templates", "--no-context-files"):
            self.assertIn(flag, cmd)
        self.assertEqual(harness.pi_command("m/x", "S", pi="/x/cli.js")[:2], ["node", "/x/cli.js"])
        self.assertEqual(cmd[cmd.index("-e") + 1], harness.EXT)
        self.assertTrue(os.path.exists(harness.EXT))
        # No prompt text in argv: the prompt goes on stdin and the system
        # prompt in a file (harness.PROMPT_ON_STDIN).
        self.assertEqual(cmd[-2:], ["--system-prompt", "/w/system.txt"])
        self.assertTrue(harness.PROMPT_ON_STDIN)

    def test_pinned_pi_version_matches_package_json(self):
        pkg_dir = os.path.dirname(harness.HERE)
        pkg = json.load(open(os.path.join(pkg_dir, "package.json"), encoding="utf-8"))
        self.assertEqual(harness.PINNED_PI_VERSION, "1.10.0")
        self.assertEqual(pkg["dependencies"]["@earendil-works/pi-coding-agent"], harness.PINNED_PI_VERSION)
        lock = json.load(open(os.path.join(pkg_dir, "package-lock.json"), encoding="utf-8"))
        self.assertEqual(lock["packages"][""]["dependencies"]["@earendil-works/pi-coding-agent"], harness.PINNED_PI_VERSION)
        self.assertEqual(
            lock["packages"]["node_modules/@earendil-works/pi-coding-agent"]["version"],
            harness.PINNED_PI_VERSION,
        )


    def test_a_provider_error_is_surfaced_and_retried_in_fresh_attempts(self):
        with tempfile.TemporaryDirectory() as d:
            os.environ["FAKE_API_ERROR"] = "400 You're out of extra usage"
            backoff, harness.RETRY_BACKOFF = harness.RETRY_BACKOFF, 0
            try:
                res = harness.run(model="m/x", system="S", prompt="P", workdir=os.path.join(d, "w"),
                                  cell_schema=SCHEMA, key_fields=["k"], allowed_keys=["a"],
                                  tool_descriptions=DESC, pi=fake_pi(d), retries=2)
            finally:
                os.environ.pop("FAKE_API_ERROR")
                harness.RETRY_BACKOFF = backoff
            self.assertEqual(res["cells"], {})
            self.assertEqual(res["rc"], 0)                                         # pi exits 0 on a provider error
            self.assertIn("out of extra usage", res["usage"]["api_error"])
            self.assertEqual(sorted(os.listdir(os.path.join(d, "w"))), ["attempt-1", "attempt-2", "attempt-3"])
            self.assertTrue(res["workdir"].endswith("attempt-3"))

    def test_a_refused_reply_is_counted_apart_from_a_provider_error(self):
        def reply(**message):
            return json.dumps({"type": "message_end", "message": dict({"role": "assistant", "usage": {}}, **message)})
        refused = [  # as pi 0.99.2 hands them on: Anthropic (the refusal's explanation is the message), OpenAI, Gemini
            {"stopReason": "error", "rawStopReason": "refusal", "errorMessage": "This request was declined (fictional)."},
            {"stopReason": "error", "errorMessage": "The model refused to complete the request"},
            {"stopReason": "error", "rawStopReason": "sensitive", "errorMessage": "Provider stopped with: sensitive"},
            {"stopReason": "error", "rawStopReason": "content_filter", "errorMessage": "Provider finish_reason: content_filter"},
            {"stopReason": "error", "rawStopReason": "incomplete.content_filter", "errorMessage": "incomplete: content_filter"},
            {"stopReason": "error", "rawStopReason": "SAFETY", "errorMessage": "Provider stopped with: SAFETY"},
        ]
        errors = [
            {"stopReason": "error", "errorMessage": "529 {\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}"},
            {"stopReason": "error", "errorMessage": "prompt is too long: 1000010 tokens > 1000000 maximum"},
            {"stopReason": "error", "rawStopReason": "network_error", "errorMessage": "Provider finish_reason: network_error"},
            {"stopReason": "error", "rawStopReason": "MALFORMED_FUNCTION_CALL",
             "errorMessage": "Provider stopped with: MALFORMED_FUNCTION_CALL"},
            {"stopReason": "length", "rawStopReason": "max_tokens"},
            {"stopReason": "stop", "rawStopReason": "refusal"},      # only a reply that ended in an error
            {"stopReason": "toolUse"},
        ]
        self.assertEqual([harness.is_refusal(m) for m in refused], [True] * len(refused))
        self.assertEqual([harness.is_refusal(m) for m in errors], [False] * len(errors))
        _, usage = harness.parse_events([reply(**errors[0]), reply(**refused[0]), reply(stopReason="toolUse")])
        self.assertEqual((usage["refusals"], usage["refused"], usage["turns"]), (1, False, 3))
        self.assertTrue(usage["api_error"].startswith("This request was declined"))     # still an error of the call
        _, usage = harness.parse_events([reply(stopReason="toolUse"), reply(**refused[0]), reply(**refused[3])])
        self.assertEqual((usage["refusals"], usage["refused"]), (2, True))
        _, usage = harness.parse_events([reply(**errors[0]), reply(stopReason="stop")])
        self.assertEqual((usage["refusals"], usage["refused"]), (0, False))

    def test_pi_is_billed_to_api_keys_only(self):
        kw = dict(system="S", prompt="P", cell_schema=SCHEMA, key_fields=["k"], allowed_keys=["a"], tool_descriptions=DESC)
        with tempfile.TemporaryDirectory() as d:
            saved = {k: os.environ.pop(k, None) for k in ("PI_CODING_AGENT_DIR", "ANTHROPIC_API_KEY") + harness.LOGIN_TOKENS}
            os.environ.update(ANTHROPIC_AUTH_TOKEN="bearer", ANTHROPIC_OAUTH_TOKEN="oauth", ANTHROPIC_API_KEY="sk-test")
            try:
                res = harness.run(model="anthropic/x", workdir=os.path.join(d, "w1"), pi=fake_pi(d), **kw)
                seen = json.load(open(os.path.join(res["workdir"], "env.json")))
                self.assertEqual(seen, {"PI_CODING_AGENT_DIR": harness.AGENT_DIR, "ANTHROPIC_AUTH_TOKEN": None,
                                        "ANTHROPIC_OAUTH_TOKEN": None, "ANTHROPIC_API_KEY": "sk-test"})
                self.assertFalse(os.path.exists(os.path.join(harness.AGENT_DIR, "auth.json")))
                # the caller's agent directory is honoured ...
                agent = os.path.join(d, "agent")
                res = harness.run(model="anthropic/x", workdir=os.path.join(d, "w2"), pi=fake_pi(d),
                                  env={"PI_CODING_AGENT_DIR": agent}, **kw)
                self.assertEqual(json.load(open(os.path.join(res["workdir"], "env.json")))["PI_CODING_AGENT_DIR"], agent)
                # ... unless it holds a login
                json.dump({"anthropic": {"type": "oauth", "access": "a", "refresh": "r"}, "openai": {"type": "api_key", "key": "k"}},
                          open(os.path.join(agent, "auth.json"), "w"))
                with self.assertRaises(RuntimeError) as e:
                    harness.run(model="anthropic/x", workdir=os.path.join(d, "w3"), pi=fake_pi(d),
                                env={"PI_CODING_AGENT_DIR": agent}, **kw)
                self.assertIn("login for anthropic", str(e.exception))
                # and the provider's key must be there, before anything is written
                with self.assertRaises(RuntimeError) as e:
                    harness.run(model="anthropic/x", workdir=os.path.join(d, "w4"), pi=fake_pi(d),
                                env={"ANTHROPIC_API_KEY": ""}, **kw)
                self.assertIn("ANTHROPIC_API_KEY is not set", str(e.exception))
                self.assertFalse(os.path.exists(os.path.join(d, "w3")))
                self.assertFalse(os.path.exists(os.path.join(d, "w4")))
                harness.run(model="unknown-provider/x", workdir=os.path.join(d, "w5"), pi=fake_pi(d), **kw)   # no rule, no check
            finally:
                for k, v in saved.items():
                    os.environ.pop(k, None)
                    if v is not None:
                        os.environ[k] = v


class ToolCliTest(unittest.TestCase):
    def test_retries_on_429_only(self):
        from fri_forecaster import tool_cli
        out = iter([{"error": "web search failed: HTTP Error 429: Too Many Requests"}, {"results": []}])
        waits = []
        self.assertEqual(tool_cli.call(lambda **a: next(out), {}, sleep=waits.append), {"results": []})
        self.assertEqual(len(waits), 1)
        waits.clear()
        self.assertEqual(tool_cli.call(lambda **a: {"error": "page read failed: 404"}, {}, sleep=waits.append),
                         {"error": "page read failed: 404"})
        self.assertEqual(waits, [])

    def test_call_extra_module_with_relative_imports_and_signatures(self):
        import subprocess
        from fri_forecaster import tool_cli
        with tempfile.TemporaryDirectory() as d:
            pkg = os.path.join(d, "demo_extra_pkg")
            os.makedirs(pkg)
            open(os.path.join(pkg, "__init__.py"), "w").write("")
            open(os.path.join(pkg, "helper.py"), "w").write("FACTOR = 3\n")
            open(os.path.join(pkg, "handlers.py"), "w").write(textwrap.dedent("""\
                from . import helper

                def with_workdir(params, *, workdir, bias=0):
                    print("stray stdout should go to stderr")
                    return {"val": params["x"] * helper.FACTOR + bias, "workdir": workdir}

                def params_only(params):
                    return {"doubled": params["x"] * 2}

                def kw_only(*, params, workdir):
                    return {"k": params["k"], "w": workdir}

                def var_kw(**kw):
                    return {"keys": sorted(kw)}

                def broken(params):
                    raise RuntimeError("boom!")

                def nan_result(params):
                    return {"x": float("nan")}
            """))
            sys.path.insert(0, d)
            try:
                res = tool_cli.call_extra(
                    {"module": "demo_extra_pkg.handlers", "function": "with_workdir", "kwargs": {"bias": 1}},
                    {"x": 4}, "/tmp/wd",
                )
                self.assertEqual(res, {"ok": True, "result": {"val": 13, "workdir": "/tmp/wd"}})
                self.assertEqual(
                    tool_cli.call_extra({"module": "demo_extra_pkg.handlers", "function": "params_only"}, {"x": 5}, "/tmp/wd"),
                    {"ok": True, "result": {"doubled": 10}},
                )
                self.assertEqual(
                    tool_cli.call_extra({"module": "demo_extra_pkg.handlers", "function": "kw_only"}, {"k": "a"}, "/tmp/wd"),
                    {"ok": True, "result": {"k": "a", "w": "/tmp/wd"}},
                )
                self.assertEqual(
                    tool_cli.call_extra({"module": "demo_extra_pkg.handlers", "function": "var_kw", "kwargs": {"c": 1}}, {"k": "a"}, "/tmp/wd"),
                    {"ok": True, "result": {"keys": ["c", "params", "workdir"]}},
                )
                err = tool_cli.call_extra({"module": "demo_extra_pkg.handlers", "function": "broken"}, {}, "/tmp/wd")
                self.assertFalse(err["ok"])
                self.assertIn("RuntimeError: boom!", err["error"])
                nan_err = tool_cli.call_extra({"module": "demo_extra_pkg.handlers", "function": "nan_result"}, {}, "/tmp/wd")
                self.assertFalse(nan_err["ok"])
                self.assertIn("ValueError", nan_err["error"])
            finally:
                sys.path.remove(d)
                for m in [k for k in sys.modules if k == "demo_extra_pkg" or k.startswith("demo_extra_pkg.")]:
                    sys.modules.pop(m, None)

            # End-to-end CLI invocation via stdin, including stdout redirection and malformed stdin
            env = dict(os.environ, PYTHONPATH=d + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""))
            proc = subprocess.run(
                [sys.executable, harness.TOOL_CLI, "call"],
                input=json.dumps({
                    "handler": {"module": "demo_extra_pkg.handlers", "function": "with_workdir", "kwargs": {"bias": 2}},
                    "params": {"x": 7},
                    "workdir": "/tmp/wd",
                }),
                text=True, capture_output=True, env=env, check=True,
            )
            self.assertEqual(json.loads(proc.stdout), {"ok": True, "result": {"val": 23, "workdir": "/tmp/wd"}})
            self.assertIn("stray stdout should go to stderr", proc.stderr)
            bad = subprocess.run(
                [sys.executable, harness.TOOL_CLI, "call"],
                input="{not json", text=True, capture_output=True, env=env, check=True,
            )
            bad_out = json.loads(bad.stdout)
            self.assertFalse(bad_out["ok"])
            self.assertIn("JSONDecodeError", bad_out["error"])

    def test_call_extra_file_and_load_cells(self):
        from fri_forecaster import tool_cli
        with tempfile.TemporaryDirectory() as d:
            harness.write_spec(d, cell_schema=SCHEMA, key_fields=["k"], allowed_keys=["a", "b"],
                               tool_descriptions=DESC)
            # Before pieces.jsonl exists
            self.assertEqual(tool_cli.load_cells(d), {})
            with open(os.path.join(d, "pieces.jsonl"), "w") as f:
                f.write(json.dumps({"forecasts": [{"k": "a", "probability": 0.2}, {"k": "bogus", "probability": 0.9}]}) + "\n")
                f.write(json.dumps({"forecasts": [{"k": "a", "probability": 0.4}]}) + "\n")
            self.assertEqual(tool_cli.load_cells(d), {"a": {"k": "a", "probability": 0.4}})

            tool_file = os.path.join(d, "my_tool.py")
            open(tool_file, "w").write(textwrap.dedent("""\
                from fri_forecaster.tool_cli import load_cells

                def inspect_cells(params, *, workdir):
                    cells = load_cells(workdir)
                    return {"keys": sorted(cells), "p": {k: c["probability"] for k, c in cells.items()},
                            "tag": params.get("tag")}
            """))
            res = tool_cli.call_extra({"file": tool_file, "function": "inspect_cells"}, {"tag": "t1"}, d)
            self.assertEqual(res, {"ok": True, "result": {"keys": ["a"], "p": {"a": 0.4}, "tag": "t1"}})


class ExtraToolsValidationTest(unittest.TestCase):
    def _valid(self, **overrides):
        base = {
            "name": "check_model",
            "description": "Check composed forecast",
            "parameters": {"type": "object", "properties": {"horizon": {"type": "string"}}, "required": ["horizon"]},
            "handler": {"module": "eeai.model.tools", "function": "check_composed", "kwargs": {"n": 10}},
        }
        base.update(overrides)
        return base

    def test_empty_or_none_omitted_from_spec(self):
        with tempfile.TemporaryDirectory() as d:
            spec_none = harness.write_spec(d, cell_schema=SCHEMA, key_fields=["k"], allowed_keys=["a"],
                                           tool_descriptions=DESC, extra_tools=None)
            self.assertNotIn("extra_tools", spec_none)
            spec_empty = harness.write_spec(d, cell_schema=SCHEMA, key_fields=["k"], allowed_keys=["a"],
                                            tool_descriptions=DESC, extra_tools=[])
            self.assertNotIn("extra_tools", spec_empty)

    def test_normalizes_module_and_file_entries(self):
        with tempfile.TemporaryDirectory() as d:
            rel_file = os.path.join("some", "tool.py")
            spec = harness.write_spec(
                d, cell_schema=SCHEMA, key_fields=["k"], allowed_keys=["a"], tool_descriptions=DESC,
                extra_tools=[
                    self._valid(prune_result=True, timeout_seconds=30),
                    {
                        "name": "file_tool",
                        "description": "From file",
                        "parameters": {"type": "object"},
                        "handler": {"file": rel_file, "function": "run_it"},
                    },
                ],
            )
            et = spec["extra_tools"]
            self.assertEqual(len(et), 2)
            self.assertEqual(et[0]["prune_result"], True)
            self.assertEqual(et[0]["timeout_seconds"], 30.0)
            self.assertEqual(et[0]["handler"], {"module": "eeai.model.tools", "function": "check_composed", "kwargs": {"n": 10}})
            self.assertEqual(et[1]["prune_result"], False)
            self.assertEqual(et[1]["timeout_seconds"], 60.0)
            self.assertEqual(et[1]["handler"], {"file": os.path.abspath(rel_file), "function": "run_it"})

    def test_rejects_invalid_configs_fail_fast(self):
        bad_cases = [
            ("not a list", "oops"),
            ("entry not dict", ["x"]),
            ("unknown key", [self._valid(prune_results=True)]),
            ("bad name", [self._valid(name="1bad")]),
            ("bad name space", [self._valid(name="bad name")]),
            ("reserved submit_cells", [self._valid(name="submit_cells")]),
            ("reserved submit_forecast", [self._valid(name="submit_forecast")]),
            ("reserved get_cells", [self._valid(name="get_cells")]),
            ("reserved web_search", [self._valid(name="web_search")]),
            ("reserved read_page", [self._valid(name="read_page")]),
            ("duplicate name", [self._valid(name="dup"), self._valid(name="dup")]),
            ("empty desc", [self._valid(description="   ")]),
            ("non-object schema", [self._valid(parameters={"type": "string"})]),
            ("missing schema type", [self._valid(parameters={"properties": {}})]),
            ("bad properties", [self._valid(parameters={"type": "object", "properties": []})]),
            ("bad required", [self._valid(parameters={"type": "object", "required": [1]})]),
            ("non-json schema", [self._valid(parameters={"type": "object", "x": float("nan")})]),
            ("handler not dict", [self._valid(handler="bad")]),
            ("handler unknown key", [self._valid(handler={"module": "m", "function": "f", "extra": 1})]),
            ("handler neither module nor file", [self._valid(handler={"function": "f"})]),
            ("handler both module and file", [self._valid(handler={"module": "m", "file": "/a.py", "function": "f"})]),
            ("handler bad module path", [self._valid(handler={"module": "a/b.py", "function": "f"})]),
            ("handler empty file", [self._valid(handler={"file": "  ", "function": "f"})]),
            ("handler bad function", [self._valid(handler={"module": "m", "function": "not-an-id"})]),
            ("handler non-dict kwargs", [self._valid(handler={"module": "m", "function": "f", "kwargs": [1]})]),
            ("handler reserved kwarg workdir", [self._valid(handler={"module": "m", "function": "f", "kwargs": {"workdir": "/x"}})]),
            ("handler reserved kwarg params", [self._valid(handler={"module": "m", "function": "f", "kwargs": {"params": {}}})]),
            ("handler non-json kwargs", [self._valid(handler={"module": "m", "function": "f", "kwargs": {"x": object()}})]),
            ("non-bool prune_result", [self._valid(prune_result=1)]),
            ("zero timeout", [self._valid(timeout_seconds=0)]),
            ("negative timeout", [self._valid(timeout_seconds=-5)]),
            ("bool timeout", [self._valid(timeout_seconds=True)]),
            ("inf timeout", [self._valid(timeout_seconds=float("inf"))]),
        ]
        for label, bad in bad_cases:
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    harness.validate_extra_tools(bad)

        # Debrief tool name collision
        with self.assertRaises(ValueError):
            harness.validate_extra_tools(
                [self._valid(name="submit_debrief")],
                debrief={"tool": {"name": "submit_debrief", "description": "d", "parameters": {"type": "object"}}},
            )

        # harness.run fails fast before creating workdir
        with tempfile.TemporaryDirectory() as d:
            wd = os.path.join(d, "never_created")
            with self.assertRaises(ValueError):
                harness.run(model="m/x", system="S", prompt="P", workdir=wd, cell_schema=SCHEMA,
                            key_fields=["k"], allowed_keys=["a"], tool_descriptions=DESC,
                            extra_tools=[self._valid(name="submit_cells")], pi=fake_pi(d))
            self.assertFalse(os.path.exists(wd))


class StreamDiagnosticsTest(unittest.TestCase):
    def test_parse_events_merges_stop_details_and_input_transformations(self):
        lines = [
            json.dumps({
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "responseId": "msg_refusal_01",
                    "stopReason": "error",
                    "rawStopReason": "refusal",
                    "errorMessage": "Blocked by classifier (test)",
                    "usage": {"input": 100, "output": 50, "cost": {"total": 0.05}},
                },
            }),
            json.dumps({
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "responseId": "msg_ok_02",
                    "stopReason": "stop",
                    "usage": {"input": 120, "output": 20, "cost": {"total": 0.02}},
                    "diagnostics": [{
                        "type": "anthropic_input_transformations",
                        "details": {"transformations": [{"type": "drop_block", "path": "messages[1]", "reason": "prefix_mismatch"}]},
                    }],
                },
            }),
            json.dumps({
                "type": "provider_stream_diagnostic",
                "reply": 1,
                "response_id": "msg_refusal_01",
                "stop_reason": "refusal",
                "stop_details": {"type": "refusal", "category": "frontier_llm", "explanation": "Blocked by classifier (test)"},
                "stop_details_category": "frontier_llm",
                "stop_details_explanation": "Blocked by classifier (test)",
                "input_transformations": [{"type": "drop_block", "path": "messages[0]", "reason": "prefix_mismatch"}],
                "refusal": True,
            }),
        ]
        _, usage = harness.parse_events(lines)
        self.assertEqual((usage["refusals"], usage["refused"]), (1, False))
        self.assertEqual(len(usage["refusal_details"]), 1)
        det = usage["refusal_details"][0]
        self.assertEqual(det["response_id"], "msg_refusal_01")
        self.assertEqual(det["stop_details_category"], "frontier_llm")
        self.assertEqual(det["stop_details"]["category"], "frontier_llm")
        self.assertEqual(len(usage["input_transformations"]), 2)
        self.assertEqual(usage["input_transformations"][0]["response_id"], "msg_refusal_01")
        self.assertEqual(usage["input_transformations"][1]["response_id"], "msg_ok_02")

    def test_call_folds_stream_diagnostics_jsonl_into_events_jsonl(self):
        script = textwrap.dedent("""\
            #!{py}
            import json, os
            out = os.environ["FORECASTER_OUT"]
            with open(os.path.join(out, "stream_diagnostics.jsonl"), "w") as f:
                f.write(json.dumps({{
                    "type": "provider_stream_diagnostic",
                    "reply": 1,
                    "response_id": "msg_stream_99",
                    "stop_reason": "refusal",
                    "stop_details": {{"type": "refusal", "category": "frontier_llm", "explanation": "Test block"}},
                    "stop_details_category": "frontier_llm",
                    "stop_details_explanation": "Test block",
                    "refusal": True,
                }}) + "\\n")
            print(json.dumps({{
                "type": "message_end",
                "message": {{
                    "role": "assistant",
                    "responseId": "msg_stream_99",
                    "stopReason": "error",
                    "rawStopReason": "refusal",
                    "errorMessage": "Test block",
                    "usage": {{"input": 10, "output": 5}},
                }},
            }}), end="")
        """).format(py=sys.executable)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "diag_pi")
            open(p, "w").write(script)
            os.chmod(p, 0o755)
            res = harness.run(model="m/x", system="S", prompt="P", workdir=os.path.join(d, "w"),
                              cell_schema=SCHEMA, key_fields=["k"], allowed_keys=["a"],
                              tool_descriptions=DESC, pi=p)
            ev_lines = [json.loads(ln) for ln in open(res["trace"], encoding="utf-8") if ln.strip()]
            self.assertTrue(any(e.get("type") == "provider_stream_diagnostic" for e in ev_lines))
            self.assertEqual(res["usage"]["refusals"], 1)
            self.assertEqual(res["usage"]["refusal_details"][0]["stop_details_category"], "frontier_llm")
            self.assertEqual(res["usage"]["refusal_details"][0]["response_id"], "msg_stream_99")

    def test_refusal_summary_and_format_call_failure(self):
        self.assertIsNone(harness.refusal_summary({}, model="anthropic/m1"))
        self.assertIsNone(harness.refusal_summary({"refusals": 0, "refused": False}, model="anthropic/m1"))

        bio_usage = {
            "refusals": 3,
            "refused": True,
            "api_error": "API integrators: configure fallback",
            "refusal_details": [
                {"reply": 22, "stop_reason": "refusal", "stop_details_category": "bio"},
                {"reply": 23, "stop_reason": "refusal", "stop_details": {"type": "refusal", "category": "bio"}},
                {"reply": 24, "stop_reason": "refusal", "stop_details_category": "bio"},
            ],
        }
        self.assertEqual(
            harness.refusal_summary(bio_usage, model="anthropic/claude-opus-5-6"),
            "provider refused 3 replies from anthropic/claude-opus-5-6 (category: bio)",
        )
        # OpenAI content_filter and Gemini SAFETY fallbacks
        self.assertEqual(
            harness.refusal_summary(
                {"refusals": 1, "refused": True, "refusal_details": [{"stop_reason": "content_filter"}]},
                model="openai/gpt-6.3-astra",
            ),
            "provider refused 1 reply from openai/gpt-6.3-astra (category: content_filter)",
        )
        self.assertEqual(
            harness.refusal_summary(
                {"refusals": 1, "refused": True, "refusal_details": [{"stop_details": {"finishReason": "SAFETY"}}]},
                model="gemini/gemini-4-neon",
            ),
            "provider refused 1 reply from gemini/gemini-4-neon (category: SAFETY)",
        )
        # Mixed categories and unknown category
        self.assertEqual(
            harness.refusal_summary(
                {
                    "refusals": 3,
                    "refused": True,
                    "refusal_details": [
                        {"stop_details_category": "bio"},
                        {"stop_details_category": "cyber"},
                        {"stop_details_category": "bio"},
                    ],
                },
                model="anthropic/claude-opus-5-6",
            ),
            "provider refused 3 replies from anthropic/claude-opus-5-6 (categories: bio (2), cyber)",
        )
        self.assertEqual(
            harness.refusal_summary({"refusals": 2, "refused": True}, model="anthropic/claude-opus-5-6"),
            "provider refused 2 replies from anthropic/claude-opus-5-6 (category: unknown)",
        )

        # format_call_failure puts refusal ahead of validator text and avoids duplicating api_error already in fatal
        res = {
            "rc": 0,
            "fatal": "3 replies in a row failed (the last was refused); the last error: API integrators: configure fallback",
            "usage": bio_usage,
            "trace": "/tmp/attempt-1/events.jsonl",
        }
        msg = harness.format_call_failure(
            res,
            model="anthropic/claude-opus-5-6",
            reason="invalid workspace forecast (Each section requires a rationale)",
        )
        self.assertTrue(msg.startswith("provider refused 3 replies from anthropic/claude-opus-5-6 (category: bio); "))
        self.assertLess(msg.index("category: bio"), msg.index("Each section requires a rationale"))
        self.assertEqual(msg.count("API integrators: configure fallback"), 1)
        self.assertIn("trace: /tmp/attempt-1/events.jsonl", msg)

        # Malformed usage never raises over the error being reported
        for bad in (None, "x", {"refusals": "many"}, {"refusals": [1]}, {"refusals": float("nan")},
                    {"refusals": float("inf")}, {"refusal_details": 5}, {"refusal_details": [None, "x"]}):
            with self.subTest(usage=bad):
                self.assertEqual(harness.format_call_failure({"rc": 0, "usage": bad}, model="m", reason="original"),
                                 "original")
        self.assertEqual(harness.format_call_failure(None, reason="original"), "original")

        # Non-refusal failure keeps clean downstream error + rc/api_error/trace
        plain = harness.format_call_failure(
            {"rc": 1, "usage": {"api_error": "529 Overloaded"}, "trace": "/tmp/e.jsonl"},
            model="openai/m1",
            reason="invalid workspace forecast (missing Q1.1)",
        )
        self.assertEqual(
            plain,
            "invalid workspace forecast (missing Q1.1); pi exit 1; api_error: 529 Overloaded; trace: /tmp/e.jsonl",
        )


class ConsolidatedPiConfigTest(unittest.TestCase):
    def test_repo_pi_cli_and_installed_version(self):
        with tempfile.TemporaryDirectory() as d:
            expected_cli = os.path.join(d, "node_modules", "@earendil-works", "pi-coding-agent", "dist", "bundle", "cli.js")
            self.assertEqual(harness.repo_pi_cli(d), expected_cli)
            pkg_json = os.path.join(d, "node_modules", "@earendil-works", "pi-coding-agent", "package.json")
            os.makedirs(os.path.dirname(pkg_json), exist_ok=True)
            json.dump({"version": "1.10.0"}, open(pkg_json, "w"))
            self.assertEqual(harness.installed_pi_version(d), "1.10.0")

    def test_strip_ambient_secrets_and_pi_runtime_env(self):
        with tempfile.TemporaryDirectory() as d:
            base = {
                "PATH": "/usr/bin",
                "OPENAI_API_KEY": "secret-1",
                "ANTHROPIC_API_KEY": "secret-2",
                "ANTHROPIC_AUTH_TOKEN": "tok-1",
                "ANTHROPIC_OAUTH_TOKEN": "tok-2",
                "OPENAI_AUTH_TOKEN": "tok-3",
                "SAFE_VAR": "keep",
            }
            cleaned = harness.strip_ambient_secrets(base)
            self.assertEqual(cleaned, {"PATH": "/usr/bin", "SAFE_VAR": "keep"})
            # require_pi_exists=True omits FORECASTER_PI when cli.js is missing
            env_missing = harness.pi_runtime_env(forecaster_root=d, agent_dir=os.path.join(d, "agent"),
                                                 base_env=base, require_pi_exists=True)
            self.assertNotIn("FORECASTER_PI", env_missing)
            self.assertEqual(env_missing["PI_CODING_AGENT_DIR"], os.path.join(d, "agent"))
            self.assertEqual(env_missing["TZ"], "UTC")
            self.assertEqual(env_missing["NODE_USE_ENV_PROXY"], "1")
            # require_pi_exists=False always populates canonical FORECASTER_PI
            env_unconditional = harness.pi_runtime_env(forecaster_root=d, agent_dir=os.path.join(d, "agent"),
                                                       base_env=base, require_pi_exists=False)
            self.assertEqual(env_unconditional["FORECASTER_PI"], harness.repo_pi_cli(d))

    def test_agent_dir_for_and_neutral_cwd(self):
        with tempfile.TemporaryDirectory() as d:
            explicit = os.path.join(d, "explicit")
            default = os.path.join(d, "default")
            cwd_env = os.path.join(d, "cwd-env")
            with unittest.mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("PI_CODING_AGENT_DIR", None)
                os.environ.pop("FORECASTER_PI_CWD", None)
                os.environ.pop("REDLINES_PI_CWD", None)
                self.assertEqual(harness.agent_dir_for(None, default_dir=default), default)
                self.assertEqual(harness.agent_dir_for({"PI_CODING_AGENT_DIR": explicit}, default_dir=default), explicit)
                os.environ["PI_CODING_AGENT_DIR"] = os.path.join(d, "from-env")
                self.assertEqual(harness.agent_dir_for(None, default_dir=default), os.path.join(d, "from-env"))
                self.assertEqual(harness.agent_dir_for({"PI_CODING_AGENT_DIR": explicit}, default_dir=default), explicit)

                os.environ["FORECASTER_PI_CWD"] = cwd_env
                self.assertEqual(harness.neutral_cwd(), cwd_env)
                self.assertTrue(os.path.isdir(cwd_env))
                # IsolatedEnv does not inherit os.environ's FORECASTER_PI_CWD
                self.assertEqual(harness.neutral_cwd(env=harness.IsolatedEnv({})), harness.NEUTRAL_CWD)
                # Explicit cwd wins over everything
                cwd_direct = os.path.join(d, "cwd-direct")
                self.assertEqual(harness.neutral_cwd(cwd_direct), cwd_direct)
                self.assertTrue(os.path.isdir(cwd_direct))


if __name__ == "__main__":
    unittest.main()
