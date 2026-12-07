"""code/audit_self_lookup.py: which calls were shown or read LEAP's or AIRO's
own published answers, counted from the evidence the run logs keep."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from redlines import experiments  # noqa: E402

spec = importlib.util.spec_from_file_location("audit_self_lookup", REPO / "code" / "audit_self_lookup.py")
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)

GUARD = experiments.load("airo")["conditions"]["none"]["url_block_patterns"]
LEAP = "https://leap.forecastingresearch.org/reports/wave12"
PAPER = "https://forecastingresearch.org/pdf/airo-working-paper.pdf"
XPT = "https://forecastingresearch.org/research/near-term-xpt-accuracy"
NEWS = "https://example.org/news/experts-on-ai-risk"


def search(*results):
    return {"tool": "web_search", "args": {"query": "q"},
            "result": {"results": [{"title": t, "url": u, "content": c} for u, t, c in results]}}


def read(url, text="page text", error=None):
    return {"tool": "read_page", "args": {"url": url},
            "result": {"url": url, "text": "", "error": error} if error else {"url": url, "text": text}}


def row(call, model, condition, evidence, guard=None, question="q1"):
    return {"call_id": call, "label": model, "condition": condition, "question_id": question,
            "evidence": evidence, **({"url_block_patterns": guard} if guard else {})}


class TestAudit(unittest.TestCase):
    def run_audit(self, rows, patterns=GUARD):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "2026-12-04T1200Z.jsonl"
            path.write_text("".join(json.dumps(r) + "\n" for r in rows))
            return audit.audit([path], patterns)[0]

    def test_counts_calls_not_rows_by_model_and_condition(self):
        rows = [
            # One call, two rows (a call's evidence repeats on each): shown and read.
            row("a", "Fable", "none", [search((LEAP, "LEAP Wave 12", "x")), read(LEAP)]),
            row("a", "Fable", "none", [search((LEAP, "LEAP Wave 12", "x")), read(LEAP)], question="q2"),
            # Shown only; a read that failed is `refused`, not `read`.
            row("b", "Fable", "recent", [search((PAPER, "AIRO", "x")), read(PAPER, error="page read failed: x")]),
            # FRI's other research is not a self-lookup; a third party quoting LEAP is `quoted`.
            row("c", "Astra", "none", [search((XPT, "XPT accuracy", "x"),
                                              (NEWS, "Experts", "the LEAP panel put it at 2%")), read(XPT)]),
            row("d", "Astra", "independent", [search((NEWS, "Markets today", "nothing"))]),
        ]
        r = self.run_audit(rows)
        self.assertEqual(r["calls"], 4)
        self.assertEqual(r["by_model"]["Fable"], {"calls": 2, "shown": 2, "read": 1, "refused": 1, "quoted": 0})
        self.assertEqual(r["by_model"]["Astra"], {"calls": 2, "shown": 0, "read": 0, "refused": 0, "quoted": 1})
        self.assertEqual(r["by_condition"]["none"], {"calls": 2, "shown": 1, "read": 1, "refused": 0, "quoted": 1})
        self.assertEqual(r["by_condition"]["independent"]["shown"], 0)
        self.assertEqual(r["urls"]["read"], {LEAP: 1})
        self.assertEqual(r["urls"]["shown"], {LEAP: 1, PAPER: 1})
        self.assertEqual(r["guard_breaches"], [])
        text = audit.render(r)
        self.assertIn("4 calls", text)
        self.assertIn(LEAP, text)

    def test_the_paper_by_title_on_another_host_is_shown(self):
        r = self.run_audit([row("a", "Fable", "none", [search(
            ("https://mirror.example/x.pdf", "Automated Artificial Intelligence Risk Outlook (AIRO)", "x"))])])
        self.assertEqual(r["by_model"]["Fable"]["shown"], 1)

    def test_a_guarded_call_that_kept_its_guard_and_one_that_did_not(self):
        held = row("a", "Fable", "none", [search((XPT, "XPT", "x")), read(LEAP, error="page read failed: page unavailable")],
                   guard=GUARD)
        broke = row("b", "Astra", "none", [search((LEAP, "LEAP", "x"))], guard=GUARD)
        r = self.run_audit([held, broke])
        self.assertEqual(r["by_condition"]["none (guarded)"],
                         {"calls": 2, "shown": 1, "read": 0, "refused": 1, "quoted": 0})
        self.assertEqual(r["guard_breaches"], [{"call_id": "b", "urls": [LEAP]}])
        self.assertIn("GUARD DID NOT HOLD", audit.render(r))
        # A narrower guard is held to what it names: the sixth's guard does not name LEAP.
        sixth = experiments.load("airo")["conditions"]["ai-banned"]["url_block_patterns"]
        r = self.run_audit([row("c", "Astra", "ai-banned", [search((LEAP, "LEAP", "x"))], guard=sixth)])
        self.assertEqual((r["by_model"]["Astra"]["shown"], r["guard_breaches"]), (1, []))

    def test_cli_default_patterns_json_and_exit_code(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "run.jsonl"
            path.write_text(json.dumps(row("b", "Astra", "none", [search((LEAP, "LEAP", "x"))], guard=GUARD)) + "\n")
            self.assertEqual(audit.default_patterns(), GUARD)
            self.assertEqual(audit.main([str(path)]), 0)
            self.assertEqual(audit.main([str(path), "--fail-on-guarded", "--json"]), 1)
            self.assertEqual(audit.main([str(path), "--fail-on-guarded", "--patterns", r"example\.org"]), 1)
            with self.assertRaises(SystemExit):
                audit.main([str(path), "--patterns", "(unclosed"])

    def test_exa_tools_enforce_airo_guard_on_search_and_read_page(self):
        from fri_forecaster import exa_tools, tools
        fake_search = {
            "results": [
                {"title": "AI Catastrophic Risk — LEAP", "url": LEAP, "highlights": ["LEAP median 1%"]},
                {"title": "AIRO Working Paper", "url": PAPER, "highlights": ["AIRO forecast"]},
                {"title": "Near-Term XPT Accuracy", "url": XPT, "highlights": ["XPT results"]},
                {"title": "Experts on AI risk", "url": NEWS, "highlights": ["independent analysis"]},
            ],
            "output": {"content": "Summary synthesized from unfiltered results including LEAP [1]."},
            "costDollars": {"total": 0.012},
        }
        with patch.dict(os.environ, {tools.BLOCK_ENV: GUARD}):
            with patch.object(exa_tools, "_post", return_value=fake_search):
                res = exa_tools.web_search("AI catastrophic risk forecasts")
            self.assertEqual([r["url"] for r in res["results"]], [XPT, NEWS])
            self.assertIsNone(res["answer"])   # blanked because blocked results were dropped

            # When nothing is blocked, Exa's answer summary survives.
            clean_search = {**fake_search, "results": fake_search["results"][2:]}
            with patch.object(exa_tools, "_post", return_value=clean_search):
                clean = exa_tools.web_search("XPT accuracy")
            self.assertEqual([r["url"] for r in clean["results"]], [XPT, NEWS])
            self.assertTrue(clean["answer"])

            # read_page refuses blocked LEAP/AIRO URLs before contacting Exa, while allowing XPT.
            with patch.object(exa_tools, "_post") as post:
                refused = exa_tools.read_page(LEAP)
                self.assertEqual(refused["text"], "")
                self.assertIn("unavailable", refused["error"])
                post.assert_not_called()

            with patch.object(exa_tools, "_post", return_value={
                "results": [{"url": XPT, "text": "XPT body text"}], "costDollars": {"total": 0.001}
            }) as post:
                ok = exa_tools.read_page(XPT)
                self.assertEqual(ok["text"], "XPT body text")
                post.assert_called_once()


if __name__ == "__main__":
    unittest.main()
