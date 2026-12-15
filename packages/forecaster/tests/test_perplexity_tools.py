"""perplexity_tools + search backend wiring tests. No network: HTTP is stubbed."""
import json
import os
import tempfile
import unittest
import urllib.error
from datetime import date
from pathlib import Path
from unittest import mock

from fri_forecaster import exa_tools, keys, perplexity_tools, tool_cli, tools
from fri_forecaster.service import panel_resolver, schema, worker


SEARCH_REPLY = {
    "id": "req-123",
    "results": [
        {
            "title": "Clean Article",
            "url": "https://a.org/1",
            "snippet": "s" * (exa_tools.SNIPPET_CHARS + 200),
            "date": "2026-12-10",
            "last_updated": "2026-12-11",
        },
        {
            "title": "Blocked URL",
            "url": "https://blocked.org/2",
            "snippet": "should drop",
            "date": "2026-12-10",
        },
        {
            "title": "Blocked Domain",
            "url": "https://www.kalshi.com/markets/x",
            "snippet": "should drop",
            "date": "2026-12-10",
        },
        {
            "title": "Automated Artificial Intelligence Risk Outlook report",
            "url": "https://example.org/airo",
            "snippet": "should drop when guard is on",
            "date": "2026-12-10",
        },
    ],
}


class PerplexitySearchBody(unittest.TestCase):
    def test_plain(self):
        b = perplexity_tools.search_body("quantum", 3)
        self.assertEqual(b["query"], "quantum")
        self.assertEqual(b["search_type"], "fast")
        self.assertEqual(b["max_results"], 3)
        self.assertEqual(b["max_tokens_per_page"], 512)
        self.assertNotIn("search_after_date_filter", b)
        self.assertNotIn("search_before_date_filter", b)
        self.assertNotIn("search_recency_filter", b)
        self.assertNotIn("search_domain_filter", b)

    def test_recent_days_and_exclude_domains(self):
        b = perplexity_tools.search_body(
            "cpi inflation",
            50,
            recent_days=7,
            today=date(2026, 12, 15),
            exclude=["https://www.Kalshi.com/foo", "polymarket.com", "kalshi.com"],
        )
        self.assertEqual(b["max_results"], 10)
        self.assertEqual(b["search_after_date_filter"], "12/08/2026")
        self.assertEqual(b["search_before_date_filter"], "12/15/2026")
        self.assertNotIn("search_recency_filter", b)
        self.assertEqual(b["search_domain_filter"], ["-kalshi.com", "-polymarket.com"])

    def test_exclude_domains_capped_at_200(self):
        many = [f"site{i}.example" for i in range(250)]
        b = perplexity_tools.search_body("q", exclude=many)
        self.assertEqual(len(b["search_domain_filter"]), 200)
        self.assertEqual(b["search_domain_filter"][0], "-site0.example")
        self.assertEqual(b["search_domain_filter"][-1], "-site199.example")


