"""pi_tools.ts, through the real pi: a scripted model on a local OpenAI-compatible
server makes the tool calls, and the tests check what pi_tools.ts answered and
wrote. No network, no spend. Needs node and the pinned pi (`npm ci`); skipped
without them."""
import json
import os
import shutil
import sys
import tempfile
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fri_forecaster import harness

SCHEMA = {"type": "object", "required": ["k", "probability"],
          "properties": {"k": {"type": "string"}, "probability": {"type": "number"}}}
DESC = {"web_search": "s", "read_page": "r", "submit_cells": "c", "submit_forecast": "f"}

# Research without the network: web_search answers, read_page fails. A
# debrief validator runs as the real tool_cli runs it.
FAKE_TOOL_CLI = textwrap.dedent("""\
    import json, sys
    sys.path.insert(0, {repo!r})
    tool = sys.argv[1]
    if tool == "validate":
        from fri_forecaster.tool_cli import validate
        print(json.dumps(validate(**json.load(sys.stdin))))
    elif tool == "call":
        from fri_forecaster.tool_cli import main
        main()
    else:
        print(json.dumps({{"results": [{{"url": "u", "title": "t"}}]}} if tool == "web_search"
                         else {{"error": "page read failed: 404"}}))
    """).format(repo=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
VALIDATOR = "def check(value, need):\n    return [f'{k}: missing' for k in need if k not in (value or {})]\n"


REFUSAL = object()
OVERFLOW = object()   # the provider refuses the request: the prompt no longer fits
BUSY = object()       # the provider is overloaded (a 529): pi retries it by itself
LIMITED = object()    # ...or rate-limits the key (a 429)


def turn(step, *, prompt_tokens=10, completion_tokens=5, finish=None):
    """A script step with its own token counts or finish reason ("length": cut
    off at the output limit)."""
    return {"step": step, "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                                    "total_tokens": prompt_tokens + completion_tokens}, "finish": finish}


class ScriptedModel:
    """An OpenAI chat-completions endpoint that plays a script: one tool call per
    turn, then a closing text; REFUSAL ends a turn the way a provider's refusal
    does (pi reads it as an error), OVERFLOW the way a full context does (a 400),
    BUSY and LIMITED the way an overloaded provider does (a 529, a 429);
    turn(...) gives a step its own token counts or finish reason. It keeps every
    request, so a test can read the tool result pi_tools.ts returned for each call."""

    def __init__(self, script):
        self.script, self.requests = list(script), []
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model.requests.append(body)
                turn = model.script[len(model.requests) - 1] if len(model.requests) <= len(model.script) else "done"
                if turn is OVERFLOW or turn is BUSY or turn is LIMITED:
                    status, error = {
                        OVERFLOW: (400, {"type": "invalid_request_error", "code": "context_length_exceeded",
                                         "message": "prompt is too long: 1000010 tokens > 1000000 maximum"}),
                        BUSY: (529, {"type": "overloaded_error", "message": "Overloaded"}),
                        LIMITED: (429, {"type": "rate_limit_error", "message": "Rate limit exceeded, please retry"}),
                    }[turn]
                    out = json.dumps({"error": error}).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for chunk in model.chunks(turn, len(model.requests)):
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    @staticmethod
    def chunks(turn, n):
        base = {"id": f"c{n}", "object": "chat.completion.chunk", "created": 0, "model": "scripted"}
        usage, cut = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}, None
        if isinstance(turn, dict):
            usage, cut, turn = turn["usage"], turn["finish"], turn["step"]
        if turn is REFUSAL:
            delta, finish = {"role": "assistant", "content": ""}, "content_filter"
        elif isinstance(turn, str):
            delta, finish = {"role": "assistant", "content": turn}, "stop"
        else:       # one call, or a list of them in one reply
            delta = {"role": "assistant", "tool_calls": [
                {"index": i, "id": f"call_{n}" + (f"_{i}" if i else ""), "type": "function",
                 "function": {"name": name, "arguments": json.dumps(args)}}
                for i, (name, args) in enumerate(turn if isinstance(turn, list) else [turn])]}
            finish = "tool_calls"
        yield dict(base, choices=[{"index": 0, "delta": delta, "finish_reason": None}])
        yield dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": cut or finish}])
        yield dict(base, choices=[], usage=usage)

    def tools(self, n):
        """The tools declared in request n (1-based)."""
        return {t["function"]["name"] for t in self.requests[n - 1].get("tools") or []}

    def text(self, n, *roles):
        """The text of the last message with one of these roles in request n (1-based)."""
        msg = [m for m in self.requests[n - 1]["messages"] if m.get("role") in roles][-1]
        content = msg["content"]
        return content if isinstance(content, str) else "".join(p.get("text", "") for p in content)

    def last_user(self, n):
        """The text of the last user message in request n (1-based)."""
        return self.text(n, "user")

    def tool_result(self, n):
        """The tool result the model saw at the start of request n (1-based):
        the answer to the call it made in turn n-1."""
        return self.text(n, "tool")

    def sent(self, n):
        """Request n (1-based) as the provider got it, as one string: what the
        conversation still holds."""
        return json.dumps(self.requests[n - 1]["messages"])

    def close(self):
        self.server.shutdown()


# Skipped without node and pi, except in CI, where a skip would hide a broken install.
NEEDS_PI = unittest.skipUnless((harness.DEFAULT_PI and shutil.which("node")) or os.environ.get("CI"),
                               "needs node and pi (npm ci)")


class PiCase(unittest.TestCase):
    """A temp dir, the fake research tools, and run_pi: one harness.run
    through the real pi against a ScriptedModel."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        cli = os.path.join(d, "tool_cli.py")
        open(cli, "w").write(FAKE_TOOL_CLI)
        self.real_cli, harness.TOOL_CLI = harness.TOOL_CLI, cli

    def tearDown(self):
        harness.TOOL_CLI = self.real_cli
        self.tmp.cleanup()

    def run_pi(self, script, limits=None, settings=None, **kw):
        """`limits`: the model's contextWindow and maxTokens, as models.json gives them.
        `settings`: pi's settings.json (its retry delays, say)."""
        model = ScriptedModel(script)
        self.addCleanup(model.close)
        agent = os.path.join(self.tmp.name, "agent")
        os.makedirs(agent, exist_ok=True)
        json.dump({"providers": {"fake": {"baseUrl": model.url, "api": "openai-completions", "apiKey": "x",
                                          "models": [dict({"id": "scripted"}, **(limits or {}))]}}},
                  open(os.path.join(agent, "models.json"), "w"))
        if settings:
            json.dump(settings, open(os.path.join(agent, "settings.json"), "w"))
        args = dict(model="fake/scripted", system="S", prompt="P", workdir=os.path.join(self.tmp.name, "w"),
                    cell_schema=SCHEMA, key_fields=["k"], allowed_keys=["a", "b"], tool_descriptions=DESC,
                    min_research=2, thinking="off", timeout=120,
                    env={"PI_CODING_AGENT_DIR": agent, "PI_OFFLINE": "1", "PI_TELEMETRY": "0"})
        args["env"].update(kw.pop("env", {}))
        args.update(kw)
        return harness.run(**args), model


@NEEDS_PI
class PiToolsTest(PiCase):
    """The default loop: the ForecastBench driver's."""

    def test_research_floor_pieces_and_final(self):
        res, model = self.run_pi([
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.1}], "rationale": "early"}),  # 1
            ("read_page", {"url": "u"}),                                                                # 2
            ("web_search", {"query": "q1"}),                                                            # 3
            ("web_search", {"query": "q2"}),                                                            # 4
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}, {"k": "zzz", "probability": 0.9}]}),  # 5
            ("submit_forecast", {"forecasts": [{"k": "zzz", "probability": 0.5}], "rationale": "r"}),   # 6
            ("submit_forecast", {"forecasts": [{"k": "b", "probability": 0.3}], "rationale": "r",
                                 "key_sources": ["s"]}),                                                # 7
            ("submit_forecast", {"forecasts": [], "rationale": "again"}),                               # 8
            "done",                                                                                     # 9
        ])
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertEqual(len(model.requests), 9)

        # 1: submitting before any research is refused
        self.assertIn("submit_forecast is not offered yet: 2 more successful research call(s)", model.tool_result(2))
        # 2: a failed read does not count toward the floor
        self.assertIn("page read failed", model.tool_result(3))
        # 5: only wanted keys are accepted from a piece
        piece = json.loads(model.tool_result(6))
        self.assertEqual((piece["accepted"], piece["received"], piece["missing_first"]), (1, 1, ["b"]))
        # 6: unknown and missing keys get one warning, and nothing is written
        warn = json.loads(model.tool_result(7))
        self.assertEqual((warn["unknown_keys"], warn["missing_keys"]), (["zzz"], ["b"]))
        # 7: accepted; 8: a second final answer is refused
        self.assertTrue(json.loads(model.tool_result(8).split(" Done")[0])["ok"])
        self.assertIn("already called", model.tool_result(9))

        final = json.load(open(os.path.join(res["workdir"], "final.json")))
        self.assertEqual((final["research"], final["research_failed"]), (2, 1))
        self.assertEqual(final["answer"]["key_sources"], ["s"])
        self.assertEqual([json.loads(l)["accepted"] for l in open(os.path.join(res["workdir"], "pieces.jsonl"))], [1])
        self.assertEqual({k: c["probability"] for k, c in res["cells"].items()}, {"a": 0.2, "b": 0.3})
        self.assertEqual((res["usage"]["research_ok"], res["usage"]["research_failed"]), (2, 1))

    def test_no_research_offers_only_submit_forecast(self):
        res, model = self.run_pi([
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.4}, {"k": "b", "probability": 0.6}],
                                 "rationale": "r"}),
            "done",
        ], research_tools=(), min_research=0, cells_tool=False, tool_descriptions={"submit_forecast": "f"})
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        offered = {t["function"]["name"] for t in model.requests[0]["tools"]}
        self.assertEqual(offered, {"submit_forecast"})      # no research tools, and none of pi's built-ins
        self.assertEqual({k: c["probability"] for k, c in res["cells"].items()}, {"a": 0.4, "b": 0.6})
        self.assertEqual(model.last_user(1), "P")           # the prompt, from stdin, as the first user message

    def test_a_prompt_past_the_argv_limit_reaches_the_model(self):
        """The prompt goes on stdin: Linux hands one argument at most 128 KiB,
        and AIRO's joint prompt is past that (2026-10-19)."""
        prompt = "Forecast.\n" + "".join(f"--- question {i} ---\nWill it happen?\n" for i in range(6000))
        self.assertGreater(len(prompt.encode()), 131072)
        res, model = self.run_pi([
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.4}, {"k": "b", "probability": 0.6}],
                                 "rationale": "r"}),
            "done",
        ], prompt=prompt, research_tools=(), min_research=0, cells_tool=False,
           tool_descriptions={"submit_forecast": "f"})
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertEqual(model.last_user(1), prompt.strip())   # verbatim but for pi's trim
        self.assertEqual(open(os.path.join(res["workdir"], "prompt.txt")).read(), prompt)

    def test_a_system_prompt_past_the_argv_limit_reaches_the_model(self):
        """The system prompt goes in a file: a survey shared across calls, for
        the provider to cache, is past 128 KiB (2026-10-20)."""
        system = "The survey.\n" + "".join(f"=== G{i:04d} ===\nWhat will it be?\n" for i in range(6000))
        self.assertGreater(len(system.encode()), 131072)
        res, model = self.run_pi([
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.4}, {"k": "b", "probability": 0.6}],
                                 "rationale": "r"}),
            "done",
        ], system=system, research_tools=(), min_research=0, cells_tool=False,
           tool_descriptions={"submit_forecast": "f"})
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertTrue(model.text(1, "system", "developer").startswith(system))   # pi appends its <cwd> section
        self.assertEqual(model.last_user(1), "P")


SEARCH_WITH_CAUSE = {"type": "object", "required": ["query", "cause"],
                     "properties": {"query": {"type": "string"}, "recent_days": {"type": "integer"},
                                    "cause": {"type": "string", "enum": ["ai", "bio"]}}}


@NEEDS_PI
class LoopOptionsTest(PiCase):
    """The loop options AIRO's runner sets (pi_tools.ts header)."""

    def test_withheld_until_every_call_and_group_counts(self):
        res, model = self.run_pi([
            ("read_page", {"url": "u"}),                                          # fails, still counts
            ("web_search", {"query": "q", "cause": "ai", "recent_days": 7}),
            ("web_search", {"query": "q", "cause": "bio"}),                       # no recent_days: not coverage
            ("web_search", {"query": "q", "cause": "bio", "recent_days": 30}),
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.1}], "rationale": "r"}),
            "done",
        ], min_research=4, floor_counts="returned", coverage=["ai", "bio"], withhold_final=True,
            warn_missing_keys=False, tool_parameters={"web_search": SEARCH_WITH_CAUSE})
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        for n in (1, 2, 3, 4):            # 4 returned (one failed) and both groups covered after call 4
            self.assertNotIn("submit_forecast", model.tools(n))
            self.assertNotIn("submit_cells", model.tools(n))
        self.assertTrue({"submit_forecast", "submit_cells"} <= model.tools(5))
        sent = next(t for t in model.requests[0]["tools"] if t["function"]["name"] == "web_search")
        self.assertEqual(sent["function"]["parameters"]["properties"]["cause"]["enum"], ["ai", "bio"])
        final = json.load(open(os.path.join(res["workdir"], "final.json")))
        self.assertEqual((final["research"], final["research_failed"], final["forced"]), (3, 1, False))
        self.assertEqual({k: c["probability"] for k, c in res["cells"].items()}, {"a": 0.1})  # no warning for b

    def test_turn_limit_offers_only_submission(self):
        res, model = self.run_pi([
            ("web_search", {"query": "q1"}),
            ("web_search", {"query": "q2"}),
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.2}], "rationale": "forced"}),
            "done",
        ], min_research=5, withhold_final=True, warn_missing_keys=False, max_turns=3)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertEqual(model.tools(3), {"submit_forecast"})
        self.assertTrue(model.last_user(3).startswith("Now call submit_forecast with your final answer."))
        self.assertTrue(res["forced"])

    def test_turn_limit_ends_a_call_that_never_submits(self):
        res, model = self.run_pi(["thinking", "still thinking", "no", "no", "no", "no"],
                                 min_research=1, withhold_final=True, max_turns=3)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertEqual(len(model.requests), 5)          # the limit is max_turns + 2
        self.assertIn("Keep researching with the tools", model.last_user(2))
        self.assertEqual(model.tools(5), {"submit_forecast"})
        self.assertFalse(os.path.exists(os.path.join(res["workdir"], "final.json")))

    def test_unlimited_max_turns_never_forces_and_keeps_safe_nudges(self):
        # 1. With max_turns=0 (unlimited) and withhold_final=True, many tool turns run without forcing
        script = [("web_search", {"query": f"q{i}"}) for i in range(8)] + [
            "brief prose thought",  # nudged once, then submits cleanly
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.4}, {"k": "b", "probability": 0.6}],
                                 "rationale": "unlimited ok"}),
            "done",
        ]
        res, model = self.run_pi(script, min_research=0, withhold_final=True, warn_missing_keys=False, max_turns=0)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertFalse(res["forced"])
        self.assertIsNone(res["fatal"])
        self.assertEqual(len(model.requests), len(script))
        self.assertIn("web_search", model.tools(8))
        self.assertEqual(model.last_user(10), "Now call submit_forecast with your final answer.")
        self.assertEqual({k: c["probability"] for k, c in res["cells"].items()}, {"a": 0.4, "b": 0.6})

        # 2. Output-limit truncation under max_turns=0 still gets nudged and recovers
        cut = turn("reasoning cut off before tool call", completion_tokens=2000, finish="length")
        res_cut, model_cut = self.run_pi(
            [cut, ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.3}], "rationale": "short"}), "done"],
            limits={"contextWindow": 200000, "maxTokens": 2000},
            min_research=0, withhold_final=True, warn_missing_keys=False, max_turns=0,
        )
        self.assertIsNone(res_cut["fatal"])
        self.assertTrue(model_cut.last_user(2).startswith("Your last reply was cut off at the output limit"))
        self.assertEqual(res_cut["cells"]["a"]["probability"], 0.3)

        # 3. Three consecutive failures/refusals under max_turns=0 still stop via DEAD_LIMIT
        res_fail, model_fail = self.run_pi(
            [("web_search", {"query": "q1"})] + [REFUSAL] * 6,
            min_research=0, withhold_final=True, warn_missing_keys=False, max_turns=0,
        )
        self.assertEqual(len(model_fail.requests), 4)
        self.assertIn("3 replies in a row failed or were cut off", res_fail["fatal"])

        # 4. Stubborn prose-only replies without tool calls under max_turns=0 stop after DEAD_LIMIT nudges
        res_prose, model_prose = self.run_pi(
            ["prose 1", "prose 2", "prose 3", "prose 4", "prose 5", "prose 6"],
            min_research=0, withhold_final=True, warn_missing_keys=False, max_turns=0,
        )
        self.assertEqual(res_prose["rc"], 0, open(os.path.join(res_prose["workdir"], "stderr.txt")).read())
        self.assertEqual(len(model_prose.requests), 4)    # initial + 3 nudges, then settles cleanly
        self.assertFalse(os.path.exists(os.path.join(res_prose["workdir"], "final.json")))

    def test_debrief_merges_and_retries(self):
        validator = os.path.join(self.tmp.name, "validator.py")
        open(validator, "w").write(VALIDATOR)
        debrief = {"tool": {"name": "submit_debrief", "description": "d",
                            "parameters": {"type": "object", "properties": {"a": {"type": "string"},
                                                                            "b": {"type": "string"}}}},
                   "prompt": "Debrief now.", "retries": 1,
                   "validator": {"file": validator, "function": "check", "kwargs": {"need": ["a", "b"]}}}
        res, model = self.run_pi([
            ("web_search", {"query": "q1"}),
            ("web_search", {"query": "q2"}),
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.1}, {"k": "b", "probability": 0.2}],
                                 "rationale": "r"}),
            ("submit_debrief", {"a": "why a"}),
            ("submit_debrief", {"b": "why b"}),
            "done",
        ], debrief=debrief)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertNotIn("submit_debrief", model.tools(1))
        self.assertEqual(model.tools(4), {"submit_debrief"})
        self.assertEqual(model.last_user(4), "Debrief now.")
        self.assertIn("b: missing", model.tool_result(5))
        self.assertIn("fixing: b: missing", model.last_user(5))
        self.assertEqual(res["debrief"], {"result": {"a": "why a", "b": "why b"}, "complete": True,
                                          "attempts": 2, "problems": [], "error": None})

    def test_debrief_asks_again_after_a_refusal(self):
        # A refused turn ends pi's run unless something asks again.
        debrief = {"tool": {"name": "submit_debrief", "description": "d",
                            "parameters": {"type": "object", "properties": {"a": {"type": "string"}}}},
                   "prompt": "Debrief now.", "retries": 1}
        res, model = self.run_pi([
            ("web_search", {"query": "q1"}),
            ("web_search", {"query": "q2"}),
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.1}, {"k": "b", "probability": 0.2}],
                                 "rationale": "r"}),
            REFUSAL,
            ("submit_debrief", {"a": "why a"}),
            "done",
        ], debrief=debrief)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertEqual(model.last_user(5), "Now call submit_debrief with the debrief.")
        self.assertEqual(model.tools(5), {"submit_debrief"})
        self.assertEqual(res["debrief"], {"result": {"a": "why a"}, "complete": True,
                                          "attempts": 2, "problems": [], "error": None})


