"""fri_forecaster.tools URL guard (FORECASTER_BLOCK_URL_PATTERNS), with the
network mocked: off unless set; read_page refuses without calling Tavily;
web_search drops matching results and the answer built from them."""
import io
import json
import os
import unittest
from unittest.mock import patch

from fri_forecaster import tools

PATTERNS = ("forecastingresearch\\.org/pdf/airo\n"
            "forecastingresearch\\.org/research/airo,airo\\.forecastingresearch\\.org")
PAPER = "https://forecastingresearch.org/pdf/airo-working-paper.pdf"
SEARCH = {"answer": "AIRO says 0.47%", "results": [
    {"title": "AIRO working paper", "url": PAPER, "content": "x"},
    {"title": "Automated Artificial Intelligence Risk Outlook (mirror)",
     "url": "https://example.com/mirror", "content": "x"},
    {"title": "XPT", "url": "https://forecastingresearch.org/xpt", "content": "x"},
    {"title": "Launch post", "url": "https://www.lesswrong.com/posts/abc/airo", "content": "x"},
]}


def reply(data):
    return io.BytesIO(json.dumps(data).encode())


class UrlGuardTest(unittest.TestCase):
    def env(self, patterns=None):
        """TAVILY_API_KEY set; the guard variable unset (None) or set to `patterns`."""
        env = {"TAVILY_API_KEY": "k", "FORECASTER_TAVILY_CACHE_TTL": "0"}
        if patterns is not None:
            env[tools.BLOCK_ENV] = patterns
        return patch.dict(os.environ, env, clear=True)

    def test_patterns_unset_empty_one_several(self):
        for raw in (None, "", " \n , "):
            with self.env(raw):
                self.assertEqual(tools.blocked_patterns(), [], repr(raw))
        with self.env("airo\\.forecastingresearch\\.org"):
            one = tools.blocked_patterns()
        self.assertEqual(len(one), 1)
        self.assertTrue(tools.is_blocked("https://AIRO.ForecastingResearch.org/x", one))
        self.assertFalse(tools.is_blocked("https://forecastingresearch.org/xpt", one))
        self.assertFalse(tools.is_blocked(None, one))
        with self.env(PATTERNS):                       # newline- and comma-separated
            self.assertEqual(len(tools.blocked_patterns()), 3)
        self.assertFalse(tools.is_blocked(PAPER, []))  # no patterns: nothing blocked

    def test_one_pattern_blocks_only_its_matches(self):
        page = {"results": [{"raw_content": "XPT text"}]}
        one = "forecastingresearch\\.org/pdf/airo"
        with self.env(one), patch("urllib.request.urlopen", return_value=reply(page)) as net:
            self.assertEqual(tools.read_page(PAPER)["error"], "page read failed: page unavailable")
            self.assertEqual(tools.read_page(PAPER.upper())["error"], "page read failed: page unavailable")
            self.assertEqual(tools.read_page("https://forecastingresearch.org/research/airo")["text"], "XPT text")
        net.assert_called_once()
        search = {"answer": "from the paper", "results": [
            {"title": "AIRO working paper", "url": PAPER, "content": "x"},
            {"title": "Mirror", "url": PAPER.upper(), "content": "x"},
            {"title": "XPT", "url": "https://forecastingresearch.org/xpt", "content": "x"},
            {"title": "Research index", "url": "https://forecastingresearch.org/research/airo", "content": "x"},
        ]}
        with self.env(one), patch("urllib.request.urlopen", return_value=reply(search)):
            out = tools.web_search("ai risk")
        self.assertEqual([r["url"] for r in out["results"]],
                         ["https://forecastingresearch.org/xpt", "https://forecastingresearch.org/research/airo"])
        self.assertIsNone(out["answer"])

    def test_read_page_blocked_without_calling_tavily(self):
        with self.env(PATTERNS), patch("urllib.request.urlopen") as net:
            for url in (PAPER, "https://forecastingresearch.org/research/airo",
                        "https://airo.forecastingresearch.org/",
                        "https://Airo.ForecastingResearch.org/", PAPER.replace("airo", "AIRO")):
                self.assertEqual(tools.read_page(url), {
                    "url": url, "text": "", "error": "page read failed: page unavailable"})
        net.assert_not_called()

    def test_read_page_others_still_fetched(self):
        page = {"results": [{"raw_content": "XPT text"}]}
        for env in (self.env(PATTERNS), self.env()):
            with env, patch("urllib.request.urlopen", return_value=reply(page)) as net:
                self.assertEqual(tools.read_page("https://forecastingresearch.org/xpt")["text"], "XPT text")
            net.assert_called_once()
        with self.env(), patch("urllib.request.urlopen", return_value=reply(page)):
            self.assertEqual(tools.read_page(PAPER)["text"], "XPT text")   # off when unset

    def test_web_search_drops_matches_and_answer(self):
        with self.env(PATTERNS), patch("urllib.request.urlopen", return_value=reply(SEARCH)):
            out = tools.web_search("ai risk")
        self.assertEqual([r["url"] for r in out["results"]],
                         ["https://forecastingresearch.org/xpt", "https://www.lesswrong.com/posts/abc/airo"])
        self.assertIsNone(out["answer"])

    def test_web_search_keeps_answer_when_nothing_dropped(self):
        clean = {"answer": "ok", "results": SEARCH["results"][2:]}
        with self.env(PATTERNS), patch("urllib.request.urlopen", return_value=reply(clean)):
            out = tools.web_search("ai risk")
        self.assertEqual(out["answer"], "ok")
        self.assertEqual(len(out["results"]), 2)

    def test_web_search_unchanged_when_unset_or_empty(self):
        for env in (self.env(), self.env("")):
            with env, patch("urllib.request.urlopen", return_value=reply(SEARCH)):
                out = tools.web_search("ai risk")
            self.assertEqual(out["answer"], "AIRO says 0.47%")
            self.assertEqual(len(out["results"]), 4)


