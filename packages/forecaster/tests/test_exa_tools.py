"""exa_tools: the Exa backend for web_search / read_page, and tool_cli's choice
of backend. No network: Exa's replies are stubbed."""
import os
import unittest
from datetime import date
from unittest import mock

from fri_forecaster import exa_tools, tool_cli, tools


class SearchBody(unittest.TestCase):
    def test_plain(self):
        b = exa_tools.search_body("q", 3)
        self.assertEqual((b["numResults"], b["type"]), (3, "deep"))
        self.assertNotIn("startPublishedDate", b)
        self.assertNotIn("excludeDomains", b)
        self.assertEqual(b["outputSchema"]["type"], "text")        # a general search asks for the summary

    def test_recent_and_excluded(self):
        b = exa_tools.search_body("q", 50, recent_days=7, today=date(2026, 11, 17), exclude=["kalshi.com"])
        self.assertEqual(b["numResults"], 10)
        self.assertEqual(b["category"], "news")
        self.assertEqual(b["startPublishedDate"], "2026-11-10T00:00:00.000Z")
        self.assertEqual(b["endPublishedDate"], "2026-11-17T23:59:59.999Z")
        self.assertEqual(b["excludeDomains"], ["kalshi.com"])
        self.assertNotIn("outputSchema", b)                        # as Tavily: no summary here

    def test_lite_omits_output_schema_and_keeps_filters(self):
        plain = exa_tools.search_body("q", 4, search_type="lite")
        self.assertEqual((plain["numResults"], plain["type"]), (4, "lite"))
        self.assertEqual(plain["contents"], {"highlights": {"maxCharacters": exa_tools.SNIPPET_CHARS}})
        self.assertNotIn("outputSchema", plain)                    # Exa lite does not support outputSchema

        filtered = exa_tools.search_body("q", 20, recent_days=5, today=date(2026, 12, 15),
                                         exclude=["polymarket.com"], search_type="lite")
        self.assertEqual(filtered["type"], "lite")
        self.assertEqual(filtered["numResults"], 10)
        self.assertEqual(filtered["category"], "news")
        self.assertEqual(filtered["startPublishedDate"], "2026-12-10T00:00:00.000Z")
        self.assertEqual(filtered["endPublishedDate"], "2026-12-15T23:59:59.999Z")
        self.assertEqual(filtered["excludeDomains"], ["polymarket.com"])
        self.assertNotIn("outputSchema", filtered)


SEARCH_REPLY = {"results": [
    {"title": "A", "url": "https://a.org/1", "highlights": ["one", "two"], "publishedDate": "2026-11-16T00:00:00.000Z"},
    {"title": "B", "url": "https://blocked.org/2", "text": "body"},
    {"title": "C", "url": "https://www.kalshi.com/3", "text": "body"},
], "costDollars": {"total": 0.007}}


class BaseUrl(unittest.TestCase):
    def _sent(self, env, call):
        reply = mock.MagicMock()
        reply.__enter__.return_value.read.return_value = b'{"results": []}'
        with mock.patch.dict(os.environ, env), mock.patch("urllib.request.urlopen", return_value=reply) as urlopen:
            call()
        return urlopen.call_args[0][0]

    def test_exa_by_default(self):
        req = self._sent({"EXA_API_KEY": "k", exa_tools.BASE_ENV: ""}, lambda: exa_tools.web_search("q"))
        self.assertEqual(req.full_url, "https://api.exa.ai/search")

    def test_a_proxy_instead(self):
        env = {"EXA_API_KEY": "implicit", exa_tools.BASE_ENV: "https://proxy.example.com/"}
        self.assertEqual(self._sent(env, lambda: exa_tools.web_search("q")).full_url, "https://proxy.example.com/search")
        req = self._sent(env, lambda: exa_tools.read_page("https://a.org/1"))
        self.assertEqual(req.full_url, "https://proxy.example.com/contents")
        self.assertEqual(req.get_header("X-api-key"), "implicit")      # sent as ever; the proxy replaces it


class WebSearch(unittest.TestCase):
    def test_shape_cost_and_guard(self):
        env = {"EXA_API_KEY": "k", tools.BLOCK_ENV: r"blocked\.org", tools.BLOCK_DOMAINS_ENV: "kalshi.com"}
        with mock.patch.dict(os.environ, env), mock.patch.object(exa_tools, "_post", return_value=SEARCH_REPLY) as post:
            out = exa_tools.web_search("q", 5, recent_days=3, cause="g")
        body = post.call_args[0][1]
        self.assertEqual(body["excludeDomains"], ["kalshi.com"])
        self.assertEqual(out["cause"], "g")
        self.assertEqual(out["cost_usd"], 0.007)
        self.assertEqual([r["url"] for r in out["results"]], ["https://a.org/1"])
        self.assertEqual(out["results"][0]["content"], "one … two")
        self.assertEqual(out["results"][0]["published"], "2026-11-16T00:00:00.000Z")
        self.assertIn("window", out)

    def test_answer(self):
        reply = dict(SEARCH_REPLY, output={"content": "A summary [1][2]."})
        with mock.patch.dict(os.environ, {"EXA_API_KEY": "k"}), mock.patch.object(exa_tools, "_post", return_value=reply):
            self.assertEqual(exa_tools.web_search("q")["answer"], "A summary.")   # no citation marks
            with mock.patch.dict(os.environ, {tools.BLOCK_ENV: r"blocked\.org"}):
                self.assertIsNone(exa_tools.web_search("q")["answer"])     # the guard dropped a result

    def test_no_key(self):
        with mock.patch.dict(os.environ, {"EXA_API_KEY": ""}):
            out = exa_tools.web_search("q")
        self.assertEqual(out["results"], [])
        self.assertIn("EXA_API_KEY", out["error"])

    def test_lite_web_search_cost_and_no_answer(self):
        reply_with_cost = {
            "results": [{"title": "A", "url": "https://a.org/1", "highlights": ["snippet"]}],
            "output": {"content": "Should be ignored for lite"},
            "costDollars": {"total": 0.004},
        }
        with mock.patch.dict(os.environ, {"EXA_API_KEY": "k"}), \
                mock.patch.object(exa_tools, "_post", return_value=reply_with_cost) as post:
            out = exa_tools.web_search_lite("q", max_results=3)
        body = post.call_args[0][1]
        self.assertEqual(body["type"], "lite")
        self.assertNotIn("outputSchema", body)
        self.assertIsNone(out["answer"])
        self.assertEqual(out["cost_usd"], 0.004)
        self.assertEqual(out["results"][0]["content"], "snippet")

        # When Exa omits costDollars on a successful reply, fall back to published tier price.
        reply_no_cost = {"results": [{"title": "A", "url": "https://a.org/1", "highlights": ["snippet"]}]}
        with mock.patch.dict(os.environ, {"EXA_API_KEY": "k"}), \
                mock.patch.object(exa_tools, "_post", return_value=reply_no_cost):
            self.assertEqual(exa_tools.web_search_lite("q")["cost_usd"], 0.004)
            self.assertEqual(exa_tools.web_search("q")["cost_usd"], 0.012)