def events(res, kind):
    return [e for e in map(json.loads, filter(str.strip, open(res["trace"]))) if e.get("type") == kind]


BIG = [{"k": "a", "probability": 0.123456789}, {"k": "zzz", "probability": 0.987654321}]
# A cell as flat_context wants it: only the key is required (EEAI's cells), so a
# delivered cell can be cut down to it and still be one the schema allows.
FLAT = {"type": "object", "required": ["k"],
        "properties": {"k": {"type": "string"}, "probability": {"type": "number"}, "why": {"type": "string"}}}
NULLABLE = dict(FLAT, properties=dict(FLAT["properties"], probability={"type": ["number", "null"]}))


def calls(model, n):
    """Every tool call in request n (1-based), as the provider got it."""
    return [c for m in model.requests[n - 1]["messages"] for c in m.get("tool_calls") or []]


# pi compacts only a conversation longer than what it keeps (20k tokens, by its
# estimate of four characters each): two searches this long make one.
LONG = [("web_search", {"query": f"FINDME-{i} " + "x" * 90000}) for i in (1, 2)]


@NEEDS_PI
class LongDeliveryTest(PiCase):
    """A call that delivers more than a context holds, and one that cannot go
    on: the EEAI economy model's run of 2026-12-03 (Sonnet 5.5, 1M window).
    Every submit_cells call stayed in the conversation, pi's compaction failed
    (its summary call ran into its own output cap), and the nudge restarted the
    full context 441 times, to the 500-turn limit."""

    def test_delivered_cells_are_cut_down_to_their_keys_and_carried_fields(self):
        res, model = self.run_pi([
            ("submit_cells", {"forecasts": [dict(BIG[0], why="because A"), BIG[1]]}),            # 1
            ("submit_cells", {"forecasts": [{"k": "b", "probability": 0.5}]}),                      # 2
            ("submit_forecast", {"forecasts": [], "rationale": "r"}),                               # 3
            "done",
        ], min_research=0, cell_schema=FLAT, flat_context={"carry": ["why"]})
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        # the model still reads what came of the call, with per-cell receipts ...
        r1 = json.loads(model.tool_result(2).split(" The harness")[0])
        self.assertEqual((r1["accepted"], r1["new"], r1["updated"], r1["unchanged"], r1["received"]), (1, 1, 0, 0, 1))
        self.assertEqual(r1["receipts"], [{"key": "a", "status": "new", "stored": "probability: 1 value, why: 9 chars"}])
        # default keep_last=1 keeps the latest delivery whole for one turn (request 2), then cuts it down
        # once a newer delivery arrives (requests 3 and 4) with an explicit `_omitted_by_harness` marker
        self.assertIn("0.123456789", model.sent(2))
        for n in (2, 3, 4):
            self.assertIn("The harness keeps your latest delivery whole and cuts older submit_cells calls down to `k`, `why`", model.sent(n))
            self.assertIn("every call you make must still carry whole cells", model.sent(n))
        for n in (3, 4):
            self.assertNotIn("0.123456789", model.sent(n))
        # turn 2 is the latest delivery, so it stays whole while turn 1 is pruned with the explicit marker (zzz dropped)
        call1_args, call2_args, call3_args = [json.loads(c["function"]["arguments"]) for c in calls(model, 4)[:3]]
        self.assertEqual(len(call1_args["forecasts"]), 1)
        self.assertEqual((call1_args["forecasts"][0]["k"], call1_args["forecasts"][0]["why"]), ("a", "because A"))
        self.assertIn("SAVED TO DISK (probability: 1 value)", call1_args["forecasts"][0]["_omitted_by_harness"])
        self.assertEqual(call2_args, {"forecasts": [{"k": "b", "probability": 0.5}]})
        self.assertEqual(call3_args["rationale"], "r")   # other calls are left alone
        # nothing is lost: the pieces on disk are whole
        self.assertEqual(json.loads(open(os.path.join(res["workdir"], "pieces.jsonl")).readline())["forecasts"],
                         [dict(BIG[0], why="because A"), BIG[1]])
        self.assertEqual({k: c["probability"] for k, c in res["cells"].items()}, {"a": 0.123456789, "b": 0.5})
        self.assertIsNone(res["fatal"])
        self.assertEqual(res["delivery"]["cells_calls"], 2)
        self.assertNotIn("empty_calls", res["delivery"])      # flat.json is written only when there is something to count

    def test_a_reply_is_edited_once_and_never_again(self):
        """With keep_last=0, the provider caches the conversation it has read: each request begins with the one
        before it, to the byte. A reply's cells are cut down before the request after it, and earlier turns are never touched."""
        res, model = self.run_pi([
            ("web_search", {"query": "q"}),
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2, "why": "because A"}]}),
            ("submit_cells", {"forecasts": []}),                                                    # refused: stays as sent
            ("submit_cells", {"forecasts": [{"k": "b", "probability": 0.3}, {"k": "c"}]}),
            ("submit_cells", {"forecasts": [{"k": "c", "probability": 0.4, "why": "because C"}]}),
            ("submit_forecast", {"forecasts": [], "rationale": "r"}),
            "done",
        ], min_research=0, cell_schema=FLAT, allowed_keys=["a", "b", "c"], flat_context={"carry": ["why"], "keep_last": 0})
        self.assertEqual(len(model.requests), 7)
        for before, after in zip(model.requests, model.requests[1:]):
            self.assertEqual(after["messages"][:len(before["messages"])], before["messages"])
            self.assertEqual(len(after["messages"]), len(before["messages"]) + 2)     # the reply and its result
        edits = [e["entry"] for e in events(res, "entry_appended") if e["entry"]["type"] == "context_edit"]
        self.assertEqual(len(edits), 3)                        # one for each reply that delivered
        self.assertEqual(len({e["targetId"] for e in edits}), 3)
        pruned = [json.loads(c["function"]["arguments"])["forecasts"] for c in calls(model, 7)[1:5]]
        self.assertEqual(pruned[1], [])
        self.assertEqual((pruned[0][0]["k"], pruned[0][0]["why"]), ("a", "because A"))
        self.assertIn("SAVED TO DISK (probability: 1 value)", pruned[0][0]["_omitted_by_harness"])
        self.assertEqual(pruned[2][0]["k"], "b")
        self.assertIn("SAVED TO DISK (probability: 1 value)", pruned[2][0]["_omitted_by_harness"])
        self.assertEqual((pruned[3][0]["k"], pruned[3][0]["why"]), ("c", "because C"))
        self.assertIn("SAVED TO DISK (probability: 1 value)", pruned[3][0]["_omitted_by_harness"])
        self.assertEqual(sorted(res["cells"]), ["a", "b", "c"])

    def test_what_the_schema_requires_of_a_cell_is_kept(self):
        """What stands in the conversation is still a call the tool's schema allows (a provider may hold earlier
        calls to it): a schema that requires a cell's values keeps them. EEAI's requires the key alone.
        When additionalProperties is false, `_omitted_by_harness` is omitted to stay strictly within the schema."""
        for params, strict in (
            (None, False),
            ({"submit_cells": {"type": "object", "required": ["forecasts"], "properties": {
                "forecasts": {"type": "array", "items": dict(FLAT, required=["k", "why"])}}}}, False),
            ({"submit_cells": {"type": "object", "required": ["forecasts"], "properties": {
                "forecasts": {"type": "array", "items": dict(FLAT, required=["k", "why"], additionalProperties=False)}}}}, True),
        ):
            with self.subTest(tool_parameters=bool(params), strict=strict):
                res, model = self.run_pi([
                    ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2, "why": "because A"}]}),
                    ("submit_forecast", {"forecasts": [{"k": "b", "probability": 0.3}], "rationale": "r"}),
                    "done",
                ], min_research=0, flat_context={"keep_last": 0}, tool_parameters=params,
                    cell_schema=dict(SCHEMA, properties=FLAT["properties"]))        # requires k and probability
                cell = json.loads(calls(model, 3)[0]["function"]["arguments"])["forecasts"][0]
                if params:
                    self.assertEqual((cell["k"], cell["why"]), ("a", "because A"))
                    self.assertNotIn("probability", cell)
                else:
                    self.assertEqual((cell["k"], cell["probability"]), ("a", 0.2))
                    self.assertNotIn("why", cell)
                if strict:
                    self.assertNotIn("_omitted_by_harness", cell)
                else:
                    self.assertIn("SAVED TO DISK", cell["_omitted_by_harness"])

    def test_a_call_that_delivers_nothing_is_refused(self):
        """2026-12-04: 54 of 70 submit_cells calls were `{forecasts: []}`, each answered like a delivery."""
        res, model = self.run_pi([
            ("submit_cells", {"forecasts": []}),                                                    # 1: no cells
            ("submit_cells", {"forecasts": [{"k": "a"}, {"k": "b", "why": " ", "probability": None}]}),   # 2: keys alone
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]}),                      # 3
            ("submit_cells", {"forecasts": [{"k": "zzz", "probability": 0.9}]}),                    # 4: not wanted, as before
            ("submit_forecast", {"forecasts": [{"k": "b", "probability": 0.3}], "rationale": "r"}),
            "done",
        ], min_research=0, cell_schema=NULLABLE, flat_context=True)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        for n, why in ((2, "`forecasts` was empty"), (3, "its 2 cell(s) held only `k` and no values")):
            refused = json.loads(model.tool_result(n))                  # nothing after the JSON: no sentence at all
            self.assertTrue(refused["error"].startswith("Nothing was delivered by this call: " + why), refused)
            self.assertIn("Call submit_cells again with whole cells", refused["error"])
            self.assertEqual((refused["accepted"], refused["received"], refused["missing"], refused["missing_first"]),
                             (0, 0, 2, ["a", "b"]))
            for said in ("saved on disk", "need not be sent again", "The harness now", "in a row"):
                self.assertNotIn(said, model.tool_result(n))
        self.assertEqual(json.loads(model.tool_result(4).split(" The harness")[0])["accepted"], 1)
        # a call with values but no key that was asked for: an error too, and cut down immediately with a not-saved marker
        unknown = json.loads(model.tool_result(5).split(" The harness")[0])
        self.assertEqual((unknown["accepted"], unknown["missing_first"]), (0, ["b"]))
        self.assertTrue(unknown["error"].startswith("None of this call's cells was accepted"), unknown)
        self.assertTrue(model.tool_result(5).endswith("down to `k` to save room."), model.tool_result(5))
        self.assertNotIn("saved on disk", model.tool_result(5))
        # refused empty calls stay as sent; call 3 (latest accepted delivery) stays whole; call 4 (unknown) is pruned immediately
        seen_calls = [json.loads(c["function"]["arguments"])["forecasts"] for c in calls(model, 5)]
        self.assertEqual(seen_calls[:3], [[], [{"k": "a"}, {"k": "b", "why": " ", "probability": None}], [{"k": "a", "probability": 0.2}]])
        self.assertEqual(seen_calls[3][0]["k"], "zzz")
        self.assertIn("NOT SAVED (unknown key)", seen_calls[3][0]["_omitted_by_harness"])
        self.assertEqual([json.loads(l)["accepted"] for l in open(os.path.join(res["workdir"], "pieces.jsonl"))], [1, 0])
        self.assertEqual({k: c["probability"] for k, c in res["cells"].items()}, {"a": 0.2, "b": 0.3})
        self.assertEqual((res["delivery"]["empty_calls"], res["delivery"]["empty_call_resets"]), (2, 0))
        self.assertIsNone(res["fatal"])

    def test_a_cell_without_values_never_replaces_one_with(self):
        res, model = self.run_pi([
            ("submit_cells", {"forecasts": [{"k": "b", "probability": 0.3, "why": "because B"}]}),  # 1
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}, {"k": "b"}]}),          # 2: one of each
            ("submit_forecast", {"forecasts": [], "rationale": "r"}),
            "done",
        ], min_research=0, cell_schema=FLAT, flat_context={"carry": ["why"]})
        mixed = json.loads(model.tool_result(3).split(" The harness")[0])
        self.assertEqual((mixed["accepted"], mixed["received"], mixed["not_accepted_without_values"]), (1, 2, ["b"]))
        self.assertIn("The harness keeps your latest delivery whole", model.tool_result(3))     # a delivery: not refused
        # turn 1 (older delivery) is pruned with marker; turn 2 (latest delivery) is kept whole
        c1, c2 = [json.loads(c["function"]["arguments"])["forecasts"] for c in calls(model, 3)[:2]]
        self.assertEqual((c1[0]["k"], c1[0]["why"]), ("b", "because B"))
        self.assertIn("SAVED TO DISK (probability: 1 value)", c1[0]["_omitted_by_harness"])
        self.assertEqual(c2, [{"k": "a", "probability": 0.2}, {"k": "b"}])
        pieces = [json.loads(l) for l in open(os.path.join(res["workdir"], "pieces.jsonl"))]
        self.assertEqual((pieces[1]["forecasts"], pieces[1]["without_values"]), ([{"k": "a", "probability": 0.2}], ["b"]))
        self.assertEqual(res["cells"]["b"], {"k": "b", "probability": 0.3, "why": "because B"})
        self.assertNotIn("empty_calls", res["delivery"])        # and not a strike

    def test_a_rationale_alone_is_a_cell(self):
        # EEAI's rationale cells are {question_id, rationale}: a carried field is a value
        res, model = self.run_pi([
            ("submit_cells", {"forecasts": [{"k": "a", "why": "because A"}]}),
            ("submit_forecast", {"forecasts": [{"k": "b", "probability": 0.3}], "rationale": "r"}),
            "done",
        ], min_research=0, cell_schema=FLAT, flat_context={"carry": ["why"]})
        self.assertEqual(json.loads(model.tool_result(2).split(" The harness")[0])["accepted"], 1)
        self.assertEqual(res["cells"]["a"], {"k": "a", "why": "because A"})

    def test_the_final_answer_cannot_blank_a_delivered_cell(self):
        """The final answer's cells replace the pieces'. Asked for "any remaining cells", a model that has read
        its deliveries as keys may send keys."""
        final = {"forecasts": [{"k": "a"}, {"k": "b", "probability": 0.3}], "rationale": "r"}
        script = [("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]}), ("submit_forecast", final), "done"]
        res, model = self.run_pi(script, min_research=0, cell_schema=FLAT, flat_context=True)
        said = json.loads(model.tool_result(3).split(" Done")[0])
        self.assertEqual((said["ok"], said["in_final"], said["not_accepted_without_values"]), (True, 1, ["a"]))
        saved = json.load(open(os.path.join(res["workdir"], "final.json")))
        self.assertEqual((saved["answer"]["forecasts"], saved["without_values"]), ([{"k": "b", "probability": 0.3}], ["a"]))
        self.assertEqual({k: c.get("probability") for k, c in res["cells"].items()}, {"a": 0.2, "b": 0.3})
        # without the option the final answer is taken as sent, as before
        res, model = self.run_pi(script, min_research=0, cell_schema=FLAT)
        self.assertEqual(json.load(open(os.path.join(res["workdir"], "final.json")))["answer"], final)
        self.assertEqual(res["cells"]["a"], {"k": "a"})

    def test_without_the_option_an_empty_call_is_answered_as_before(self):
        res, model = self.run_pi([
            ("submit_cells", {"forecasts": []}),
            ("submit_cells", {"forecasts": [{"k": "a"}]}),
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.2}, {"k": "b", "probability": 0.3}],
                                 "rationale": "r"}),
            "done",
        ], min_research=0, cell_schema=FLAT)
        self.assertEqual(json.loads(model.tool_result(2)), {"accepted": 0, "received": 0, "of": 2, "missing": 2,
                                                            "missing_first": ["a", "b"]})
        self.assertEqual(json.loads(model.tool_result(3))["accepted"], 1)
        self.assertEqual([json.loads(l)["forecasts"] for l in open(os.path.join(res["workdir"], "pieces.jsonl"))],
                         [[], [{"k": "a"}]])
        self.assertFalse(os.path.exists(os.path.join(res["workdir"], "flat.json")))
        self.assertEqual(events(res, "entry_appended"), [])

    EMPTY = ("submit_cells", {"forecasts": []})
    KEYS = ("submit_cells", {"forecasts": [{"k": "b"}]})

    def test_three_empty_calls_in_a_row_reset_the_conversation(self):
        """The conversation teaches the empty call once it holds enough of them: the ledger takes its place."""
        script = [
            ("web_search", {"query": "FINDME-1"}),                                                  # 1
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2, "why": "because A"}]}),  # 2
            self.EMPTY, self.KEYS,                                                                  # 3, 4
            ("submit_cells", {"forecasts": [{"k": "zzz", "probability": 0.9}]}),                    # 5: not one, nor a delivery
            self.EMPTY,                                                                             # 6: the third in a row
            ("submit_cells", {"forecasts": [{"k": "b", "probability": 0.3}]}),                      # 7: from the ledger
            ("submit_forecast", {"forecasts": [], "rationale": "r"}),
            "done",
        ]
        res, model = self.run_pi(script, min_research=0, prompt="THE TASK", cell_schema=FLAT,
                                 flat_context={"carry": ["why"]})
        self.assertEqual(len(model.requests), len(script))
        self.assertNotIn("PROGRESS (written by the harness", model.sent(6))
        self.assertIn("That is 3 such calls in a row: the conversation is now replaced by a note of your progress",
                      model.tool_result(7))
        for part in ("THE TASK", "PROGRESS (written by the harness", "Received so far: 1 of 2.", "Still missing (1): b.",
                     "a: because A"):
            self.assertIn(part, model.sent(7))
        self.assertNotIn("FINDME-1", model.sent(7))
        # the system prompt, the ledger, and the turn under way (the run goes on from its result)
        self.assertEqual([m["role"] for m in model.requests[6]["messages"]], ["system", "user", "assistant", "tool"])
        made = [e["entry"] for e in events(res, "entry_appended") if e["entry"]["type"] == "compaction"]
        self.assertEqual([m["details"]["reason"] for m in made], ["3 submit_cells calls in a row delivered nothing"])
        self.assertEqual(len(calls(model, 9)), 3)             # the poisoned calls are gone but the last
        self.assertIsNone(res["fatal"])
        self.assertEqual({k: c["probability"] for k, c in res["cells"].items()}, {"a": 0.2, "b": 0.3})
        self.assertEqual((res["delivery"]["empty_calls"], res["delivery"]["empty_call_resets"]), (3, 1))

    def test_empty_calls_in_one_reply_get_the_reset_before_the_stop(self):
        """Six in one reply are answered together: the last three would count against a ledger not yet read."""
        six = {"step": [self.EMPTY] * 6, "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
               "finish": None}
        res, model = self.run_pi([six, ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]}),
                                  ("submit_forecast", {"forecasts": [{"k": "b", "probability": 0.3}], "rationale": "r"}),
                                  "done"], min_research=0, prompt="THE TASK", cell_schema=FLAT, flat_context=True)
        self.assertIsNone(res["fatal"])
        self.assertIn("PROGRESS (written by the harness", model.sent(2))
        self.assertEqual(sorted(res["cells"]), ["a", "b"])
        self.assertEqual((res["delivery"]["empty_calls"], res["delivery"]["empty_call_resets"]), (6, 1))

    def test_empty_calls_again_after_the_reset_stop_the_call(self):
        res, model = self.run_pi([("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]})] +
                                 [self.EMPTY, self.KEYS, self.EMPTY] * 10, min_research=0, cell_schema=FLAT,
                                 max_turns=50, flat_context=True)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertLessEqual(len(model.requests), 1 + 6 + 1)      # three, the reset, three more: not fifty turns
        self.assertGreaterEqual(len(model.requests), 1 + 6)
        self.assertIn("3 submit_cells calls in a row delivered nothing", res["fatal"])
        self.assertIn("again after the conversation was replaced by the ledger (6 such calls in all)", res["fatal"])
        self.assertEqual(sorted(res["cells"]), ["a"])             # what was delivered before is kept
        self.assertEqual((res["delivery"]["empty_calls"], res["delivery"]["empty_call_resets"]), (6, 1))
        self.assertFalse(res["usage"]["refused"])

    def test_a_reset_is_made_again_only_after_cells_arrived(self):
        res, model = self.run_pi(
            [self.EMPTY] * 3 + [("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]})] +
            [self.EMPTY] * 3 + [("submit_cells", {"forecasts": [{"k": "b", "probability": 0.3}]})] +
            [self.EMPTY] * 3 + [("submit_cells", {"forecasts": [{"k": "c", "probability": 0.4}]})] +
            [self.EMPTY] * 3 + [("submit_forecast", {"forecasts": [], "rationale": "r"}), "done"],
            min_research=0, cell_schema=FLAT, allowed_keys=["a", "b", "c"], flat_context=True)
        # three resets, each after a delivery; the fourth run of empty calls ends the call (RESET_LIMIT)
        self.assertIn("3 submit_cells calls in a row delivered nothing", res["fatal"])
        self.assertEqual(sorted(res["cells"]), ["a", "b", "c"])
        self.assertEqual((res["delivery"]["empty_calls"], res["delivery"]["empty_call_resets"]), (12, 3))

    def test_a_reply_in_prose_is_asked_for_the_missing_cells(self):
        """2026-12-04: asked for the final answer with 1,400 cells missing, the model wrote one that gave them up."""
        script = [
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]}),                      # 1
            "I will stop here.",                                                                    # 2
            ("submit_cells", {"forecasts": [{"k": "b", "probability": 0.3}]}),                      # 3
            "All delivered.",                                                                       # 4
            ("submit_forecast", {"forecasts": [], "rationale": "r"}),
            "done",
        ]
        res, model = self.run_pi(script, min_research=0, max_turns=50, withhold_final=True, warn_missing_keys=False,
                                 cell_schema=FLAT, flat_context=True)
        nudge = model.last_user(3)
        self.assertTrue(nudge.startswith("1 of 2 cells are still missing. Go on delivering them with submit_cells"), nudge)
        self.assertNotIn("Now call submit_forecast", nudge)
        self.assertEqual(model.last_user(5), "Now call submit_forecast with your final answer.")   # nothing is missing
        self.assertEqual(sorted(res["cells"]), ["a", "b"])
        # without the option, as before
        res, model = self.run_pi(script, min_research=0, max_turns=50, withhold_final=True, warn_missing_keys=False,
                                 cell_schema=FLAT)
        self.assertEqual(model.last_user(3), "Now call submit_forecast with your final answer.")

    def test_a_refused_reply_resets_the_conversation(self):
        """2026-12-04: Anthropic refused a reply mid-stream (stop_reason "refusal"); asked again over the same
        conversation, the model gave up. Its advice for a refusal is a fresh context, not a retry."""
        script = [
            ("web_search", {"query": "FINDME-1"}),                                                  # 1
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2, "why": "because A"}]}),  # 2
            REFUSAL,                                                                                # 3
            ("submit_cells", {"forecasts": [{"k": "b", "probability": 0.3}]}),                      # 4: from the ledger
            REFUSAL,                                                                                # 5: again, after a delivery
            ("submit_forecast", {"forecasts": [], "rationale": "r"}),                               # 6
            "done",
        ]
        for loop in ({"max_turns": 50, "withhold_final": True, "warn_missing_keys": False}, {}):
            with self.subTest(loop=sorted(loop)):
                res, model = self.run_pi(script, min_research=0, prompt="THE TASK", cell_schema=FLAT,
                                         flat_context={"carry": ["why"]}, **loop)
                self.assertEqual(len(model.requests), len(script))
                self.assertIn("FINDME-1", model.sent(3))
                for n, got in ((4, 1), (6, 2)):
                    self.assertEqual([m["role"] for m in model.requests[n - 1]["messages"]], ["system", "user"])
                    for part in ("THE TASK", "PROGRESS (written by the harness", f"Received so far: {got} of 2.",
                                 "a: because A"):
                        self.assertIn(part, model.sent(n))
                    self.assertNotIn("FINDME-1", model.sent(n))
                self.assertIn("Go on delivering what is missing with submit_cells", model.sent(4))
                made = [e["entry"] for e in events(res, "entry_appended") if e["entry"]["type"] == "compaction"]
                self.assertEqual([m["details"]["reason"] for m in made], ["the provider refused the reply"] * 2)
                self.assertIsNone(res["fatal"])
                self.assertEqual(sorted(res["cells"]), ["a", "b"])
                # counted apart from an ordinary provider error
                self.assertEqual((res["usage"]["refusals"], res["usage"]["refused"]), (2, False))
                self.assertIn("content_filter", res["usage"]["api_error"])
                self.assertEqual((res["delivery"]["refusals"], res["delivery"]["refusal_resets"]), (2, 2))

    def test_refusals_after_the_reset_stop_the_call(self):
        res, model = self.run_pi([("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]})] + [REFUSAL] * 10,
                                 min_research=0, max_turns=50, withhold_final=True, warn_missing_keys=False,
                                 cell_schema=FLAT, flat_context=True)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertEqual(len(model.requests), 1 + 3)          # refused, the reset, refused, a nudge, refused: no more
        self.assertEqual([m["role"] for m in model.requests[2]["messages"]], ["system", "user"])
        self.assertIn("1 of 2 cells are still missing", model.last_user(4))      # the nudge, not the final answer
        self.assertIn("3 replies in a row failed or were cut off at the output limit (the last was refused by the provider)",
                      res["fatal"])
        fatal = json.load(open(os.path.join(res["workdir"], "fatal.json")))
        self.assertEqual((fatal["refusals"], fatal["last_refused"], fatal["received"]), (3, True, 1))
        self.assertEqual((res["usage"]["refusals"], res["usage"]["refused"]), (3, True))
        self.assertEqual((res["delivery"]["refusals"], res["delivery"]["refusal_resets"]), (3, 1))
        self.assertEqual(sorted(res["cells"]), ["a"])

    def test_a_refusal_past_the_turn_limit_is_not_a_reset(self):
        # max_turns=2: from the first reply on only submit_forecast is offered, and the ledger would ask for
        # cells. As without the option, a reply refused there ends the call with what was delivered.
        res, model = self.run_pi([
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]}),                      # 1: the limit
            REFUSAL,                                                                                # 2
            "never asked",
        ], min_research=0, max_turns=2, warn_missing_keys=False, cell_schema=FLAT, flat_context=True)
        self.assertEqual(model.tools(2), {"submit_forecast"})
        self.assertEqual(len(model.requests), 2)
        self.assertEqual(events(res, "compaction_end") + [e for e in events(res, "entry_appended")
                                                          if e["entry"]["type"] == "compaction"], [])
        self.assertEqual((res["delivery"]["refusals"], res["delivery"]["refusal_resets"]), (1, 0))
        self.assertEqual((res["usage"]["refusals"], res["usage"]["refused"]), (1, True))
        self.assertEqual(sorted(res["cells"]), ["a"])

    def test_the_carried_fields_share_their_room_evenly(self):
        """60,000 characters were 284 a rationale for EEAI's 211, and past them the last delivered were dropped."""
        three = [{"k": "a", "probability": 0.1, "why": "short A"},
                 {"k": "b", "probability": 0.2, "why": "B" * 500},
                 {"k": "c", "probability": 0.3, "why": "C" * 500}]
        script = [turn(("submit_cells", {"forecasts": three}), prompt_tokens=11000), "done"]
        for chars, b, c, note in ((300, "B" * 141 + "…", "C" * 141 + "…", " (2 of 3 shortened for length)"),
                                  (None, "B" * 500, "C" * 500, "")):
            with self.subTest(carry_chars=chars):
                res, model = self.run_pi(script, min_research=0, cell_schema=FLAT, allowed_keys=["a", "b", "c", "d"],
                                         flat_context=dict({"carry": ["why"], "compact_at": 100},
                                                           **({"carry_chars": chars} if chars else {})))
                ledger = model.requests[1]["messages"][1]["content"][0]["text"]
                self.assertIn(f"Your why for what you delivered{note}:\na: short A\nb: {b}\nc: {c}\n\n", ledger)
                if chars:      # 300 characters, the keys and all: the short one whole, the long ones alike
                    self.assertEqual(sum(map(len, ("a: short A", f"b: {b}", f"c: {c}"))), 300)

    def test_without_the_option_the_conversation_is_left_alone(self):
        res, model = self.run_pi([
            ("submit_cells", {"forecasts": BIG}),
            ("submit_forecast", {"forecasts": [{"k": "b", "probability": 0.5}], "rationale": "r"}),
            "done",
        ], min_research=0)
        self.assertIn("0.123456789", model.sent(3))
        self.assertEqual(events(res, "entry_appended"), [])

    def test_a_call_past_the_schemas_bound_is_refused_briefly(self):
        cells = {"type": "object", "required": ["forecasts"],
                 "properties": {"forecasts": {"type": "array", "maxItems": 2, "items": SCHEMA}}}
        three = [{"k": "a", "probability": 0.111}, {"k": "b", "probability": 0.222}, {"k": "c", "probability": 0.333}]
        res, model = self.run_pi([
            ("submit_cells", {"forecasts": three}),                                 # 1: refused whole
            ("submit_cells", {"forecasts": three[:2]}),                             # 2
            ("submit_forecast", {"forecasts": [], "rationale": "r"}),
            "done",
        ], min_research=0, flat_context=True, tool_parameters={"submit_cells": cells})
        refused = model.tool_result(2)
        self.assertIn('Validation failed for tool "submit_cells"', refused)
        self.assertIn("forecasts", refused)
        self.assertIn("Nothing in this call was saved", refused)
        self.assertIn("smaller pieces", refused)
        self.assertNotIn("Received arguments", refused)      # pi's echo of the whole call
        self.assertNotIn("0.333", refused)
        self.assertNotIn("0.333", model.sent(3))             # and the refused call's cells are gone too
        self.assertIn("The harness now empties this call's `forecasts`", refused)
        self.assertNotIn("saved on disk", refused)
        # a call pi did not run is emptied: cut down to its keys it would still be past the bound
        self.assertEqual(json.loads(calls(model, 3)[0]["function"]["arguments"]), {"forecasts": []})
        self.assertEqual(json.loads(calls(model, 4)[1]["function"]["arguments"]),
                         {"forecasts": [{"k": "a", "probability": 0.111}, {"k": "b", "probability": 0.222}]})
        self.assertEqual([json.loads(l)["accepted"] for l in open(os.path.join(res["workdir"], "pieces.jsonl"))], [2])
        self.assertEqual(sorted(res["cells"]), ["a", "b"])

    def test_near_the_window_the_conversation_becomes_the_ledger(self):
        """Ours, from the provider's token counts, with no model call: the
        prompt again, what is received and missing, and the carried fields."""
        script = [
            ("web_search", {"query": "FINDME-1"}),                                                    # 1
            turn(("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2, "why": "because A"}]}),
                 prompt_tokens=11000, completion_tokens=500),                                         # 2: past half the window
            ("submit_cells", {"forecasts": [{"k": "b", "probability": 0.3}]}),                        # 3
            ("submit_forecast", {"forecasts": [], "rationale": "r"}),                                 # 4
            "done",
        ]
        schema = dict(SCHEMA, properties=dict(SCHEMA["properties"], why={"type": "string"}))
        res, model = self.run_pi(script, limits={"contextWindow": 20000, "maxTokens": 2000}, min_research=0,
                                 prompt="THE TASK", cell_schema=schema, flat_context={"carry": ["why"]})
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertEqual(len(model.requests), len(script))            # no summary call was made
        self.assertIn("FINDME-1", model.sent(2))
        ledger = model.sent(3)
        self.assertNotIn("FINDME-1", ledger)                          # the conversation before is gone
        for part in ("THE TASK", "PROGRESS (written by the harness", "Received so far: 1 of 2.",
                     "Still missing (1): b.", "a: because A", "Research so far: 1 tool call(s)"):
            self.assertIn(part, ledger)
        # the turn that was under way is kept: its call and its result
        self.assertIn("The harness keeps your latest delivery whole", ledger)
        self.assertEqual(json.loads(calls(model, 3)[0]["function"]["arguments"]),
                         {"forecasts": [{"k": "a", "probability": 0.2, "why": "because A"}]})   # SCHEMA requires probability
        self.assertEqual(json.loads(model.tool_result(3).split(" The harness")[0])["missing_first"], ["b"])
        made = [e["entry"] for e in events(res, "entry_appended") if e["entry"]["type"] == "compaction"]
        self.assertEqual(len(made), 1)
        self.assertEqual((made[0]["details"]["tokens"], made[0]["fromHook"]), (11500, True))
        self.assertEqual(events(res, "compaction_start"), [])         # pi's own compaction never ran
        self.assertEqual({k: c["probability"] for k, c in res["cells"].items()}, {"a": 0.2, "b": 0.3})

    def test_pis_own_compaction_gets_the_ledger_not_a_summary_call(self):
        # 16,384 tokens under the window pi compacts by itself: a research turn here, so no edit of ours.
        script = [
            LONG[0],                                                                                  # 1
            turn(LONG[1], prompt_tokens=190000),                                                      # 2
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]}),                        # 3
            ("submit_forecast", {"forecasts": [{"k": "b", "probability": 0.3}], "rationale": "r"}),   # 4
            "done",
        ]
        res, model = self.run_pi(script, limits={"contextWindow": 200000, "maxTokens": 2000}, min_research=0,
                                 prompt="THE TASK", flat_context={"compact_at": 10 ** 9})
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertEqual(len(model.requests), len(script))            # no summary call
        ends = events(res, "compaction_end")
        self.assertEqual([(e["reason"], e.get("errorMessage"), bool(e.get("result"))) for e in ends],
                         [("threshold", None, True)])
        self.assertIn("FINDME-1", model.sent(2))
        self.assertNotIn("FINDME-1", model.sent(3))
        self.assertIn("PROGRESS (written by the harness", model.sent(3))
        self.assertIn("THE TASK", model.sent(3))
        self.assertIn("Research so far: 2 tool call(s)", model.sent(3))
        self.assertEqual(sorted(res["cells"]), ["a", "b"])

    def test_a_full_context_stops_the_call_at_once(self):
        """2026-12-03: 203 "prompt is too long" refusals in a row, each nudged."""
        res, model = self.run_pi(LONG + [
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]}),
        ] + [OVERFLOW] * 12, min_research=0, max_turns=50, withhold_final=True, warn_missing_keys=False)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        # the refusal, pi's summary call (refused as well), one try from the ledger alone: not 50 turns
        self.assertEqual(len(model.requests), 3 + 3)
        self.assertFalse(any(e.get("result") for e in events(res, "compaction_end")))     # pi's summary never worked
        self.assertIn("the context is full and could not be compacted", res["fatal"])
        self.assertEqual(res["usage"]["fatal"], res["fatal"])
        self.assertIn("prompt is too long", res["usage"]["api_error"])
        fatal = json.load(open(os.path.join(res["workdir"], "fatal.json")))
        self.assertEqual((fatal["received"], fatal["of"], fatal["last_stop"]), (1, 2, "error"))
        self.assertEqual(sorted(res["cells"]), ["a"])     # what was delivered before is kept
        self.assertNotIn("Now call submit_forecast", model.sent(len(model.requests)))

    def test_any_call_whose_context_pi_cannot_compact_goes_on_from_the_ledger(self):
        """Without flat_context too (AIRO, RSI, LEAP, ForecastBench): pi's summary call is tried, and when it
        fails the harness compacts to the ledger, once, in place of stopping."""
        script = LONG + [
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]}),                        # 3
            OVERFLOW,                                                                                 # 4: the reply
            OVERFLOW,                                                                                 # 5: pi's summary call
            ("submit_forecast", {"forecasts": [{"k": "b", "probability": 0.3}], "rationale": "r"}),   # 6: from the ledger
            "done",
        ]
        for loop in ({"max_turns": 50, "withhold_final": True, "warn_missing_keys": False}, {}):
            with self.subTest(loop=sorted(loop)):
                res, model = self.run_pi(script, min_research=0, prompt="THE TASK", **loop)
                self.assertEqual(len(model.requests), len(script))
                self.assertIsNone(res["fatal"])
                self.assertEqual(len(model.requests[5]["messages"]), 2)
                for part in ("THE TASK", "PROGRESS (written by the harness", "Received so far: 1 of 2.", "Still missing (1): b."):
                    self.assertIn(part, model.sent(6))
                self.assertNotIn("FINDME-1", model.sent(6))
                self.assertIn("0.2", model.sent(4))              # nothing was pruned before: flat_context is off
                self.assertEqual(sorted(res["cells"]), ["a", "b"])

    def test_pis_failed_threshold_compaction_is_made_good_at_the_next_turn(self):
        """2026-12-03, turn 57: pi's summary hit its own output cap, and nothing compacted until the context was full."""
        script = [
            LONG[0],                                                                                  # 1
            turn(LONG[1], prompt_tokens=190000),                                                      # 2: past pi's threshold
            OVERFLOW,                                                                                 # 3: pi's summary call fails
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]}),                        # 4
            ("submit_forecast", {"forecasts": [{"k": "b", "probability": 0.3}], "rationale": "r"}),   # 5: from the ledger
            "done",
        ]
        res, model = self.run_pi(script, limits={"contextWindow": 200000, "maxTokens": 2000}, min_research=0,
                                 max_turns=50, withhold_final=True, warn_missing_keys=False, prompt="THE TASK")
        self.assertEqual(len(model.requests), len(script))
        self.assertIsNone(res["fatal"])
        self.assertIn("FINDME-1", model.sent(4))
        self.assertNotIn("FINDME-1", model.sent(5))
        self.assertIn("Received so far: 1 of 2.", model.sent(5))
        self.assertEqual([(e["reason"], bool(e.get("result"))) for e in events(res, "compaction_end")], [("threshold", False)])
        self.assertEqual(sorted(res["cells"]), ["a", "b"])

    def test_the_result_says_what_limits_pi_gave_the_model(self):
        """A model that a models.json defines without contextWindow and maxTokens runs at 128,000 and 16,384."""
        answer = [("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.2}], "rationale": "r"}), "done"]
        res, _ = self.run_pi(answer, min_research=0)                  # the test's own entry gives no limits
        self.assertEqual((res["usage"]["model_limits"]["context_window"], res["usage"]["model_limits"]["max_tokens"]),
                         harness.PI_FALLBACK_LIMITS)
        self.assertTrue(res["usage"]["limits_fallback"])
        res, _ = self.run_pi(answer, limits={"contextWindow": 1000000, "maxTokens": 128000, "reasoning": True}, min_research=0)
        self.assertEqual(res["usage"]["model_limits"], {"provider": "fake", "id": "scripted", "api": "openai-completions",
                                                        "context_window": 1000000, "max_tokens": 128000, "reasoning": True})
        self.assertFalse(res["usage"]["limits_fallback"])

    def test_a_full_context_is_mended_once_by_the_ledger(self):
        script = LONG + [
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]}),                        # 3
            OVERFLOW,                                                                                 # 4: pi compacts (the ledger), retries
            ("submit_forecast", {"forecasts": [{"k": "b", "probability": 0.3}], "rationale": "r"}),   # 5
            "done",
        ]
        res, model = self.run_pi(script, min_research=0, max_turns=50, withhold_final=True, warn_missing_keys=False,
                                 prompt="THE TASK", flat_context=True)
        self.assertEqual(len(model.requests), len(script))
        self.assertIsNone(res["fatal"])
        self.assertIn("FINDME-1", model.sent(4))
        self.assertNotIn("FINDME-1", model.sent(5))
        self.assertIn("Received so far: 1 of 2.", model.sent(5))
        self.assertEqual([(e["reason"], bool(e.get("result"))) for e in events(res, "compaction_end")], [("overflow", True)])
        self.assertEqual(sorted(res["cells"]), ["a", "b"])

    def test_a_context_the_ledger_cannot_mend_stops_the_call(self):
        res, model = self.run_pi(LONG + [
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]}),
            OVERFLOW, OVERFLOW, OVERFLOW, OVERFLOW, OVERFLOW, OVERFLOW,
        ], min_research=0, max_turns=50, withhold_final=True, warn_missing_keys=False, flat_context=True)
        # the refusal, the retry after pi's compaction, one more with nothing kept but the ledger: no more
        self.assertEqual(len(model.requests), 6)
        # pi's compaction from the ledger worked; what came after did not (the last event may not reach the trace)
        ends = [bool(e.get("result")) for e in events(res, "compaction_end")]
        self.assertEqual((ends[0], any(ends[1:])), (True, False), ends)
        self.assertEqual(len(model.requests[5]["messages"]), 2)       # the system prompt and the ledger
        self.assertIn("the context is full and could not be compacted", res["fatal"])
        self.assertEqual(sorted(res["cells"]), ["a"])

    def test_replies_failing_in_a_row_stop_the_call(self):
        res, model = self.run_pi([("web_search", {"query": "q"})] + [REFUSAL] * 10,
                                 min_research=0, max_turns=50, withhold_final=True, warn_missing_keys=False)
        self.assertEqual(len(model.requests), 4)          # three refusals, two nudges between them
        self.assertIn("3 replies in a row failed or were cut off", res["fatal"])
        self.assertEqual(json.load(open(os.path.join(res["workdir"], "fatal.json")))["turns"], 1)
        # without flat_context a refusal is nudged as before, and counted for what it is
        self.assertEqual([len(r["messages"]) for r in model.requests], [2, 4, 5, 6])     # nothing was removed
        self.assertEqual((res["usage"]["refusals"], res["usage"]["refused"]), (3, True))
        self.assertFalse(os.path.exists(os.path.join(res["workdir"], "flat.json")))

    def test_calls_cut_off_in_a_row_stop_the_call(self):
        # Cut off inside a tool call, pi answers the call itself ("was not executed") and goes on: no nudge is asked for.
        cut = turn(("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]}), completion_tokens=2000, finish="length")
        res, model = self.run_pi([cut] * 10, limits={"contextWindow": 200000, "maxTokens": 2000}, min_research=0,
                                 max_turns=50, withhold_final=True, warn_missing_keys=False, flat_context=True)
        self.assertIn("was not executed: the response hit the output token limit", model.tool_result(2))
        self.assertLessEqual(len(model.requests), 4)      # three cut off, and at most the reply to the last
        self.assertIn("3 replies in a row failed or were cut off", res["fatal"])
        self.assertEqual(res["cells"], {})
        self.assertNotIn("0.2", model.sent(3))            # the cut-off calls' cells do not pile up either

    # pi shows every failed attempt to turn_end, then retries by itself: three times, 2s, 4s and 8s apart
    # (20, 40 and 80 ms here). A strike per failure ended a call on the third 529 in a row, before pi's last retry.
    FAST = {"retry": {"baseDelayMs": 20}}
    ANSWER = [("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]}),
              ("submit_forecast", {"forecasts": [{"k": "b", "probability": 0.3}], "rationale": "r"}),
              "done"]

    def test_an_overloaded_provider_is_ridden_out_by_pis_own_retries(self):
        for busy in (BUSY, LIMITED):
            for loop in ({"max_turns": 50, "withhold_final": True, "warn_missing_keys": False},   # AIRO, EEAI, RSI
                         {}):                                                                       # ForecastBench
                with self.subTest(status=529 if busy is BUSY else 429, loop=sorted(loop)):
                    res, model = self.run_pi([busy] * 3 + self.ANSWER, settings=self.FAST, min_research=0, **loop)
                    self.assertEqual(len(model.requests), 3 + len(self.ANSWER))
                    self.assertIsNone(res["fatal"])
                    self.assertFalse(os.path.exists(os.path.join(res["workdir"], "fatal.json")))
                    self.assertEqual(sorted(res["cells"]), ["a", "b"])
                    self.assertNotIn("Now call submit_forecast", model.sent(4))      # pi's retry, not a nudge of ours

    def test_overloaded_mid_call_and_in_a_row_between_turns(self):
        # three 529s, an answer, three more: the strikes do not add up across a reply that worked
        script = [BUSY] * 3 + self.ANSWER[:1] + [BUSY] * 3 + self.ANSWER[1:]
        res, model = self.run_pi(script, settings=self.FAST, min_research=0, max_turns=50, withhold_final=True,
                                 warn_missing_keys=False)
        self.assertEqual(len(model.requests), len(script))
        self.assertIsNone(res["fatal"])
        self.assertEqual(sorted(res["cells"]), ["a", "b"])

    def test_six_overloaded_replies_in_a_row_are_one_strike(self):
        # pi gives up after its fourth attempt; that is one strike, and the nudge starts pi's retries afresh
        res, model = self.run_pi([BUSY] * 6 + self.ANSWER, settings=self.FAST, min_research=0, max_turns=50,
                                 withhold_final=True, warn_missing_keys=False)
        self.assertEqual(len(model.requests), 6 + len(self.ANSWER))
        self.assertIsNone(res["fatal"])
        self.assertEqual(sorted(res["cells"]), ["a", "b"])

    def test_a_provider_that_stays_overloaded_stops_the_call(self):
        res, model = self.run_pi(self.ANSWER[:1] + [BUSY] * 40, settings=self.FAST, min_research=0, max_turns=50,
                                 withhold_final=True, warn_missing_keys=False)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertEqual(len(model.requests), 1 + 3 * 4)      # three runs of pi's four attempts: no more
        self.assertIn("3 replies in a row failed or were cut off", res["fatal"])
        self.assertIn("529", res["fatal"])
        self.assertEqual((res["usage"]["refusals"], res["usage"]["refused"]), (0, False))   # an error, not a refusal
        self.assertNotIn("refused by the provider", res["fatal"])
        self.assertEqual(sorted(res["cells"]), ["a"])         # what was delivered before is kept

    def test_failed_replies_after_the_answer_are_not_a_failed_call(self):
        debrief = {"tool": {"name": "submit_debrief", "description": "d",
                            "parameters": {"type": "object", "properties": {"a": {"type": "string"}}}},
                   "prompt": "Debrief now.", "retries": 1}
        res, model = self.run_pi([
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.1}, {"k": "b", "probability": 0.2}],
                                 "rationale": "r"}),
        ] + [REFUSAL] * 10, min_research=0, max_turns=50, debrief=debrief)
        self.assertIsNone(res["fatal"])
        self.assertFalse(os.path.exists(os.path.join(res["workdir"], "fatal.json")))
        self.assertEqual(sorted(res["cells"]), ["a", "b"])
        self.assertLessEqual(len(model.requests), 1 + 3)      # the debrief's own bound: two tries

    def test_a_failed_reply_is_not_a_turn(self):
        # max_turns=3 forces the final answer on turn 2: two refusals on the way do not bring it forward.
        res, model = self.run_pi([
            REFUSAL,                                                                                  # 1
            ("web_search", {"query": "q"}),                                                           # 2: turn 1
            REFUSAL,                                                                                  # 3
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.2}], "rationale": "r"}),   # 4: turn 2
            "done",
        ], min_research=0, max_turns=3, withhold_final=True, warn_missing_keys=False)
        self.assertIsNone(res["fatal"])
        self.assertIn("web_search", model.tools(4))       # not yet down to submit_forecast alone
        self.assertEqual(sorted(res["cells"]), ["a"])

    def test_a_reply_cut_at_the_output_limit_is_asked_for_smaller_pieces(self):
        """2026-12-03, the retry: one reply of 128,000 tokens, all reasoning.
        Asked for the final answer, the model gave up 609 components."""
        res, model = self.run_pi([
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]}),                        # 1
            turn("so far so", completion_tokens=2000, finish="length"),                               # 2: the cap itself
            ("submit_cells", {"forecasts": [{"k": "b", "probability": 0.3}]}),                        # 3
            ("submit_forecast", {"forecasts": [], "rationale": "r"}),
            "done",
        ], limits={"contextWindow": 200000, "maxTokens": 2000}, min_research=0, max_turns=50, withhold_final=True,
            warn_missing_keys=False)
        nudge = model.last_user(3)
        self.assertTrue(nudge.startswith("Your last reply was cut off at the output limit"), nudge)
        self.assertIn("call submit_cells with fewer cells per call (1 still missing)", nudge)
        self.assertNotIn("Now call submit_forecast", nudge)
        self.assertIsNone(res["fatal"])
        self.assertEqual(sorted(res["cells"]), ["a", "b"])

    def test_keep_last_configurable_and_echoed_marker_is_stripped(self):
        """keep_last=2 retains the two latest deliveries whole; echoing `_omitted_by_harness` never counts
        as a cell value and is stripped before saving."""
        res, model = self.run_pi([
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.11}]}),                     # 1
            ("submit_cells", {"forecasts": [{"k": "b", "probability": 0.22}]}),                     # 2
            # echoing only key + harness marker is rejected as valueless (does not overwrite a)
            ("submit_cells", {"forecasts": [{"k": "a", "_omitted_by_harness": "SAVED TO DISK"}]}),  # 3
            # delivering c pushes turn 1 out of keep_last=2; echoing marker alongside real value strips it
            ("submit_cells", {"forecasts": [{"k": "c", "probability": 0.33, "_omitted_by_harness": "echo"}]}),  # 4
            ("submit_forecast", {"forecasts": [{"k": "a", "_omitted_by_harness": "SAVED TO DISK"},
                                               {"k": "d", "probability": 0.44, "_omitted_by_harness": "echo"}],
                                 "rationale": "r"}),                                                # 5
            "done",
        ], min_research=0, cell_schema=FLAT, allowed_keys=["a", "b", "c", "d"], flat_context={"keep_last": 2})
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        # after turn 2: both turns 1 and 2 are kept whole under keep_last=2
        self.assertIn("0.11", model.sent(3))
        self.assertIn("0.22", model.sent(3))
        # turn 3: marker-only cell was refused as bare
        self.assertTrue(json.loads(model.tool_result(4))["error"].startswith("Nothing was delivered by this call"))
        # after turn 4 (3rd delivery): turn 1 is now pruned with marker, turns 2 and 4 remain whole
        self.assertNotIn("0.11", model.sent(5))
        self.assertIn("0.22", model.sent(5))
        self.assertIn("0.33", model.sent(5))
        c1 = json.loads(calls(model, 5)[0]["function"]["arguments"])["forecasts"][0]
        self.assertIn("SAVED TO DISK (probability: 1 value)", c1["_omitted_by_harness"])
        # final answer dropped marker-only `a` and stripped `_omitted_by_harness` from `c` and `d`
        self.assertEqual({k: c["probability"] for k, c in res["cells"].items()}, {"a": 0.11, "b": 0.22, "c": 0.33, "d": 0.44})
        for k, cell in res["cells"].items():
            self.assertNotIn("_omitted_by_harness", cell, k)

    def test_per_cell_delivery_receipts_and_nested_summaries(self):
        """Generic receipts report new/updated/unchanged counts and leaf-set summaries for nested dicts."""
        nested_schema = {
            "type": "object", "required": ["k"],
            "properties": {"k": {"type": "string"}, "forecasts": {"type": "object"}, "rationale": {"type": "string"}},
        }
        cell_a = {"k": "a", "forecasts": {"2026": {"low": {"q05": 1, "q50": 2, "q95": 3},
                                                   "high": {"q05": 2, "q50": 4, "q95": 6}}},
                  "rationale": "growth model"}
        cell_a_reordered = {"rationale": "growth model", "k": "a",
                            "forecasts": {"2026": {"high": {"q95": 6, "q50": 4, "q05": 2},
                                                   "low": {"q95": 3, "q50": 2, "q05": 1}}}}
        cell_b = {"k": "b", "forecasts": {"2025": {"q05": 10, "q25": 11, "q50": 12, "q75": 13, "q95": 14}}}
        cell_b_upd = {"k": "b", "forecasts": {"2025": {"q05": 10, "q25": 11, "q50": 15, "q75": 16, "q95": 17}}}
        cell_c = {"k": "c", "forecasts": {"2025": {"q05": 1, "q50": 2, "q95": 3}}}
        res, model = self.run_pi([
            ("submit_cells", {"forecasts": [cell_a, cell_b]}),                                      # 1: 2 new
            ("submit_cells", {"forecasts": [cell_a_reordered, cell_b_upd, cell_c]}),                # 2: 1 unchanged, 1 updated, 1 new
            ("submit_forecast", {"forecasts": [], "rationale": "r"}),
            "done",
        ], min_research=0, cell_schema=nested_schema, allowed_keys=["a", "b", "c"], flat_context={"carry": ["rationale"]})
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        r1 = json.loads(model.tool_result(2).split(" The harness")[0])
        self.assertEqual((r1["accepted"], r1["new"], r1["updated"], r1["unchanged"]), (2, 2, 0, 0))
        self.assertEqual(r1["receipts"], [
            {"key": "a", "status": "new", "stored": "forecasts: 2 sets (6 numbers), rationale: 12 chars"},
            {"key": "b", "status": "new", "stored": "forecasts: 1 set (5 numbers)"},
        ])
        r2 = json.loads(model.tool_result(3).split(" The harness")[0])
        self.assertEqual((r2["accepted"], r2["new"], r2["updated"], r2["unchanged"]), (3, 1, 1, 1))
        self.assertEqual([(x["key"], x["status"]) for x in r2["receipts"]], [("a", "unchanged"), ("b", "updated"), ("c", "new")])
        self.assertIn("Unchanged cells were already saved identically on disk", r2["note"])
        # turn 1 was pruned on turn 2 with nested summary in `_omitted_by_harness`
        c1 = json.loads(calls(model, 3)[0]["function"]["arguments"])["forecasts"]
        self.assertIn("SAVED TO DISK (forecasts: 2 sets (6 numbers))", c1[0]["_omitted_by_harness"])
        self.assertIn("SAVED TO DISK (forecasts: 1 set (5 numbers))", c1[1]["_omitted_by_harness"])
        self.assertEqual(res["cells"]["b"]["forecasts"]["2025"]["q50"], 15)

    def test_identical_pure_resends_refused_and_trigger_reset_then_stop(self):
        """Identical pure resends are refused without duplicating pieces.jsonl, pruned immediately,
        reset the conversation after 3 in a row, and stop the call if resends continue without new cells."""
        a1 = {"k": "a", "probability": 0.2, "why": "because A"}
        a1_reordered = {"why": "because A", "probability": 0.2, "k": "a"}
        # Part 1: 3 identical resends trigger a reset, then model recovers by delivering b
        res, model = self.run_pi([
            ("web_search", {"query": "FINDME-RESEND"}),                                             # 1
            ("submit_cells", {"forecasts": [a1]}),                                                  # 2: new
            ("submit_cells", {"forecasts": [a1_reordered]}),                                        # 3: resend 1
            ("submit_cells", {"forecasts": [a1]}),                                                  # 4: resend 2
            ("submit_cells", {"forecasts": [a1]}),                                                  # 5: resend 3 -> reset
            ("submit_cells", {"forecasts": [{"k": "b", "probability": 0.3}]}),                      # 6: recovers
            ("submit_forecast", {"forecasts": [], "rationale": "r"}),
            "done",
        ], min_research=0, prompt="THE TASK", cell_schema=FLAT, flat_context={"carry": ["why"]})
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        err1 = json.loads(model.tool_result(4))
        self.assertTrue(err1["error"].startswith("Pure resend: all 1 cell(s) were already saved identically on disk"))
        self.assertEqual((err1["accepted"], err1["new"], err1["updated"], err1["unchanged"]), (0, 0, 0, 1))
        self.assertEqual(err1["receipts"][0]["status"], "unchanged")
        # resend call was pruned immediately with DUPLICATE RESEND marker (not kept whole)
        resend_arg = json.loads(calls(model, 4)[2]["function"]["arguments"])["forecasts"][0]
        self.assertIn("DUPLICATE RESEND", resend_arg["_omitted_by_harness"])
        # 3rd identical resend triggered ledger reset
        self.assertIn("That is 3 no-progress calls in a row: the conversation is now replaced by a note of your progress",
                      model.tool_result(6))
        self.assertIn("PROGRESS (written by the harness", model.sent(6))
        self.assertNotIn("FINDME-RESEND", model.sent(6))
        # pieces.jsonl has only the 2 real deliveries (no duplicate lines from the 3 identical resends)
        self.assertEqual(len(list(open(os.path.join(res["workdir"], "pieces.jsonl")))), 2)
        self.assertEqual((res["delivery"]["resend_calls"], res["delivery"]["stall_resets"]), (3, 1))
        self.assertIsNone(res["fatal"])
        self.assertEqual(sorted(res["cells"]), ["a", "b"])

        # Part 2: 3 more identical resends after the reset (no new cell) stop the call cleanly
        res2, model2 = self.run_pi([("submit_cells", {"forecasts": [a1]})] * 10,
                                   min_research=0, max_turns=50, cell_schema=FLAT, flat_context=True)
        self.assertLessEqual(len(model2.requests), 1 + 6 + 1)
        self.assertIn("pure resends", res2["fatal"])
        self.assertEqual((res2["delivery"]["resend_calls"], res2["delivery"]["stall_resets"]), (6, 1))
        self.assertEqual(sorted(res2["cells"]), ["a"])

    def test_jittered_same_key_overwrites_saved_and_break_loop(self):
        """Jittered resends of the same key(s) while cells are missing are saved on disk so legitimate
        revisions work, warn on repeat, and trigger a ledger reset on the 3rd consecutive overwrite."""
        res, model = self.run_pi([
            ("web_search", {"query": "FINDME-JITTER"}),                                             # 1
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.20}]}),                     # 2: new
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.21}]}),                     # 3: 1st revision (ok)
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.22}]}),                     # 4: 2nd same-key (warn)
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.23}]}),                     # 5: 3rd same-key -> reset
            ("submit_cells", {"forecasts": [{"k": "b", "probability": 0.50}]}),                     # 6: recovers
            ("submit_forecast", {"forecasts": [], "rationale": "r"}),
            "done",
        ], min_research=0, prompt="THE TASK", cell_schema=FLAT, flat_context=True)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        r_rev1 = json.loads(model.tool_result(4).split(" The harness")[0])
        self.assertEqual((r_rev1["new"], r_rev1["updated"]), (0, 1))
        self.assertNotIn("note", r_rev1)                           # single legitimate revision: no warning
        r_rev2 = json.loads(model.tool_result(5).split(" The harness")[0])
        self.assertIn("repeatedly overwriting", r_rev2["note"])    # 2nd same-key overwrite warns
        r_rev3 = json.loads(model.tool_result(6).split(" The harness")[0])
        self.assertIn("conversation is now replaced", r_rev3["note"])
        self.assertIn("PROGRESS (written by the harness", model.sent(6))
        self.assertNotIn("FINDME-JITTER", model.sent(6))
        self.assertEqual((res["delivery"]["resend_calls"], res["delivery"]["stall_resets"]), (2, 1))
        # latest revised value 0.23 was preserved on disk
        self.assertEqual({k: c["probability"] for k, c in res["cells"].items()}, {"a": 0.23, "b": 0.50})
        self.assertIsNone(res["fatal"])

    def test_stalled_overwrites_across_different_keys_and_complete_revisions_allowed(self):
        """4 consecutive no-new-cell overwrites across different keys while missing > 0 trigger a stall reset;
        once missing == 0, intentional revisions are never penalized."""
        res, model = self.run_pi([
            ("web_search", {"query": "FINDME-STALL"}),                                              # 1
            ("submit_cells", {"forecasts": [{"k": k, "probability": 0.1} for k in ("a", "b", "c", "d")]}),  # 2: 4 new (e missing)
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.2}]}),                      # 3: stall 1
            ("submit_cells", {"forecasts": [{"k": "b", "probability": 0.2}]}),                      # 4: stall 2
            ("submit_cells", {"forecasts": [{"k": "c", "probability": 0.2}]}),                      # 5: stall 3
            ("submit_cells", {"forecasts": [{"k": "d", "probability": 0.2}]}),                      # 6: stall 4 -> reset
            ("submit_cells", {"forecasts": [{"k": "e", "probability": 0.5}]}),                      # 7: missing == 0
            # 4 consecutive revisions after missing == 0: all allowed without reset
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.9}]}),                      # 8
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.91}]}),                     # 9
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.92}]}),                     # 10
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.93}]}),                     # 11
            ("submit_forecast", {"forecasts": [], "rationale": "r"}),
            "done",
        ], min_research=0, prompt="THE TASK", cell_schema=FLAT, allowed_keys=["a", "b", "c", "d", "e"], flat_context=True)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertIn("PROGRESS (written by the harness", model.sent(7))
        self.assertNotIn("FINDME-STALL", model.sent(7))
        self.assertEqual(res["delivery"]["stall_resets"], 1)       # only the pre-completion stall reset
        self.assertEqual(res["cells"]["a"]["probability"], 0.93)
        self.assertEqual(res["cells"]["d"]["probability"], 0.2)
        self.assertIsNone(res["fatal"])

    def test_mixed_empty_and_resend_calls_share_strike_counter(self):
        """Empty calls and pure resends share the 3-strike counter, and an overwrite does not clear strikes."""
        a1 = {"k": "a", "probability": 0.2}
        res, model = self.run_pi([
            ("web_search", {"query": "FINDME-MIX"}),                                                # 1
            ("submit_cells", {"forecasts": [a1]}),                                                  # 2: new
            self.EMPTY,                                                                             # 3: strike 1
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.25}]}),                     # 4: overwrite (must NOT clear strike!)
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.25}]}),                     # 5: identical resend -> strike 2
            self.EMPTY,                                                                             # 6: strike 3 -> reset
            ("submit_cells", {"forecasts": [{"k": "b", "probability": 0.3}]}),                      # 7
            ("submit_forecast", {"forecasts": [], "rationale": "r"}),
            "done",
        ], min_research=0, prompt="THE TASK", cell_schema=FLAT, flat_context=True)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertIn("PROGRESS (written by the harness", model.sent(7))
        self.assertNotIn("FINDME-MIX", model.sent(7))
        self.assertEqual((res["delivery"]["empty_calls"], res["delivery"]["resend_calls"]), (2, 1))
        self.assertEqual(res["delivery"]["empty_call_resets"], 1)
        self.assertEqual({k: c["probability"] for k, c in res["cells"].items()}, {"a": 0.25, "b": 0.3})

    def test_get_cells_readback_and_one_turn_delayed_pruning(self):
        """Under flat_context, get_cells reads back saved cells even after earlier calls were pruned,
        shows the full result for one turn, and prunes the toolResult one turn later."""
        res, model = self.run_pi([
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.123456789, "why": "because A"}]}),  # 1
            ("submit_cells", {"forecasts": [{"k": "b", "probability": 0.5}]}),                              # 2: prunes turn 1
            ("get_cells", {"keys": ["a", "c", "zzz", "a"]}),                                                # 3: readback
            ("submit_cells", {"forecasts": [{"k": "c", "probability": 0.7}]}),                              # 4: next turn -> prunes get_cells result
            ("submit_forecast", {"forecasts": [], "rationale": "r"}),                                       # 5
            "done",
        ], min_research=0, cell_schema=FLAT, allowed_keys=["a", "b", "c"], flat_context={"carry": ["why"]})
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertIn("get_cells", model.tools(1))
        # turn 1 was pruned by turn 2, so 0.123456789 is gone on request 3
        self.assertNotIn("0.123456789", model.sent(3))
        # request 4 (right after get_cells): model reads full cell `a`, plus missing and unknown lists
        rb = json.loads(model.tool_result(4))
        self.assertEqual(rb, {"cells": {"a": {"k": "a", "probability": 0.123456789, "why": "because A"}},
                              "missing": ["c"], "unknown": ["zzz"]})
        self.assertIn("0.123456789", model.sent(4))
        # request 5 (1 turn later): the get_cells toolResult has been pruned to a short note
        self.assertNotIn("0.123456789", model.sent(5))
        self.assertIn("[get_cells result for a omitted after reading", model.sent(5))
        # get_cells does not pollute evidence
        self.assertEqual(res["evidence"], [])
        self.assertEqual(sorted(res["cells"]), ["a", "b", "c"])

    def test_get_cells_gating_opt_out_and_size_cap(self):
        """get_cells is off without flat_context and when readback=False, obeys withhold_final and max_turns,
        and enforces the 64 KiB readback response cap."""
        # 1. Off without flat_context
        res0, model0 = self.run_pi([
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.5}], "rationale": "r"}), "done",
        ], min_research=0, warn_missing_keys=False)
        self.assertNotIn("get_cells", model0.tools(1))
        # 2. Opt-out via readback=False
        res1, model1 = self.run_pi([
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.5}], "rationale": "r"}), "done",
        ], min_research=0, warn_missing_keys=False, flat_context={"readback": False})
        self.assertNotIn("get_cells", model1.tools(1))
        # 3. Withheld until research floor, dropped when forcing, and respects 64 KiB cap
        big_why = "x" * 40000
        res2, model2 = self.run_pi([
            ("web_search", {"query": "q"}),                                                                  # 1: research floor
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.1, "why": big_why}]}),               # 2
            ("submit_cells", {"forecasts": [{"k": "b", "probability": 0.2, "why": big_why}]}),               # 3
            ("get_cells", {"keys": ["a", "b"]}),                                                             # 4: > 64 KiB -> b omitted_for_size
            ("submit_forecast", {"forecasts": [], "rationale": "r"}),                                        # 5: forced at max_turns=5
            "done",
        ], min_research=1, withhold_final=True, max_turns=5, cell_schema=FLAT, flat_context=True)
        self.assertEqual(res2["rc"], 0, open(os.path.join(res2["workdir"], "stderr.txt")).read())
        self.assertNotIn("get_cells", model2.tools(1))
        self.assertIn("get_cells", model2.tools(2))
        self.assertEqual(model2.tools(5), {"submit_forecast"})   # forcing drops get_cells too
        rb = json.loads(model2.tool_result(5))
        self.assertEqual(list(rb["cells"]), ["a"])
        self.assertEqual(rb["omitted_for_size"], ["b"])