if __name__ == "__main__":
    unittest.main()


def test_domain_only_condition(monkeypatch):
    monkeypatch.setenv(tools.BLOCK_DOMAINS_ENV, "forecastingresearch.org")
    monkeypatch.setenv("TAVILY_API_KEY", "test")
    monkeypatch.setenv("FORECASTER_TAVILY_CACHE_TTL", "0")
    for url in ("https://forecastingresearch.org/", "https://one.two.ForecastingResearch.org.:443/a"):
        with patch("urllib.request.urlopen", side_effect=AssertionError("blocked URL fetched")):
            assert tools.read_page(url)["error"]
    allowed = "https://forecastingresearch.substack.com/report"
    other = "https://notforecastingresearch.org/"
    result = {"answer": "unfiltered", "results": [{"url": url, "title": "Paper"} for url in
              ["https://leap.forecastingresearch.org/page", allowed, other]]}
    with patch("urllib.request.urlopen", return_value=reply(result)) as net:
        search = tools.web_search("survey")
        request = json.loads(net.call_args.args[0].data)
        assert request["exclude_domains"] == ["forecastingresearch.org"]
        assert [r["url"] for r in search["results"]] == [allowed, other]
        assert search["answer"] is None
    with patch("urllib.request.urlopen", return_value=reply({"results": [
            {"url": "https://forecastingresearch.org/", "raw_content": "excluded"}]})):
        assert tools.read_page(allowed)["text"] == ""


TASK_391_MIRROR_DOMAINS = (
    "oraclemarkets.io",
    "tickerz.com",
    "probsee.com",
    "kresmion.com",
    "terminal.vectorialdata.com",
    "wyldmarkets.com",
    "marketlens.trade",
    "willhappen.ai",
    "yield3.app",
    "predictionhero.com",
    "brierpoint.com",
    "forecast.agenticlearning.ai",
)