class ReadPage(unittest.TestCase):
    def test_windows(self):
        text = "x" * (tools.PAGE_CHARS + 10)
        reply = {"results": [{"text": text}], "costDollars": {"total": 0.001}}
        with mock.patch.dict(os.environ, {"EXA_API_KEY": "k"}), mock.patch.object(exa_tools, "_post", return_value=reply):
            first = exa_tools.read_page("https://a.org")
            second = exa_tools.read_page("https://a.org", offset=first["next_offset"])
        self.assertEqual(len(first["text"]), tools.PAGE_CHARS)
        self.assertEqual(first["total_chars"], len(text))
        self.assertEqual(second["text"], "x" * 10)
        self.assertNotIn("next_offset", second)
        self.assertEqual(second["cost_usd"], 0.001)

    def test_excluded_domain_never_fetched(self):
        with mock.patch.dict(os.environ, {"EXA_API_KEY": "k", tools.BLOCK_DOMAINS_ENV: "kalshi.com"}), \
                mock.patch.object(exa_tools, "_post") as post:
            out = exa_tools.read_page("https://kalshi.com/markets/x")
        post.assert_not_called()
        self.assertEqual(out["error"], "page read failed: page unavailable")

    def test_blocks_the_url_returned_with_contents(self):
        reply = {"results": [{"url": "https://blocked.example/article", "text": "blocked text"}]}
        with mock.patch.dict(os.environ, {tools.BLOCK_DOMAINS_ENV: "blocked.example"}), \
                mock.patch.object(exa_tools, "_post", return_value=reply):
            out = exa_tools.read_page("https://allowed.example/article")
        self.assertEqual(out["text"], "")
        self.assertIn("error", out)

    def test_failed_status(self):
        reply = {"results": [], "statuses": [{"id": "u", "status": "error", "error": {"tag": "CRAWL_NOT_FOUND"}}]}
        with mock.patch.dict(os.environ, {"EXA_API_KEY": "k"}), mock.patch.object(exa_tools, "_post", return_value=reply):
            out = exa_tools.read_page("https://a.org")
        self.assertEqual(out["error"], "page read failed: CRAWL_NOT_FOUND")


class Backend(unittest.TestCase):
    def test_choice(self):
        with mock.patch.dict(os.environ, {tool_cli.SEARCH_ENV: ""}):
            self.assertIs(tool_cli.backend(), exa_tools)
        with mock.patch.dict(os.environ, {tool_cli.SEARCH_ENV: "tavily"}):
            self.assertIs(tool_cli.backend(), tools)
        with mock.patch.dict(os.environ, {tool_cli.SEARCH_ENV: "Exa"}), \
                mock.patch.object(exa_tools, "web_search", return_value="s"), \
                mock.patch.object(exa_tools, "read_page", return_value="p"):
            self.assertEqual(tool_cli.FN["web_search"](query="q"), "s")       # the two tools go to Exa
            self.assertEqual(tool_cli.FN["read_page"]("https://a.org/1"), "p")
        with mock.patch.dict(os.environ, {tool_cli.SEARCH_ENV: "exa-lite"}):
            self.assertIs(tool_cli.backend(), exa_tools.LITE_BACKEND)
            self.assertEqual(tool_cli.required_search_keys(), ("EXA_API_KEY",))
            with mock.patch.object(exa_tools, "_post", return_value={"results": [], "costDollars": {"total": 0.004}}) as post:
                out = tool_cli.FN["web_search"](query="q")
            self.assertEqual(post.call_args[0][1]["type"], "lite")
            self.assertNotIn("outputSchema", post.call_args[0][1])
            self.assertEqual(out["cost_usd"], 0.004)
            with mock.patch.object(exa_tools, "read_page", return_value="p") as rp:
                self.assertEqual(tool_cli.FN["read_page"]("https://a.org/1"), "p")
            rp.assert_called_once_with("https://a.org/1", offset=0)
        with mock.patch.dict(os.environ, {tool_cli.SEARCH_ENV: "bing"}), self.assertRaises(SystemExit):
            tool_cli.backend()


if __name__ == "__main__":
    unittest.main()