@NEEDS_PI
class ExtraToolsTest(PiCase):
    """Declarative extra_tools through the real pi 0.99.2 + tool_cli.py call."""

    def _tool_end_events(self, trace_path, name):
        out = []
        for line in open(trace_path):
            if not line.strip():
                continue
            ev = json.loads(line)
            if ev.get("type") == "tool_execution_end" and ev.get("toolName") == name:
                out.append(ev)
        return out

    def test_module_handler_with_relative_imports_and_load_cells(self):
        """Module-import handler (supporting package-relative imports) reads freshly
        submitted cells from workdir via tool_cli.load_cells, through the real tool_cli.py."""
        harness.TOOL_CLI = self.real_cli
        pkg_root = os.path.join(self.tmp.name, "pkgs")
        pkg = os.path.join(pkg_root, "eeai_fake")
        os.makedirs(pkg)
        open(os.path.join(pkg, "__init__.py"), "w").write("")
        open(os.path.join(pkg, "instrument.py"), "w").write("MULTIPLIER = 10\n")
        open(os.path.join(pkg, "tools.py"), "w").write(textwrap.dedent("""\
            from . import instrument
            from fri_forecaster.tool_cli import load_cells

            def check_composed(params, *, workdir, label="default"):
                print("noisy print that must not break JSON")
                cells = load_cells(workdir)
                total = round(sum(c["probability"] * instrument.MULTIPLIER for c in cells.values()), 4)
                return {"label": label, "horizon": params["horizon"], "keys": sorted(cells), "scaled_sum": total}
        """))
        extra = [{
            "name": "check_composed",
            "description": "Check composed forecast from delivered cells.",
            "parameters": {
                "type": "object",
                "properties": {"horizon": {"type": "string"}},
                "required": ["horizon"],
            },
            "handler": {
                "module": "eeai_fake.tools",
                "function": "check_composed",
                "kwargs": {"label": "run-v2"},
            },
        }]
        py_path = pkg_root + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")
        res, model = self.run_pi([
            ("check_composed", {"horizon": "2030"}),                                  # 1: before submit_cells -> empty
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.4}]}),        # 2: writes pieces.jsonl
            ("check_composed", {"horizon": "2030"}),                                  # 3: sees cell "a"
            ("submit_forecast", {"forecasts": [{"k": "b", "probability": 0.6}], "rationale": "r"}),
            "done",
        ], min_research=0, research_tools=(), tool_descriptions={"submit_cells": "c", "submit_forecast": "f"},
            extra_tools=extra, env={"PYTHONPATH": py_path})
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertEqual(json.loads(model.tool_result(2)),
                         {"label": "run-v2", "horizon": "2030", "keys": [], "scaled_sum": 0})
        self.assertEqual(json.loads(model.tool_result(4)),
                         {"label": "run-v2", "horizon": "2030", "keys": ["a"], "scaled_sum": 4.0})
        self.assertEqual(res["evidence"], [])
        self.assertEqual({k: c["probability"] for k, c in res["cells"].items()}, {"a": 0.4, "b": 0.6})
        self.assertIsNone(res["fatal"])

    def test_file_handler_errors_timeout_and_crash_return_is_error(self):
        """File-path handler succeeds normally; exceptions, timeouts, and non-zero exits
        return {error: ...} with isError=True without crashing the run."""
        tool_file = os.path.join(self.tmp.name, "custom_handlers.py")
        open(tool_file, "w").write(textwrap.dedent("""\
            import sys, time

            def ok_fn(params):
                return {"doubled": params["x"] * 2}

            def boom_fn(params):
                raise ValueError("bad parameter value")

            def slow_fn(params):
                time.sleep(5)
                return {"never": True}

            def crash_fn(params):
                sys.stderr.write("fatal exit\\n")
                sys.exit(2)
        """))
        schema = {"type": "object", "properties": {"x": {"type": "number"}}}
        extra = [
            {"name": "ok_tool", "description": "ok", "parameters": schema,
             "handler": {"file": tool_file, "function": "ok_fn"}},
            {"name": "boom_tool", "description": "boom", "parameters": schema,
             "handler": {"file": tool_file, "function": "boom_fn"}},
            {"name": "slow_tool", "description": "slow", "parameters": schema,
             "handler": {"file": tool_file, "function": "slow_fn"}, "timeout_seconds": 0.3},
            {"name": "crash_tool", "description": "crash", "parameters": schema,
             "handler": {"file": tool_file, "function": "crash_fn"}},
        ]
        res, model = self.run_pi([
            ("ok_tool", {"x": 7}),            # 1 -> request 2
            ("boom_tool", {"x": 1}),          # 2 -> request 3
            ("slow_tool", {"x": 1}),          # 3 -> request 4
            ("crash_tool", {"x": 1}),         # 4 -> request 5
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.5}, {"k": "b", "probability": 0.5}],
                                 "rationale": "r"}),
            "done",
        ], min_research=0, extra_tools=extra)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertIsNone(res["fatal"])
        self.assertEqual(json.loads(model.tool_result(2)), {"doubled": 14})
        self.assertIn("ValueError: bad parameter value", json.loads(model.tool_result(3))["error"])
        self.assertIn("timed out after 0.3s", json.loads(model.tool_result(4))["error"])
        self.assertIn("crash_tool failed", json.loads(model.tool_result(5))["error"])

        ok_ev = self._tool_end_events(res["trace"], "ok_tool")
        boom_ev = self._tool_end_events(res["trace"], "boom_tool")
        slow_ev = self._tool_end_events(res["trace"], "slow_tool")
        crash_ev = self._tool_end_events(res["trace"], "crash_tool")
        self.assertFalse(ok_ev[0].get("isError"))
        self.assertTrue(boom_ev[0].get("isError"))
        self.assertTrue(slow_ev[0].get("isError"))
        self.assertTrue(crash_ev[0].get("isError"))
        self.assertEqual(res["evidence"], [])

    def test_prune_result_one_turn_delayed_pruning_under_flat_context(self):
        """Under flat_context, prune_result=True keeps the result for 1 turn then prunes it;
        prune_result=False stays intact; without flat_context, prune_result=True is not pruned."""
        tool_file = os.path.join(self.tmp.name, "prune_handlers.py")
        open(tool_file, "w").write(textwrap.dedent("""\
            def emit(params, tag):
                return {"payload": tag}
        """))
        extra = [
            {"name": "pruned_tool", "description": "pruned", "parameters": {"type": "object"},
             "handler": {"file": tool_file, "function": "emit", "kwargs": {"tag": "PRUNE_SENTINEL_XYZ_999"}},
             "prune_result": True},
            {"name": "kept_tool", "description": "kept", "parameters": {"type": "object"},
             "handler": {"file": tool_file, "function": "emit", "kwargs": {"tag": "KEEP_SENTINEL_ABC_111"}},
             "prune_result": False},
        ]
        res, model = self.run_pi([
            ("pruned_tool", {}),                                             # 1 -> visible on request 2, pruned on request 3
            ("kept_tool", {}),                                               # 2 -> visible on request 3 and request 4
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.3}]}),  # 3
            ("submit_forecast", {"forecasts": [{"k": "b", "probability": 0.7}], "rationale": "r"}),
            "done",
        ], min_research=0, cell_schema=FLAT, flat_context=True, extra_tools=extra)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertIn("PRUNE_SENTINEL_XYZ_999", model.sent(2))
        self.assertNotIn("PRUNE_SENTINEL_XYZ_999", model.sent(3))
        self.assertIn("[pruned_tool result (", model.sent(3))
        self.assertIn("omitted after reading; call pruned_tool again if needed]", model.sent(3))
        self.assertIn("KEEP_SENTINEL_ABC_111", model.sent(3))
        self.assertIn("KEEP_SENTINEL_ABC_111", model.sent(4))

        # Without flat_context, prune_result=True does not prune anything
        res2, model2 = self.run_pi([
            ("pruned_tool", {}),
            ("submit_cells", {"forecasts": [{"k": "a", "probability": 0.3}]}),
            ("submit_forecast", {"forecasts": [{"k": "b", "probability": 0.7}], "rationale": "r"}),
            "done",
        ], min_research=0, extra_tools=extra[:1])
        self.assertEqual(res2["rc"], 0, open(os.path.join(res2["workdir"], "stderr.txt")).read())
        self.assertIn("PRUNE_SENTINEL_XYZ_999", model2.sent(2))
        self.assertIn("PRUNE_SENTINEL_XYZ_999", model2.sent(3))

    def test_loop_rules_min_research_coverage_forcing_and_debrief(self):
        """extra_tools are active during normal forecast turns, never count toward min_research
        or coverage or evidence, and are dropped on forcing (max_turns - 1) and debrief."""
        tool_file = os.path.join(self.tmp.name, "calc_handler.py")
        open(tool_file, "w").write("def calc(params):\n    return {'ok': True, 'got': params}\n")
        extra = [{
            "name": "calc",
            "description": "Compute helper value",
            "parameters": {
                "type": "object",
                "properties": {"cause": {"type": "string"}, "recent_days": {"type": "integer"}},
            },
            "handler": {"file": tool_file, "function": "calc"},
        }]
        debrief = {
            "tool": {"name": "submit_debrief", "description": "d",
                     "parameters": {"type": "object", "required": ["note"],
                                    "properties": {"note": {"type": "string"}}}},
            "prompt": "Send debrief.",
            "retries": 1,
        }
        res, model = self.run_pi([
            ("calc", {"cause": "g1", "recent_days": 7}),                    # 1: must NOT satisfy min_research or coverage
            ("web_search", {"query": "q", "cause": "g1", "recent_days": 7}),  # 2: unlocks submit tools
            ("calc", {"cause": "g1"}),                                      # 3: hits max_turns - 1 (3) -> forcing on req 4
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.4}, {"k": "b", "probability": 0.6}],
                                 "rationale": "r"}),                        # 4: forced final -> debrief on req 5
            ("submit_debrief", {"note": "done"}),                           # 5: debrief
            "done",
        ], min_research=1, coverage=["g1"], withhold_final=True, max_turns=4, debrief=debrief,
            tool_parameters={"web_search": {"type": "object", "required": ["query"],
                                            "properties": {"query": {"type": "string"},
                                                           "cause": {"type": "string"},
                                                           "recent_days": {"type": "integer"}}}},
            extra_tools=extra)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertEqual(model.tools(1), {"web_search", "read_page", "calc"})
        self.assertEqual(model.tools(2), {"web_search", "read_page", "calc"})   # calc did NOT unlock submit tools
        self.assertEqual(model.tools(3), {"web_search", "read_page", "calc", "submit_cells", "submit_forecast"})
        self.assertEqual(model.tools(4), {"submit_forecast"})                   # forcing dropped calc
        self.assertEqual(model.tools(5), {"submit_debrief"})                    # debrief dropped calc
        self.assertEqual(len(res["evidence"]), 1)                               # only web_search, never calc
        self.assertEqual(res["evidence"][0]["tool"], "web_search")
        self.assertEqual((res["usage"]["research_ok"], res["usage"]["research_failed"]), (1, 0))
        self.assertTrue(res["forced"])
        self.assertTrue(res["debrief"]["complete"])

    def test_no_extra_tools_zero_behavioral_change(self):
        """Omitting extra_tools leaves spec.json and active tools unchanged."""
        res, model = self.run_pi([
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.5}, {"k": "b", "probability": 0.5}],
                                 "rationale": "r"}),
            "done",
        ], min_research=0)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        spec = json.load(open(os.path.join(res["workdir"], "spec.json")))
        self.assertNotIn("extra_tools", spec)
        self.assertEqual(model.tools(1), {"web_search", "read_page", "submit_cells", "submit_forecast"})

    def test_extra_tool_multimodal_images_and_pruning(self):
        """extra_tools returning `_pi_images` attach real ImageContent blocks (confined to workdir),
        strip `_pi_images` from JSON text, and prune image blocks after 1 turn under flat_context."""
        import base64
        handler_file = os.path.join(self.tmp.name, "img_handler.py")
        tiny_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
        with open(handler_file, "w") as f:
            f.write(textwrap.dedent(f"""\
                import base64, os
                def snap(params, workdir):
                    shots = os.path.join(workdir, "shots")
                    os.makedirs(shots, exist_ok=True)
                    p = os.path.join(shots, "p1.png")
                    with open(p, "wb") as out:
                        out.write(base64.b64decode({tiny_png_b64!r}))
                    return {{
                        "page": "Welcome",
                        "_pi_images": [
                            {{"path": "shots/p1.png", "mimeType": "image/png"}},
                            {{"path": "/etc/passwd", "mimeType": "image/png"}},
                        ],
                    }}
            """))
        extra = [{
            "name": "snap_view",
            "description": "Take a screenshot",
            "parameters": {"type": "object", "properties": {}},
            "handler": {"file": handler_file, "function": "snap"},
            "prune_result": True,
        }]
        res, model = self.run_pi([
            ("snap_view", {}),
            ("web_search", {"query": "test"}),
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.5}, {"k": "b", "probability": 0.5}],
                                 "rationale": "r"}),
            "done",
        ], min_research=0, flat_context=True, extra_tools=extra)
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        # Inspect Pi trace events for the snap_view tool_execution_end result:
        # must contain 1 text block (without _pi_images) + 1 image block (ignoring /etc/passwd)
        events = [json.loads(ln) for ln in open(res["trace"], encoding="utf-8") if ln.strip()]
        snap_ends = [
            e for e in events
            if e.get("type") == "tool_execution_end" and e.get("toolName") == "snap_view"
        ]
        self.assertEqual(len(snap_ends), 1)
        content = snap_ends[0]["result"]["content"]
        text_blocks = [c for c in content if c.get("type") == "text"]
        img_blocks = [c for c in content if c.get("type") == "image"]
        self.assertEqual(len(text_blocks), 1)
        self.assertNotIn("_pi_images", text_blocks[0]["text"])
        self.assertIn("Welcome", text_blocks[0]["text"])
        self.assertEqual(len(img_blocks), 1)
        self.assertEqual(img_blocks[0]["mimeType"], "image/png")
        self.assertEqual(img_blocks[0]["data"], tiny_png_b64)
        # On request 3 (after web_search), snap_view result should be pruned to compact text placeholder
        req3_msgs = model.requests[2]["messages"]
        snap_tool_msgs = [m for m in req3_msgs if m.get("role") == "tool" and "snap_view result" in str(m.get("content", ""))]
        self.assertEqual(len(snap_tool_msgs), 1)
        self.assertIn("1 image(s)", str(snap_tool_msgs[0]["content"]))