class PerplexityWebSearch(unittest.TestCase):
    def test_shape_cost_snippet_cap_and_guards(self):
        env = {
            "PERPLEXITY_API_KEY": "pplx-test",
            tools.BLOCK_ENV: r"blocked\.org",
            tools.BLOCK_DOMAINS_ENV: "kalshi.com polymarket.com",
        }
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(perplexity_tools, "_post", return_value=SEARCH_REPLY) as post:
            out = perplexity_tools.web_search("q", max_results=5, recent_days=3, cause="macro")
        url, body = post.call_args[0]
        timeout = post.call_args.kwargs["timeout"]
        self.assertEqual(url, perplexity_tools.PERPLEXITY_SEARCH_URL)
        self.assertEqual(body["search_type"], "fast")
        self.assertEqual(body["search_domain_filter"], ["-kalshi.com", "-polymarket.com"])
        self.assertEqual(timeout, 45)
        self.assertEqual(out["cause"], "macro")
        self.assertIsNone(out["answer"])
        self.assertEqual(out["cost_usd"], 0.001)
        self.assertEqual(out["excluded_domains"], 2)
        self.assertIn("window", out)
        self.assertRegex(out["window"]["start"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertRegex(out["window"]["end"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(len(out["results"]), 1)
        item = out["results"][0]
        self.assertEqual(item["title"], "Clean Article")
        self.assertEqual(item["url"], "https://a.org/1")
        self.assertEqual(len(item["content"]), exa_tools.SNIPPET_CHARS)
        self.assertEqual(item["published"], "2026-12-10")

    def test_post_sends_bearer_header_and_json_body(self):
        reply = mock.MagicMock()
        reply.__enter__.return_value.read.return_value = b'{"results": []}'
        with mock.patch.dict(os.environ, {"PERPLEXITY_API_KEY": "pplx-secret"}), \
                mock.patch("urllib.request.urlopen", return_value=reply) as urlopen:
            res = perplexity_tools._post(perplexity_tools.PERPLEXITY_SEARCH_URL, {"query": "q"}, 10)
        self.assertEqual(res, {"results": []})
        req = urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "https://api.perplexity.ai/search")
        self.assertEqual(req.get_header("Authorization"), "Bearer pplx-secret")
        self.assertEqual(json.loads(req.data), {"query": "q"})

    def test_missing_key_and_network_errors(self):
        with mock.patch.dict(os.environ, {"PERPLEXITY_API_KEY": ""}):
            out = perplexity_tools.web_search("q", cause="c")
        self.assertEqual(out["results"], [])
        self.assertEqual(out["cause"], "c")
        self.assertIn("PERPLEXITY_API_KEY", out["error"])
        self.assertNotIn("cost_usd", out)

        with mock.patch.dict(os.environ, {"PERPLEXITY_API_KEY": "k"}), \
                mock.patch.object(perplexity_tools, "_post", side_effect=urllib.error.URLError("timeout")):
            err = perplexity_tools.web_search("q")
        self.assertEqual(err["results"], [])
        self.assertIn("web search failed", err["error"])
        self.assertNotIn("cost_usd", err)

    def test_read_page_delegates_to_exa_contents(self):
        with mock.patch.object(exa_tools, "read_page", return_value={"url": "https://a.org", "text": "ok", "cost_usd": 0.001}) as rp:
            out = perplexity_tools.read_page("https://a.org", offset=100)
        rp.assert_called_once_with("https://a.org", offset=100)
        self.assertEqual(out["text"], "ok")
        self.assertEqual(out["cost_usd"], 0.001)

    def test_worker_extract_research_cost_counts_perplexity_and_exa_contents(self):
        evidence = [
            {"tool": "web_search", "result": {"cost_usd": 0.001}},
            {"tool": "web_search", "result": {"cost_usd": 0.001}},
            {"tool": "read_page", "result": {"cost_usd": 0.001}},
        ]
        self.assertAlmostEqual(worker._extract_research_cost(evidence), 0.003, places=6)


class BackendWiringAndPanelResolver(unittest.TestCase):
    def test_tool_cli_and_keys_registration(self):
        self.assertIn("PERPLEXITY_API_KEY", keys.KEYS)
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / "env"
            env_path.write_text("PERPLEXITY_API_KEY=pplx-from-file\nEXA_API_KEY=exa-from-file\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"FORECASTER_ENV_FILE": str(env_path)}, clear=False):
                os.environ.pop("PERPLEXITY_API_KEY", None)
                os.environ.pop("EXA_API_KEY", None)
                loaded = keys.load_keys()
                self.assertIn("PERPLEXITY_API_KEY", loaded)
                self.assertIn("EXA_API_KEY", loaded)

        with mock.patch.dict(os.environ, {tool_cli.SEARCH_ENV: "perplexity-fast"}):
            self.assertIs(tool_cli.backend(), perplexity_tools)
            self.assertEqual(tool_cli.required_search_keys(), ("PERPLEXITY_API_KEY", "EXA_API_KEY"))

    def test_schema_accepts_exa_lite_and_perplexity_fast(self):
        base_spec = {
            "schema_version": "1",
            "project": "airo",
            "title": "Search backend check",
            "mode": "questions",
            "ensemble": {"rule": "explicit", "models": ["google/gemini-4-neon"]},
            "questions": [
                {
                    "id": "q1",
                    "question": "Will X happen?",
                    "answer_type": "binary",
                    "horizons": ["2027-01-01"],
                }
            ],
        }
        for backend in ("exa", "exa-lite", "perplexity-fast", "keenable", "tavily"):
            spec = dict(base_spec, research={"backend": backend})
            norm = schema.validate_job_spec(spec)
            self.assertEqual(norm["research"]["backend"], backend)

        with self.assertRaises(schema.SpecValidationError):
            schema.validate_job_spec(dict(base_spec, research={"backend": "unknown-search"}))

    def test_panel_resolver_requires_both_keys_for_perplexity_fast_and_exa_for_exa_lite(self):
        ranked = [
            {"rank": 1, "model": "Model A", "organization": "Google DeepMind", "eci": 170.0},
        ]
        table = [
            {"key": "gemini-a", "label": "Model A", "epoch_name": "Model A", "model": "google/gemini-a"},
        ]

        # exa-lite needs EXA_API_KEY
        res_lite_ok = panel_resolver.validate_ensemble_keys(
            ranked, table, k=1, env={"GEMINI_API_KEY": "g", "EXA_API_KEY": "e"}, research_backend="exa-lite"
        )
        self.assertTrue(res_lite_ok["keys_ok"])
        self.assertTrue(res_lite_ok["research_key"]["has_key"])

        res_lite_missing = panel_resolver.validate_ensemble_keys(
            ranked, table, k=1, env={"GEMINI_API_KEY": "g"}, research_backend="exa-lite"
        )
        self.assertFalse(res_lite_missing["keys_ok"])
        self.assertEqual([m["env_var"] for m in res_lite_missing["missing_keys"]], ["EXA_API_KEY"])

        # perplexity-fast needs BOTH PERPLEXITY_API_KEY and EXA_API_KEY
        res_both = panel_resolver.validate_ensemble_keys(
            ranked,
            table,
            k=1,
            env={"GEMINI_API_KEY": "g", "PERPLEXITY_API_KEY": "p", "EXA_API_KEY": "e"},
            research_backend="perplexity-fast",
        )
        self.assertTrue(res_both["keys_ok"])
        self.assertTrue(res_both["research_key"]["has_key"])
        self.assertEqual(res_both["research_key"]["env_vars"], ["PERPLEXITY_API_KEY", "EXA_API_KEY"])

        res_missing_exa = panel_resolver.validate_ensemble_keys(
            ranked,
            table,
            k=1,
            env={"GEMINI_API_KEY": "g", "PERPLEXITY_API_KEY": "p"},
            research_backend="perplexity-fast",
        )
        self.assertFalse(res_missing_exa["keys_ok"])
        self.assertFalse(res_missing_exa["research_key"]["has_key"])
        self.assertEqual([m["env_var"] for m in res_missing_exa["missing_keys"]], ["EXA_API_KEY"])

        res_missing_pplx = panel_resolver.validate_ensemble_keys(
            ranked,
            table,
            k=1,
            env={"GEMINI_API_KEY": "g", "EXA_API_KEY": "e"},
            research_backend="perplexity-fast",
        )
        self.assertFalse(res_missing_pplx["keys_ok"])
        self.assertEqual([m["env_var"] for m in res_missing_pplx["missing_keys"]], ["PERPLEXITY_API_KEY"])

        res_missing_both = panel_resolver.validate_ensemble_keys(
            ranked,
            table,
            k=1,
            env={"GEMINI_API_KEY": "g"},
            research_backend="perplexity-fast",
        )
        self.assertFalse(res_missing_both["keys_ok"])
        self.assertEqual(
            [m["env_var"] for m in res_missing_both["missing_keys"]],
            ["PERPLEXITY_API_KEY", "EXA_API_KEY"],
        )

        # Explicit panel resolver enforces the same multi-key check.
        exp_ok = panel_resolver.resolve_explicit_models(
            ["google/gemini-a"],
            env={"GEMINI_API_KEY": "g", "PERPLEXITY_API_KEY": "p", "EXA_API_KEY": "e"},
            research_backend="perplexity-fast",
            require_all_keys=True,
        )
        self.assertTrue(exp_ok["keys_ok"])
        with self.assertRaises(panel_resolver.MissingKeyError) as ctx:
            panel_resolver.resolve_explicit_models(
                ["google/gemini-a"],
                env={"GEMINI_API_KEY": "g", "PERPLEXITY_API_KEY": "p"},
                research_backend="perplexity-fast",
                require_all_keys=True,
            )
        self.assertEqual([m["env_var"] for m in ctx.exception.missing_keys], ["EXA_API_KEY"])


if __name__ == "__main__":
    unittest.main()