def test_canonical_blocked_domains_include_task_391_mirrors_and_valid_hostnames():
    from fri_forecaster.service.schema import validate_job_spec

    assert tools.BLOCKED_DOMAINS == tools.PREDICTION_MARKET_DOMAINS
    assert set(tools.PREDICTION_MARKET_MIRROR_DOMAINS) <= set(tools.BLOCKED_DOMAINS)
    assert len(tools.BLOCKED_DOMAINS) == len(set(tools.BLOCKED_DOMAINS)), "duplicate domain in BLOCKED_DOMAINS"
    for dom in tools.BLOCKED_DOMAINS:
        assert dom == dom.strip().lower()
        assert "://" not in dom and "/" not in dom

    for mirror in TASK_391_MIRROR_DOMAINS:
        assert mirror in tools.PREDICTION_MARKET_MIRROR_DOMAINS
        assert mirror in tools.BLOCKED_DOMAINS
        assert tools.domain_blocked(f"https://{mirror}/market/123", tools.BLOCKED_DOMAINS)
        assert tools.domain_blocked(f"https://www.{mirror}/event/abc", tools.BLOCKED_DOMAINS)

    # Subdomain-scoped mirrors must not block unrelated apex sites or primary sources.
    for allowed_url in (
        "https://agenticlearning.ai/",
        "https://vectorialdata.com/",
        "https://fred.stlouisfed.org/series/CPIAUCSL",
        "https://reuters.com/world/",
        "https://huggingface.co/datasets",
        "https://raw.githubusercontent.com/org/repo/main/file.json",
    ):
        assert not tools.domain_blocked(allowed_url, tools.BLOCKED_DOMAINS), allowed_url

    # Canonical blocklist passes ForecastJobSpec v1 schema validation.
    spec = validate_job_spec({
        "schema_version": "1",
        "project": "forecastbench",
        "title": "Market-blocked spec validation",
        "mode": "questions",
        "ensemble": {"rule": "explicit", "models": ["google/gemini-4-neon"]},
        "research": {
            "backend": "exa",
            "min_research": 0,
            "block_domains": list(tools.BLOCKED_DOMAINS),
        },
        "questions": [
            {
                "id": "q1",
                "question": "Will X happen by 2027?",
                "answer_type": "binary",
            }
        ],
    })
    assert spec["research"]["block_domains"] == list(tools.BLOCKED_DOMAINS)


def test_task_391_mirrors_enforced_across_exa_and_perplexity(monkeypatch):
    from fri_forecaster import exa_tools, perplexity_tools

    monkeypatch.setenv("EXA_API_KEY", "test-exa")
    monkeypatch.setenv("PERPLEXITY_API_KEY", "test-pplx")
    monkeypatch.setenv(tools.BLOCK_DOMAINS_ENV, " ".join(tools.BLOCKED_DOMAINS))

    exa_body = exa_tools.search_body("test query", exclude=tools.blocked_domains())
    for mirror in TASK_391_MIRROR_DOMAINS:
        assert mirror in exa_body["excludeDomains"]

    pplx_body = perplexity_tools.search_body("test query", exclude=tools.blocked_domains())
    for mirror in TASK_391_MIRROR_DOMAINS:
        assert f"-{mirror}" in pplx_body["search_domain_filter"]

    # Exa web_search client-side filter drops mirror snippets while preserving unrelated apex/primary URLs.
    fake_exa = {
        "results": [
            {"title": "Mirror 1", "url": "https://oraclemarkets.io/predictions/fb-dbnomics-1", "text": "odds"},
            {"title": "Mirror 2", "url": "https://forecast.agenticlearning.ai/scans/v2/8933", "text": "scan"},
            {"title": "Mirror 3", "url": "https://terminal.vectorialdata.com/events/x", "text": "resolved"},
            {"title": "NYU Lab", "url": "https://agenticlearning.ai/research", "text": "lab"},
            {"title": "Primary", "url": "https://fred.stlouisfed.org/series/GDP", "text": "gdp"},
        ],
    }
    with patch("urllib.request.urlopen", return_value=reply(fake_exa)):
        out = exa_tools.web_search("gdp")
    assert [r["url"] for r in out["results"]] == [
        "https://agenticlearning.ai/research",
        "https://fred.stlouisfed.org/series/GDP",
    ]

    # Exa read_page refuses mirror URLs without making a network request.
    with patch("urllib.request.urlopen", side_effect=AssertionError("blocked mirror fetched")):
        for mirror in TASK_391_MIRROR_DOMAINS:
            res = exa_tools.read_page(f"https://{mirror}/item")
            assert res["error"] == "page read failed: page unavailable"