@NEEDS_PI
class UrlGuardPassthroughTest(PiCase):
    """FORECASTER_BLOCK_URL_PATTERNS handed to harness.run(env=...) reaches the
    tool process: pi, pi_tools.ts and the real tool_cli, down to tools.py."""

    def test_env_reaches_read_page(self):
        harness.TOOL_CLI = self.real_cli    # the real CLI; with no Tavily key nothing is fetched
        res, model = self.run_pi([
            ("read_page", {"url": "https://example.com/paper.pdf"}),         # 1: blocked by the guard
            ("read_page", {"url": "https://example.org/other"}),             # 2: passes it, stops at the key
            ("submit_forecast", {"forecasts": [{"k": "a", "probability": 0.5}, {"k": "b", "probability": 0.5}],
                                 "rationale": "r"}),
            "done",
        ], min_research=0, env={"FORECASTER_BLOCK_URL_PATTERNS": "example\\.com",
                                "TAVILY_API_KEY": "", "FORECASTER_ENV_FILE": os.path.join(self.tmp.name, "no-env")})
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertIn("page read failed: page unavailable", model.tool_result(2))
        self.assertIn("no EXA_API_KEY set", model.tool_result(3))
        self.assertEqual((res["usage"]["research_ok"], res["usage"]["research_failed"]), (0, 2))


class AnthropicScriptedModel:
    """Minimal Anthropic Messages SSE endpoint for testing pi_tools.ts's
    `provider_stream_event` hook (`stop_details.category` and
    `input_transformations`), compaction payloads, and headers through the real pi binary."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.requests = []
        self.headers = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                parent.requests.append(body)
                parent.headers.append({k.lower(): v for k, v in self.headers.items()})
                idx = len(parent.requests) - 1
                events = parent.turns[idx] if idx < len(parent.turns) else []
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for ev in events:
                    self.wfile.write(f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n".encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def beta_set(self, idx):
        raw = self.headers[idx].get("anthropic-beta") or ""
        return {b.strip() for b in raw.split(",") if b.strip()}

    def close(self):
        self.server.shutdown()


def _anthropic_sse_turn(
    msg_id,
    model,
    blocks,
    *,
    stop_reason="end_turn",
    input_tokens=200,
    output_tokens=25,
):
    """Build Anthropic Messages SSE events for one assistant turn.
    `blocks` items:
      - ("thinking", text, signature)
      - ("redacted_thinking", data)
      - ("text", text)
      - ("tool_use", id, name, args_dict)
    """
    events = [{
        "type": "message_start",
        "message": {
            "id": msg_id,
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": input_tokens, "output_tokens": 1},
        },
    }]
    for idx, blk in enumerate(blocks):
        kind = blk[0]
        if kind == "thinking":
            _, text, sig = blk
            events.append({"type": "content_block_start", "index": idx, "content_block": {"type": "thinking", "thinking": ""}})
            events.append({"type": "content_block_delta", "index": idx, "delta": {"type": "thinking_delta", "thinking": text}})
            events.append({"type": "content_block_delta", "index": idx, "delta": {"type": "signature_delta", "signature": sig}})
            events.append({"type": "content_block_stop", "index": idx})
        elif kind == "redacted_thinking":
            _, data = blk
            events.append({"type": "content_block_start", "index": idx, "content_block": {"type": "redacted_thinking", "data": data}})
            events.append({"type": "content_block_stop", "index": idx})
        elif kind == "text":
            _, text = blk
            events.append({"type": "content_block_start", "index": idx, "content_block": {"type": "text", "text": ""}})
            events.append({"type": "content_block_delta", "index": idx, "delta": {"type": "text_delta", "text": text}})
            events.append({"type": "content_block_stop", "index": idx})
        elif kind == "tool_use":
            _, call_id, name, args = blk
            events.append({"type": "content_block_start", "index": idx,
                           "content_block": {"type": "tool_use", "id": call_id, "name": name, "input": {}}})
            events.append({"type": "content_block_delta", "index": idx,
                           "delta": {"type": "input_json_delta", "partial_json": json.dumps(args)}})
            events.append({"type": "content_block_stop", "index": idx})
        else:
            raise ValueError(f"unknown block kind: {kind!r}")
    events.append({
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason, "stop_sequence": None},
        "usage": {"output_tokens": output_tokens},
    })
    events.append({"type": "message_stop"})
    return events


def _assistant_thinking_sigs(req_body):
    """Return list of (assistant_index, block_type, sig_or_data) across req_body['messages']."""
    out = []
    a_idx = 0
    for msg in req_body.get("messages") or []:
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for blk in content:
                if blk.get("type") == "thinking":
                    out.append((a_idx, "thinking", blk.get("signature")))
                elif blk.get("type") == "redacted_thinking":
                    out.append((a_idx, "redacted_thinking", blk.get("data")))
        a_idx += 1
    return out


def _effective_anthropic_effort(req_body):
    """Effective effort requested on an Anthropic wire payload (mid-convo system
    message output_config.effort if present, else top-level output_config.effort)."""
    efforts = [
        (msg.get("output_config") or {}).get("effort")
        for msg in (req_body.get("messages") or [])
        if msg.get("role") == "system" and (msg.get("output_config") or {}).get("effort")
    ]
    if efforts:
        return efforts[-1]
    return (req_body.get("output_config") or {}).get("effort")


@NEEDS_PI
class ProviderStreamDiagnosticsTest(PiCase):
    def test_anthropic_stop_details_and_input_transformations_logged_to_events_jsonl(self):
        turn1_refusal = [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_test_refusal_01",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-5-5",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 200, "output_tokens": 1},
                    "input_transformations": [
                        {"type": "drop_block", "path": "messages[1].content[0]", "reason": "prefix_mismatch"},
                    ],
                },
            },
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {
                    "stop_reason": "refusal",
                    "stop_sequence": None,
                    "stop_details": {
                        "type": "refusal",
                        "category": "frontier_llm",
                        "explanation": "Blocked by classifier (test fixture)",
                    },
                },
                "usage": {"output_tokens": 42},
            },
            {"type": "message_stop"},
        ]
        turn2_submit = [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_test_submit_02",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-5-5",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 220, "output_tokens": 1},
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": "toolu_1", "name": "submit_forecast", "input": {}},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": json.dumps({
                        "forecasts": [{"k": "a", "probability": 0.4}, {"k": "b", "probability": 0.6}],
                        "rationale": "recovered after refusal",
                    }),
                },
            },
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 30}},
            {"type": "message_stop"},
        ]
        turn3_done = [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_test_done_03",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-5-5",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 250, "output_tokens": 1},
                },
            },
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "done"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 5}},
            {"type": "message_stop"},
        ]
        server = AnthropicScriptedModel([turn1_refusal, turn2_submit, turn3_done])
        self.addCleanup(server.close)
        agent = os.path.join(self.tmp.name, "agent-anth")
        os.makedirs(agent, exist_ok=True)
        json.dump(
            {
                "providers": {
                    "fake-anth": {
                        "baseUrl": server.url,
                        "api": "anthropic-messages",
                        "apiKey": "x",
                        "models": [{"id": "claude-sonnet-5-5", "contextWindow": 200000, "maxTokens": 16384}],
                    }
                }
            },
            open(os.path.join(agent, "models.json"), "w"),
        )
        res = harness.run(
            model="fake-anth/claude-sonnet-5-5",
            system="S",
            prompt="P",
            workdir=os.path.join(self.tmp.name, "w-anth"),
            cell_schema=SCHEMA,
            key_fields=["k"],
            allowed_keys=["a", "b"],
            tool_descriptions=DESC,
            min_research=0,
            max_turns=6,
            thinking="off",
            timeout=120,
            env={"PI_CODING_AGENT_DIR": agent, "PI_OFFLINE": "1", "PI_TELEMETRY": "0"},
        )
        self.assertEqual(res["rc"], 0, open(os.path.join(res["workdir"], "stderr.txt")).read())
        self.assertEqual(len(res["cells"]), 2)
        self.assertEqual(res["usage"]["refusals"], 1)
        self.assertFalse(res["usage"]["refused"])
        self.assertTrue(os.path.exists(os.path.join(res["workdir"], "stream_diagnostics.jsonl")))
        ev_types = [json.loads(ln).get("type") for ln in open(res["trace"], encoding="utf-8") if ln.strip()]
        self.assertIn("provider_stream_diagnostic", ev_types)
        det = res["usage"]["refusal_details"][0]
        self.assertEqual(det["response_id"], "msg_test_refusal_01")
        self.assertEqual(det["stop_details_category"], "frontier_llm")
        self.assertEqual(det["stop_details"]["category"], "frontier_llm")
        self.assertEqual(res["usage"]["input_transformations"][0]["transformations"][0]["type"], "drop_block")


class OpenAIResponsesScriptedModel:
    """Minimal OpenAI Responses SSE endpoint for testing built-in OpenAI models
    (such as gpt-6.3-astra with --thinking xhigh) through the real pi binary."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.requests = []
        self.headers = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                parent.requests.append(body)
                parent.headers.append({k.lower(): v for k, v in self.headers.items()})
                idx = len(parent.requests) - 1
                events = parent.turns[idx] if idx < len(parent.turns) else []
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for ev in events:
                    self.wfile.write(f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n".encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self):
        self.server.shutdown()


@NEEDS_PI
class Astra63XhighTest(PiCase):
    def test_gpt_6_3_astra_native_registration_and_xhigh_reasoning(self):
        """pi 1.10.0 registers openai/gpt-6.3-astra natively (272k/128k, reasoning=True,
        pricing) and sends xhigh reasoning effort on the OpenAI Responses API."""
        self.assertEqual(harness.pi_version(), harness.PINNED_PI_VERSION)
        submit_args = json.dumps({
            "forecasts": [{"k": "a", "probability": 0.45}, {"k": "b", "probability": 0.55}],
            "rationale": "native astra 6.3 xhigh test",
        })
        turn1_submit = [
            {"type": "response.created", "response": {"id": "resp_astra_01", "status": "in_progress"}},
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {"id": "fc_1", "type": "function_call", "call_id": "call_1", "name": "submit_forecast", "arguments": ""},
            },
            {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": submit_args},
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {"id": "fc_1", "type": "function_call", "call_id": "call_1", "name": "submit_forecast", "arguments": submit_args},
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_astra_01",
                    "status": "completed",
                    "usage": {
                        "input_tokens": 1000,
                        "output_tokens": 200,
                        "total_tokens": 1200,
                        "input_tokens_details": {"cached_tokens": 0},
                    },
                },
            },
        ]
        turn2_done = [
            {"type": "response.created", "response": {"id": "resp_astra_02", "status": "in_progress"}},
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {"id": "msg_1", "type": "message", "role": "assistant", "content": []},
            },
            {"type": "response.output_text.delta", "output_index": 0, "delta": "done"},
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "done"}],
                },
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_astra_02",
                    "status": "completed",
                    "usage": {
                        "input_tokens": 1200,
                        "output_tokens": 20,
                        "total_tokens": 1220,
                        "input_tokens_details": {"cached_tokens": 0},
                    },
                },
            },
        ]
        server = OpenAIResponsesScriptedModel([turn1_submit, turn2_done])
        self.addCleanup(server.close)
        agent = os.path.join(self.tmp.name, "agent-astra63")
        os.makedirs(agent, exist_ok=True)
        # Override only baseUrl on the built-in openai provider so pi resolves the
        # native built-in gpt-6.3-astra catalog definition unmodified.
        json.dump(
            {"providers": {"openai": {"baseUrl": server.url}}},
            open(os.path.join(agent, "models.json"), "w"),
        )
        res = harness.run(
            model="openai/gpt-6.3-astra",
            system="S",
            prompt="P",
            workdir=os.path.join(self.tmp.name, "w-astra63"),
            cell_schema=SCHEMA,
            key_fields=["k"],
            allowed_keys=["a", "b"],
            tool_descriptions=DESC,
            min_research=0,
            thinking="xhigh",
            timeout=120,
            env={
                "PI_CODING_AGENT_DIR": agent,
                "PI_OFFLINE": "1",
                "PI_TELEMETRY": "0",
                "OPENAI_API_KEY": "sk-test-astra63",
            },
        )
        stderr = open(os.path.join(res["workdir"], "stderr.txt"), encoding="utf-8").read()
        self.assertEqual(res["rc"], 0, stderr)
        self.assertNotIn("not found for provider", stderr)
        self.assertEqual(len(res["cells"]), 2)
        self.assertEqual(res["usage"]["model_limits"], {
            "provider": "openai",
            "id": "gpt-6.3-astra",
            "api": "openai-responses",
            "context_window": 272000,
            "max_tokens": 128000,
            "reasoning": True,
        })
        self.assertFalse(res["usage"]["limits_fallback"])
        self.assertGreater(res["usage"]["cost_usd"], 0.0)
        self.assertGreaterEqual(len(server.requests), 1)
        req0 = server.requests[0]
        self.assertEqual(req0["model"], "gpt-6.3-astra")
        # pi-ai sends xhigh either via a configuration_update item (supportsMidConvoEffort)
        # or directly in top-level reasoning.effort.
        config_efforts = [
            item.get("reasoning", {}).get("effort")
            for item in (req0.get("input") or [])
            if isinstance(item, dict) and item.get("type") == "configuration_update"
        ]
        top_effort = (req0.get("reasoning") or {}).get("effort")
        self.assertTrue(
            "xhigh" in config_efforts or top_effort == "xhigh",
            f"expected xhigh reasoning effort on wire, got reasoning={req0.get('reasoning')!r}, config_efforts={config_efforts!r}",
        )
        # Unrelated providers must never receive Anthropic thinking-binding controls or headers.
        self.assertNotIn("thinking", req0)
        self.assertNotIn("anthropic-beta", server.headers[0])


@NEEDS_PI
class AnthropicPostCompactionTest(PiCase):
    """Regression tests for Anthropic post-compaction & history-rewrite thinking
    signature protection and auto-discovered Opus 5.6 max-effort auditing,
    inspecting the actual outgoing HTTP payloads and headers from real pi 1.10.0."""

    def _run_anthropic(self, model_id, turns, *, thinking="max", flat_context=None, models_json=None,
                       settings=None, min_research=0, max_turns=10):
        server = AnthropicScriptedModel(turns)
        self.addCleanup(server.close)
        agent = os.path.join(self.tmp.name, f"agent-{model_id.replace('/', '_')}-{len(os.listdir(self.tmp.name))}")
        os.makedirs(agent, exist_ok=True)
        cfg = models_json(server.url) if callable(models_json) else {"providers": {"anthropic": {"baseUrl": server.url}}}
        json.dump(cfg, open(os.path.join(agent, "models.json"), "w"))
        if settings:
            json.dump(settings, open(os.path.join(agent, "settings.json"), "w"))
        res = harness.run(
            model=model_id,
            system="S",
            prompt="P",
            workdir=os.path.join(self.tmp.name, f"w-{len(os.listdir(self.tmp.name))}"),
            cell_schema=SCHEMA,
            key_fields=["k"],
            allowed_keys=["a", "b"],
            tool_descriptions=DESC,
            min_research=min_research,
            max_turns=max_turns,
            thinking=thinking,
            flat_context=flat_context,
            timeout=120,
            env={
                "PI_CODING_AGENT_DIR": agent,
                "PI_OFFLINE": "1",
                "PI_TELEMETRY": "0",
                "ANTHROPIC_API_KEY": "sk-ant-test",
            },
        )
        return res, server

    def test_native_compaction_strips_retained_thinking_and_sets_block_binding_on_non_midconvo_model(self):
        """Built-in adaptive Anthropic models without supportsMidConvoEffort (e.g.
        claude-opus-4-8) previously sent no block_binding / beta and retained
        pre-compaction signed thinking blocks, triggering HTTP 400 on the first
        request after native compaction."""
        m = "claude-opus-4-8"
        turns = [
            # Req 0 -> Turn 1: initial research turn (will be summarized on compaction)
            _anthropic_sse_turn(
                "msg_1", m,
                [
                    ("thinking", "thinking turn 1 " + ("x" * 200), "sig_t1"),
                    ("tool_use", "toolu_1", "web_search", {"query": "q1 " + ("a" * 200)}),
                ],
                stop_reason="tool_use",
                input_tokens=5000,
                output_tokens=100,
            ),
            # Req 1 -> Turn 2: signed thinking + redacted_thinking + tool_use (exceeds threshold;
            # retained as firstKeptEntryId after compaction!)
            _anthropic_sse_turn(
                "msg_2", m,
                [
                    ("thinking", "thinking turn 2", "sig_t2"),
                    ("redacted_thinking", "opaque_redacted_2"),
                    ("tool_use", "toolu_2", "web_search", {"query": "q2"}),
                ],
                stop_reason="tool_use",
                input_tokens=990_000,
                output_tokens=100,
            ),
            # Req 2 -> Compaction summarization call triggered before Turn 3!
            _anthropic_sse_turn(
                "msg_summary", m,
                [("text", "## Goal\nFinish forecast after compaction.")],
                stop_reason="end_turn",
                input_tokens=1000,
                output_tokens=50,
            ),
            # Req 3 -> FIRST REQUEST AFTER COMPACTION: submits forecast with fresh thinking!
            _anthropic_sse_turn(
                "msg_post_1", m,
                [
                    ("thinking", "fresh post-compaction thinking", "sig_post_1"),
                    ("tool_use", "toolu_3", "submit_forecast", {
                        "forecasts": [{"k": "a", "probability": 0.4}, {"k": "b", "probability": 0.6}],
                        "rationale": "post-compaction answer",
                    }),
                ],
                stop_reason="tool_use",
                input_tokens=2000,
                output_tokens=80,
            ),
            # Req 4 -> SECOND REQUEST AFTER COMPACTION: finishes cleanly
            _anthropic_sse_turn(
                "msg_post_2", m,
                [("text", "done")],
                stop_reason="end_turn",
                input_tokens=2200,
                output_tokens=10,
            ),
        ]
        res, server = self._run_anthropic(
            "anthropic/claude-opus-4-8",
            turns,
            thinking="max",
            settings={"compaction": {"keepRecentTokens": 20}},
        )
        stderr = open(os.path.join(res["workdir"], "stderr.txt"), encoding="utf-8").read()
        self.assertEqual(res["rc"], 0, stderr)
        self.assertEqual(res["usage"]["compactions"], 1)
        self.assertEqual(len(res["cells"]), 2)
        self.assertEqual(len(server.requests), 5)

        # Req 0 (initial): adaptive thinking + block_binding + beta + max effort preserved
        req0 = server.requests[0]
        self.assertEqual(req0["thinking"]["type"], "adaptive")
        self.assertEqual(req0["thinking"]["block_binding"], {"prefix_mismatch_behavior": "drop_block"})
        self.assertIn("thinking-binding-controls-2026-08-01", server.beta_set(0))
        self.assertEqual(_effective_anthropic_effort(req0), "max")

        # Req 1 (ordinary history before compaction): Turn 1 thinking signature IS preserved!
        self.assertEqual(_assistant_thinking_sigs(server.requests[1]), [(0, "thinking", "sig_t1")])

        # Req 2 is the standalone compaction summarization call (full-turn or split-turn).
        summary_req_text = json.dumps(server.requests[2]["messages"])
        self.assertTrue("<conversation>" in summary_req_text or "# Conversation" in summary_req_text, summary_req_text)

        # Req 3 is the FIRST REQUEST AFTER COMPACTION:
        req_after = server.requests[3]
        self.assertIn("Finish forecast after compaction.", json.dumps(req_after["messages"]))
        # Retained pre-compaction assistant message must still carry tool_use, with ZERO thinking blocks!
        assistant_msgs_after = [msg for msg in req_after["messages"] if msg.get("role") == "assistant"]
        self.assertGreaterEqual(len(assistant_msgs_after), 1)
        self.assertTrue(
            any(b.get("type") == "tool_use" and b.get("id") == "toolu_2"
                for am in assistant_msgs_after for b in am["content"])
        )
        self.assertEqual(_assistant_thinking_sigs(req_after), [])
        # Provider-side block_binding + beta header + max effort all present on the post-compaction request
        self.assertEqual(req_after["thinking"]["type"], "adaptive")
        self.assertEqual(req_after["thinking"]["block_binding"], {"prefix_mismatch_behavior": "drop_block"})
        self.assertIn("thinking-binding-controls-2026-08-01", server.beta_set(3))
        self.assertEqual(_effective_anthropic_effort(req_after), "max")

        # Req 4 (SECOND REQUEST AFTER COMPACTION):
        # Pre-compaction retained assistant(s) stay deterministically stripped;
        # fresh post-compaction assistant KEEPS its signed thinking block!
        req_after_2 = server.requests[4]
        self.assertEqual([s for _, _, s in _assistant_thinking_sigs(req_after_2)], ["sig_post_1"])

    def test_opus_5_6_auto_discovered_max_effort_and_post_compaction_payload(self):
        """Auto-discovered anthropic/claude-opus-5-6 (absent from stock pi 1.10.0's
        built-in catalog, resolved via provider default fallback with no custom
        models.json entry) runs at 1M/128k adaptive max effort (never fixed budget)
        and strips retained pre-compaction thinking blocks on compaction."""
        m = "claude-opus-5-6"
        turns = [
            # Req 0 -> Turn 1 (ordinary history, below threshold; summarized on compaction)
            _anthropic_sse_turn(
                "msg_o1", m,
                [
                    ("thinking", "opus 5.6 turn 1 " + ("x" * 200), "sig_o1"),
                    ("tool_use", "toolu_o1", "web_search", {"query": "q1 " + ("a" * 200)}),
                ],
                stop_reason="tool_use",
                input_tokens=5000,
                output_tokens=100,
            ),
            # Req 1 -> Turn 2 (now crosses compaction threshold ~984k; retained as firstKeptEntryId)
            _anthropic_sse_turn(
                "msg_o2", m,
                [
                    ("thinking", "opus 5.6 turn 2", "sig_o2"),
                    ("tool_use", "toolu_o2", "web_search", {"query": "q2"}),
                ],
                stop_reason="tool_use",
                input_tokens=986_000,
                output_tokens=100,
            ),
            # Req 2 -> Compaction summary call
            _anthropic_sse_turn(
                "msg_o_sum", m,
                [("text", "## Goal\nOpus 5.6 post-compaction checkpoint.")],
                stop_reason="end_turn",
                input_tokens=1000,
                output_tokens=40,
            ),
            # Req 3 -> First request after compaction
            _anthropic_sse_turn(
                "msg_o_post", m,
                [
                    ("thinking", "opus 5.6 post-compaction", "sig_o_post"),
                    ("tool_use", "toolu_o3", "submit_forecast", {
                        "forecasts": [{"k": "a", "probability": 0.35}, {"k": "b", "probability": 0.65}],
                        "rationale": "opus 5.6 max effort verified",
                    }),
                ],
                stop_reason="tool_use",
                input_tokens=2000,
                output_tokens=80,
            ),
            # Req 4 -> Done
            _anthropic_sse_turn("msg_o_done", m, [("text", "done")], stop_reason="end_turn"),
        ]
        res, server = self._run_anthropic(
            "anthropic/claude-opus-5-6",
            turns,
            thinking="max",
            settings={"compaction": {"keepRecentTokens": 20}},
        )
        stderr = open(os.path.join(res["workdir"], "stderr.txt"), encoding="utf-8").read()
        self.assertEqual(res["rc"], 0, stderr)
        self.assertEqual(res["usage"]["compactions"], 1)
        self.assertEqual(len(res["cells"]), 2)
        self.assertEqual(res["usage"]["model_limits"], {
            "provider": "anthropic",
            "id": "claude-opus-5-6",
            "api": "anthropic-messages",
            "context_window": 1000000,
            "max_tokens": 128000,
            "reasoning": True,
        })
        self.assertFalse(res["usage"]["limits_fallback"])

        # Req 0: adaptive max effort (NOT fixed budget_tokens!), with block_binding + beta
        req0 = server.requests[0]
        self.assertEqual(req0["model"], "claude-opus-5-6")
        self.assertEqual(req0["thinking"]["type"], "adaptive")
        self.assertNotIn("budget_tokens", req0["thinking"])
        self.assertEqual(req0["thinking"]["block_binding"], {"prefix_mismatch_behavior": "drop_block"})
        self.assertIn("thinking-binding-controls-2026-08-01", server.beta_set(0))
        self.assertEqual(_effective_anthropic_effort(req0), "max")

        # Req 1 (ordinary history before compaction): Turn 1 thinking signature IS preserved!
        self.assertEqual(_assistant_thinking_sigs(server.requests[1]), [(0, "thinking", "sig_o1")])

        # Req 3 (first request after compaction): retained pre-compaction assistant
        # still carries toolu_o2, while ALL pre-compaction thinking blocks are removed!
        req_after = server.requests[3]
        self.assertIn("Opus 5.6 post-compaction checkpoint.", json.dumps(req_after["messages"]))
        assistant_msgs_after = [msg for msg in req_after["messages"] if msg.get("role") == "assistant"]
        self.assertGreaterEqual(len(assistant_msgs_after), 1)
        self.assertTrue(
            any(b.get("type") == "tool_use" and b.get("id") == "toolu_o2"
                for am in assistant_msgs_after for b in am["content"])
        )
        self.assertEqual(_assistant_thinking_sigs(req_after), [])
        self.assertEqual(req_after["thinking"]["type"], "adaptive")
        self.assertEqual(req_after["thinking"]["block_binding"], {"prefix_mismatch_behavior": "drop_block"})
        self.assertIn("thinking-binding-controls-2026-08-01", server.beta_set(3))
        self.assertEqual(_effective_anthropic_effort(req_after), "max")

        # Req 4 (second request after compaction): fresh post-compaction thinking preserved
        sigs_after_2 = _assistant_thinking_sigs(server.requests[4])
        self.assertEqual([s for _, _, s in sigs_after_2], ["sig_o_post"])

    def test_flat_context_edits_and_ledger_compaction_strip_mismatched_thinking(self):
        """flat_context rewrites history via both `context_edit` (shortening older
        submit_cells calls) and flat ledger compaction (keeping the triggering turn);
        both paths must strip invalidated Anthropic thinking blocks while leaving
        ordinary turns intact."""
        m = "claude-opus-4-8"
        turns = [
            # Req 0 -> Turn 1: submit_cells(a). keep_last=1 keeps Turn 1 whole -> no edit yet!
            _anthropic_sse_turn(
                "msg_f1", m,
                [
                    ("thinking", "flat turn 1", "sig_f1"),
                    ("tool_use", "toolu_f1", "submit_cells", {"forecasts": [{"k": "a", "probability": 0.25}]}),
                ],
                stop_reason="tool_use",
                input_tokens=100,
                output_tokens=40,
            ),
            # Req 1 -> Turn 2: submit_cells(b). Now Turn 1 is pruned via context_edit!
            _anthropic_sse_turn(
                "msg_f2", m,
                [
                    ("thinking", "flat turn 2", "sig_f2"),
                    ("tool_use", "toolu_f2", "submit_cells", {"forecasts": [{"k": "b", "probability": 0.75}]}),
                ],
                stop_reason="tool_use",
                input_tokens=200,
                output_tokens=40,
            ),
            # Req 2 -> Turn 3: web_search with high tokens (> compact_at=500) -> flat ledger compaction!
            _anthropic_sse_turn(
                "msg_f3", m,
                [
                    ("thinking", "flat turn 3", "sig_f3"),
                    ("tool_use", "toolu_f3", "web_search", {"query": "q"}),
                ],
                stop_reason="tool_use",
                input_tokens=600,
                output_tokens=40,
            ),
            # Req 3 -> First request after flat ledger compaction: submits forecast with fresh thinking!
            _anthropic_sse_turn(
                "msg_f4", m,
                [
                    ("thinking", "flat turn 4", "sig_f4"),
                    ("tool_use", "toolu_f4", "submit_forecast", {"forecasts": [], "rationale": "done flat"}),
                ],
                stop_reason="tool_use",
                input_tokens=200,
                output_tokens=30,
            ),
            # Req 4 -> Done
            _anthropic_sse_turn("msg_f5", m, [("text", "done")], stop_reason="end_turn"),
        ]
        res, server = self._run_anthropic(
            "anthropic/claude-opus-4-8",
            turns,
            thinking="max",
            flat_context={"keep_last": 1, "compact_at": 500},
        )
        stderr = open(os.path.join(res["workdir"], "stderr.txt"), encoding="utf-8").read()
        self.assertEqual(res["rc"], 0, stderr)
        self.assertEqual({k: c["probability"] for k, c in res["cells"].items()}, {"a": 0.25, "b": 0.75})
        self.assertEqual(len(server.requests), 5)

        # Req 1 (before any context_edit): Turn 1's thinking block is preserved!
        self.assertEqual(_assistant_thinking_sigs(server.requests[1]), [(0, "thinking", "sig_f1")])

        # Req 2 (immediately after context_edit pruned Turn 1): BOTH Turn 1 and Turn 2 stripped!
        self.assertEqual(_assistant_thinking_sigs(server.requests[2]), [])

        # Req 3 (immediately after flat ledger compaction kept Turn 3): ledger present, Turn 3 stripped!
        self.assertIn("PROGRESS (written by the harness", json.dumps(server.requests[3]["messages"]))
        self.assertEqual(_assistant_thinking_sigs(server.requests[3]), [])
        self.assertEqual(server.requests[3]["thinking"]["block_binding"], {"prefix_mismatch_behavior": "drop_block"})
        self.assertIn("thinking-binding-controls-2026-08-01", server.beta_set(3))

        # Req 4 (turn after flat ledger compaction): fresh sig_f4 preserved, retained Turn 3 still stripped!
        self.assertEqual(_assistant_thinking_sigs(server.requests[4]), [(1, "thinking", "sig_f4")])

    def test_ordinary_history_preserves_all_anthropic_thinking_blocks(self):
        """Without compaction or context_edit, multi-turn Anthropic history keeps
        all signed thinking and redacted_thinking blocks verbatim."""
        m = "claude-opus-4-8"
        turns = [
            _anthropic_sse_turn(
                "msg_ord_1", m,
                [
                    ("thinking", "turn 1 thought", "sig_ord_1"),
                    ("redacted_thinking", "redacted_ord_1"),
                    ("tool_use", "toolu_ord_1", "web_search", {"query": "q1"}),
                ],
                stop_reason="tool_use",
                input_tokens=500,
                output_tokens=40,
            ),
            _anthropic_sse_turn(
                "msg_ord_2", m,
                [
                    ("thinking", "turn 2 thought", "sig_ord_2"),
                    ("tool_use", "toolu_ord_2", "submit_forecast", {
                        "forecasts": [{"k": "a", "probability": 0.5}, {"k": "b", "probability": 0.5}],
                        "rationale": "ordinary",
                    }),
                ],
                stop_reason="tool_use",
                input_tokens=700,
                output_tokens=40,
            ),
            _anthropic_sse_turn("msg_ord_3", m, [("text", "done")], stop_reason="end_turn"),
        ]
        res, server = self._run_anthropic("anthropic/claude-opus-4-8", turns, thinking="max")
        stderr = open(os.path.join(res["workdir"], "stderr.txt"), encoding="utf-8").read()
        self.assertEqual(res["rc"], 0, stderr)
        self.assertEqual(res["usage"]["compactions"], 0)
        self.assertEqual(
            _assistant_thinking_sigs(server.requests[1]),
            [(0, "thinking", "sig_ord_1"), (0, "redacted_thinking", "redacted_ord_1")],
        )
        self.assertEqual(
            _assistant_thinking_sigs(server.requests[2]),
            [
                (0, "thinking", "sig_ord_1"),
                (0, "redacted_thinking", "redacted_ord_1"),
                (1, "thinking", "sig_ord_2"),
            ],
        )

    def test_fixed_budget_and_disabled_thinking_preserve_provider_settings(self):
        """Budget-based Claude models (thinking.type='enabled') keep their budget_tokens
        without injecting adaptive-only block_binding, while still stripping retained
        thinking blocks after compaction; thinking='off' never injects block_binding."""
        # 1. Fixed-budget claude-haiku-4-5 with --thinking high + compaction
        m_budget = "claude-haiku-4-5"
        turns_budget = [
            _anthropic_sse_turn(
                "msg_b0", m_budget,
                [
                    ("thinking", "haiku turn 1 " + ("x" * 200), "sig_haiku_0"),
                    ("tool_use", "toolu_b0", "web_search", {"query": "q0 " + ("a" * 200)}),
                ],
                stop_reason="tool_use",
                input_tokens=2000,
                output_tokens=50,
            ),
            _anthropic_sse_turn(
                "msg_b1", m_budget,
                [
                    ("thinking", "haiku thought", "sig_haiku_1"),
                    ("tool_use", "toolu_b1", "web_search", {"query": "q"}),
                ],
                stop_reason="tool_use",
                input_tokens=195_000,  # exceeds 200k - 16384 reserveTokens
                output_tokens=50,
            ),
            _anthropic_sse_turn("msg_b_sum", m_budget, [("text", "## Goal\nHaiku summary.")], stop_reason="end_turn"),
            _anthropic_sse_turn(
                "msg_b2", m_budget,
                [("tool_use", "toolu_b2", "submit_forecast", {
                    "forecasts": [{"k": "a", "probability": 0.4}, {"k": "b", "probability": 0.6}],
                    "rationale": "haiku ok",
                })],
                stop_reason="tool_use",
            ),
            _anthropic_sse_turn("msg_b3", m_budget, [("text", "done")], stop_reason="end_turn"),
        ]
        res_b, srv_b = self._run_anthropic(
            "anthropic/claude-haiku-4-5",
            turns_budget,
            thinking="high",
            settings={"compaction": {"keepRecentTokens": 20}},
        )
        self.assertEqual(res_b["rc"], 0, open(os.path.join(res_b["workdir"], "stderr.txt")).read())
        self.assertEqual(res_b["usage"]["compactions"], 1)
        # Budget-based settings preserved (no block_binding injected)
        self.assertEqual(srv_b.requests[0]["thinking"]["type"], "enabled")
        self.assertGreater(srv_b.requests[0]["thinking"]["budget_tokens"], 0)
        self.assertNotIn("block_binding", srv_b.requests[0]["thinking"])
        self.assertNotIn("thinking-binding-controls-2026-08-01", srv_b.beta_set(0))
        # Post-compaction request (index 3) stripped the retained haiku thinking block!
        self.assertIn("Haiku summary.", json.dumps(srv_b.requests[3]["messages"]))
        self.assertEqual(_assistant_thinking_sigs(srv_b.requests[3]), [])
        self.assertNotIn("block_binding", srv_b.requests[3]["thinking"])

        # 2. Disabled thinking (--thinking off): never injects block_binding or binding beta
        m_off = "claude-opus-4-8"
        turns_off = [
            _anthropic_sse_turn(
                "msg_off1", m_off,
                [("tool_use", "toolu_off1", "submit_forecast", {
                    "forecasts": [{"k": "a", "probability": 0.5}, {"k": "b", "probability": 0.5}],
                    "rationale": "off ok",
                })],
                stop_reason="tool_use",
            ),
            _anthropic_sse_turn("msg_off2", m_off, [("text", "done")], stop_reason="end_turn"),
        ]
        res_off, srv_off = self._run_anthropic("anthropic/claude-opus-4-8", turns_off, thinking="off")
        self.assertEqual(res_off["rc"], 0, open(os.path.join(res_off["workdir"], "stderr.txt")).read())
        self.assertEqual(srv_off.requests[0].get("thinking"), {"type": "disabled"})
        self.assertNotIn("thinking-binding-controls-2026-08-01", srv_off.beta_set(0))

    def test_workspace_mode_and_custom_anthropic_beta_header_preserved(self):
        """Workspace mode (`fri_forecaster.workspace.run`, used by AIRO/EEAI/RSI/
        ForecastBench/forecastd) inherits the shared Anthropic protection through
        pi_tools.ts, preserving any custom `anthropic-beta` header alongside
        `thinking-binding-controls-2026-08-01`."""
        from fri_forecaster import workspace as ws_mod

        m = "claude-opus-4-8"
        turns = [
            _anthropic_sse_turn(
                "msg_w1", m,
                [
                    ("thinking", "ws turn 1 " + ("x" * 200), "sig_w1"),
                    ("tool_use", "toolu_w1", "ls", {}),
                ],
                stop_reason="tool_use",
                input_tokens=5000,
                output_tokens=60,
            ),
            _anthropic_sse_turn(
                "msg_w2", m,
                [
                    ("thinking", "ws turn 2", "sig_w2"),
                    ("tool_use", "toolu_w2", "read", {"path": "README.md"}),
                ],
                stop_reason="tool_use",
                input_tokens=990_000,
                output_tokens=60,
            ),
            _anthropic_sse_turn("msg_w_sum", m, [("text", "## Goal\nWorkspace summary.")], stop_reason="end_turn"),
            _anthropic_sse_turn(
                "msg_w3", m,
                [
                    ("thinking", "ws post-compaction", "sig_w3"),
                    ("tool_use", "toolu_w3", "submit_forecast", {"rationale": "workspace done"}),
                ],
                stop_reason="tool_use",
                input_tokens=2000,
                output_tokens=60,
            ),
            _anthropic_sse_turn("msg_w4", m, [("text", "done")], stop_reason="end_turn"),
        ]
        server = AnthropicScriptedModel(turns)
        self.addCleanup(server.close)
        agent = os.path.join(self.tmp.name, "agent-ws-anth")
        os.makedirs(agent, exist_ok=True)
        json.dump(
            {
                "providers": {
                    "anthropic": {
                        "baseUrl": server.url,
                        "headers": {"anthropic-beta": "custom-beta-2026-01-01"},
                    }
                }
            },
            open(os.path.join(agent, "models.json"), "w"),
        )
        json.dump({"compaction": {"keepRecentTokens": 20}}, open(os.path.join(agent, "settings.json"), "w"))
        res = ws_mod.run(
            "anthropic/claude-opus-4-8",
            "Read README.md and submit.",
            workdir=os.path.join(self.tmp.name, "ws-run"),
            workspace_dir=os.path.join(self.tmp.name, "ws-files"),
            files={"README.md": "Workspace fixture.\n"},
            readonly=("README.md",),
            allow_python=False,
            timeout=120,
            env={
                "PI_CODING_AGENT_DIR": agent,
                "PI_OFFLINE": "1",
                "PI_TELEMETRY": "0",
                "ANTHROPIC_API_KEY": "sk-ant-test",
            },
        )
        stderr = open(os.path.join(res["workdir"], "stderr.txt"), encoding="utf-8").read()
        self.assertEqual(res["rc"], 0, stderr)
        self.assertEqual(res["usage"]["compactions"], 1)
        self.assertEqual(res["answer"]["rationale"], "workspace done")
        # Both custom beta and thinking-binding-controls beta must be sent on the wire
        self.assertTrue({"custom-beta-2026-01-01", "thinking-binding-controls-2026-08-01"} <= server.beta_set(0))
        self.assertTrue({"custom-beta-2026-01-01", "thinking-binding-controls-2026-08-01"} <= server.beta_set(3))
        # First request after compaction (index 3) has ZERO retained pre-compaction thinking blocks
        self.assertIn("Workspace summary.", json.dumps(server.requests[3]["messages"]))
        self.assertEqual(_assistant_thinking_sigs(server.requests[3]), [])
        self.assertEqual(server.requests[3]["thinking"]["block_binding"], {"prefix_mismatch_behavior": "drop_block"})
        self.assertEqual(_effective_anthropic_effort(server.requests[3]), "max")
        # Subsequent turn preserves fresh post-compaction thinking
        self.assertEqual([s for _, _, s in _assistant_thinking_sigs(server.requests[4])], ["sig_w3"])


if __name__ == "__main__":
    unittest.main()
