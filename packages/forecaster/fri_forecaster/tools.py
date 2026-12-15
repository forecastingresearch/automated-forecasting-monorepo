#!/usr/bin/env python3
"""Grounding tools the forecasting models can call during a tool-use run.

VENDORED on 2026-08-28 from xrisk-canaries' `forecast/cruxgen/tools.py` -- see
redlines/llm.py for why the move happened. Pure stdlib: urllib against Tavily,
no third-party client.

Each tool is a dict {name, description, parameters (JSON schema), fn} -- the shape
redlines.llm.call_tools expects. `fn(**args)` returns a JSON-serializable result
that is both fed back to the model AND captured into the forecast event's
evidence[], so every grounded forecast is auditable (and, later, replayable from
the snapshot).

TWO tools since 2026-09-02: `web_search` (Tavily search) and `read_page` (Tavily
extract: the text of one page, served in windows). Together they are what
"iterative multi-step search" means here -- search, read the results that
matter, search again on what they said -- and the runner's prompt asks for
exactly that (code/run_unified.py SYSTEM / PROMPT_JOINT). Web search is shared
(one Tavily backend for every model) so the model comparison isn't confounded
by each provider's native search.

Tools degrade gracefully: a missing key returns an error result rather than
raising, so a run without the key still completes (ungrounded) -- which is
exactly why run_unified.py refuses to start without TAVILY_API_KEY rather than
trusting this fallback.

METACULUS_LOOKUP -- REMOVED 2026-09-02. Until then the toolset carried a third
tool, `metaculus_lookup`, which searched Metaculus's API for an open question
matching the topic and handed the model its community median as a "cross-check
(never copy it)". It arrived with the vendored code: the canaries project used
it to sanity-anchor low-probability forecasts against a public crowd, and the
first Redlines runs kept it for the same reason. On 2026-08-31 the FRI
economist objected to giving the models a Metaculus-specific search and it
was taken out: on these questions the lookup mostly surfaces
Metaculus's own long-horizon catastrophe questions, so what it hands the model
is a number to anchor on rather than evidence -- which makes "the model's
estimate" partly a copy of the crowd's, privileges one platform over every
other source a search could reach, and (docs/methodology.md, Graph 3) reads
the very community prices a prospective benchmark withholds. It bought critique
without buying information. Rows elicited with it carry protocol tags up to
`unified-joint-combined-v1`; the code is in git history (this file before
2026-09-02) and needed METACULUS_API_KEY, which redlines.llm no longer loads.
The paper tells the same story in its methods section.
"""
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import time
from pathlib import Path
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from contextlib import closing
from datetime import date, timedelta

TAVILY_URL = "https://api.tavily.com/search"
TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"

# One read_page reply is this many characters of the page. redlines.llm.call_tools
# caps a tool reply at 8000 characters, so a window has to fit under that with
# its envelope; the model pages through a longer document with `offset`.
PAGE_CHARS = 7000

# URL GUARD (2026-10-16, AIRO's anchor-guard experiment). OFF unless the
# environment sets FORECASTER_BLOCK_URL_PATTERNS: regexes separated by newlines
# or commas (so no commas inside a pattern), searched case-insensitively
# against each URL. pi_tools.ts hands its
# environment to every tool process, so one variable reaches both tools.
# read_page refuses a matching URL without calling Tavily, with the ordinary
# failure shape and a neutral reason; web_search drops matching results, and
# results titled as the AIRO paper (BLOCK_TITLES), and blanks Tavily's
# `answer` when it dropped anything, because that summary was written from
# the unfiltered results. ForecastBench shares these tools, so nothing here
# changes when the variable is unset.
BLOCK_ENV = "FORECASTER_BLOCK_URL_PATTERNS"
BLOCK_DOMAINS_ENV = "FORECASTER_BLOCK_DOMAINS"
BLOCK_TITLES = ("Automated Artificial Intelligence Risk Outlook",)

# Third-party prediction-market mirrors, odds scrapers, and forecast-agent sites.
# Includes the 12 domains surfaced by Task #391's 872-search Exa forensic audit
# (41 incidental snippets, 0 citations). Subdomains are kept where the apex hosts
# unrelated content (e.g. NYU's agenticlearning.ai research lab).
PREDICTION_MARKET_MIRROR_DOMAINS = (
    "polymarketanalytics.com",
    "polydata.org",
    "kalshidata.com",
    "adj.news",
    # Task #391 Exa forensic audit (2026-12-15)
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

# Canonical opt-in prediction-market and forecast-aggregator domain blocklist
# for anti-leakage / market-free research experiments. Off by default unless
# passed via FORECASTER_BLOCK_DOMAINS or research.block_domains.
# domain_blocked() and search-backend filters match each host and its subdomains.
PREDICTION_MARKET_DOMAINS = (
    # Primary prediction markets & forecasting platforms
    "polymarket.com",
    "kalshi.com",
    "kalshi.news",
    "metaculus.com",
    "metaculus.org",
    "manifold.markets",
    "predictit.org",
    "gjopen.com",
    "goodjudgment.com",
    "infer-pub.com",
    "futuur.com",
    "insightprediction.com",
    "hypermind.com",
    "cultivatelabs.com",
    "fatebook.io",
    "metaforecast.org",
    "mantic.systems",
    "futuresearch.ai",
    "lightningrod.ai",
    # Betting exchanges, odds aggregators & sportsbooks
    "betfair.com",
    "smarkets.com",
    "oddschecker.com",
    "electionbettingodds.com",
    "predictwise.com",
    "draftkings.com",
    "fanduel.com",
    "pinnacle.com",
    "covers.com",
    "vegasinsider.com",
    "actionnetwork.com",
    # Third-party prediction-market mirrors & forecast-agent scrapers
    *PREDICTION_MARKET_MIRROR_DOMAINS,
)

# Canonical opt-in anti-leakage prediction-market / aggregator blocklist.
BLOCKED_DOMAINS = PREDICTION_MARKET_DOMAINS


def blocked_patterns():
    raw = os.environ.get(BLOCK_ENV) or ""
    return [re.compile(p.strip(), re.I) for p in re.split(r"[\n,]", raw) if p.strip()]


def is_blocked(url, patterns):
    return bool(url) and any(p.search(url) for p in patterns)


def blocked_domains():
    """Hostnames for domain-only experiments, including each host's subdomains."""
    return os.environ.get(BLOCK_DOMAINS_ENV, "").lower().split()


def domain_blocked(url, domains):
    if not domains:
        return False
    try:
        parsed = urlsplit(url or "")
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return True
    return (parsed.scheme not in ("http", "https") or not host
            or any(host == d or host.endswith("." + d) for d in domains))


def search_body(query, max_results=5, recent_days=None, today=None):
    """The Tavily request for a search, minus the key. With `recent_days` the
    search runs on Tavily's NEWS index bounded to [today - recent_days, today]
    by exact dates -- probed 2026-09-02: start_date/end_date filter precisely
    there, and not at all on the general index, whose only bound is the coarse
    time_range bucket. Without it, the general index, unbounded."""
    body = {"query": query, "max_results": max(1, min(int(max_results or 5), 10)),
            # "advanced" (2026-09-02 evening, the source-quality pass): Tavily
            # re-ranks and extracts the relevant passage per result instead of
            # returning the page head; two credits a search instead of one.
            "search_depth": "advanced", "include_answer": True}
    if recent_days:
        today = today or date.today()
        days = max(1, min(int(recent_days), 3650))
        body.update({"topic": "news", "include_answer": False,
                     "start_date": (today - timedelta(days=days)).isoformat(),
                     "end_date": today.isoformat()})
    return body


def _cached_tavily(endpoint, spec, key, fetch):
    """Cache successful raw responses across processes; never cache credentials.

    A bounded set of advisory locks coalesces simultaneous misses. Filtering,
    cause tags and page windows happen AFTER this layer, on every invocation.
    Cache/storage failures fail open, but fetch exceptions propagate normally.
    """
    try:
        ttl = float(os.environ.get("FORECASTER_TAVILY_CACHE_TTL", "3600"))
    except ValueError:
        ttl = 0
    if not 0 < ttl < float("inf"):
        return fetch()
    lock = None
    try:
        root = Path(os.environ.get("FORECASTER_TAVILY_CACHE_DIR") or
                    str(Path(os.environ.get("XDG_CACHE_HOME") or
                             Path.home() / ".cache") / "fri-forecaster" / "tavily"))
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Hash the account into the key to avoid sharing results across keys;
        # neither the key nor request credentials are written to disk.
        digest = hashlib.sha256(json.dumps(
            ["v1", endpoint, spec, hashlib.sha256(key.encode()).hexdigest()],
            sort_keys=True).encode()).hexdigest()
        lock = (root / ("lock-" + str(int(digest[:2], 16) % 64))).open("a")
        fcntl.flock(lock, fcntl.LOCK_EX)
    except OSError:
        if lock is not None:
            lock.close()
        return fetch()
    try:
        now = time.time()
        try:
            with closing(sqlite3.connect(root / "responses.sqlite3", timeout=5)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS responses "
                           "(key TEXT PRIMARY KEY, created REAL, payload TEXT)")
                row = db.execute("SELECT created, payload FROM responses WHERE key=?",
                                 (digest,)).fetchone()
            if row and 0 <= now - row[0] < ttl:
                return json.loads(row[1])
        except (OSError, sqlite3.Error, ValueError):
            pass
        data = fetch()
        # Empty/failed extracts and API error envelopes must remain retryable.
        if (isinstance(data, dict) and not data.get("error") and
                isinstance(data.get("results"), list) and
                (endpoint != TAVILY_EXTRACT_URL or
                 any(r.get("raw_content") for r in data["results"]))):
            try:
                with closing(sqlite3.connect(root / "responses.sqlite3", timeout=5)) as db, db:
                    db.execute("DELETE FROM responses WHERE created < ?", (now - ttl,))
                    db.execute("INSERT OR REPLACE INTO responses VALUES (?, ?, ?)",
                               (digest, now, json.dumps(data)))
            except (OSError, sqlite3.Error, ValueError):
                pass
        return data
    finally:
        lock.close()


def _fetch_tavily(req, timeout):
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def web_search(query, max_results=5, recent_days=None, cause=None):
    """Search the web via Tavily. Returns {query, answer?, results:[{title,url,
    content, published?}]}. `recent_days` bounds the search to news published in
    the last N days (see search_body); the date each result was published comes
    back with it.

    `cause` (2026-09-11) is the question group the search is for. It is echoed
    on the result and never sent to Tavily: the forecasting loop's coverage
    rule (redlines.llm.call_tools `coverage`) reads it, with `recent_days`,
    off the recorded evidence to decide whether every group has been checked.

    Needs TAVILY_API_KEY; without it (or on any network error) returns a result
    carrying an `error` string and no results, so the loop keeps going ungrounded.
    """
    tag = {"cause": cause} if cause is not None else {}
    key = os.environ.get("TAVILY_API_KEY")
    if not key:
        return {"query": query, **tag, "results": [],
                "error": "web search unavailable (no TAVILY_API_KEY set)"}
    spec = search_body(query, max_results, recent_days)
    domains = blocked_domains()
    if domains:
        spec.update(exclude_domains=domains, include_answer=False)
    body = json.dumps(dict(spec, api_key=key)).encode()
    req = urllib.request.Request(
        TAVILY_URL, data=body, headers={"Content-Type": "application/json"})
    try:
        data = _cached_tavily(TAVILY_URL, spec, key,
                              lambda: _fetch_tavily(req, 30))
    except (urllib.error.URLError, ValueError, TimeoutError) as e:
        return {"query": query, **tag, "results": [], "error": f"web search failed: {e}"}
    out = {"query": query, **tag, "answer": None if domains else data.get("answer"), "results": []}
    guard = blocked_patterns()
    if recent_days:
        out["window"] = {"start": spec["start_date"], "end": spec["end_date"]}
    for r in data.get("results", []):
        if domain_blocked(r.get("url"), domains):
            continue
        if guard and (is_blocked(r.get("url"), guard)
                      or any(t in (r.get("title") or "") for t in BLOCK_TITLES)):
            out["answer"] = None
            continue
        item = {"title": r.get("title"), "url": r.get("url"),
                # Tavily already returns trimmed snippets; cap defensively
                "content": (r.get("content") or "")[:1500]}
        if r.get("published_date"):
            item["published"] = r["published_date"]
        out["results"].append(item)
    return out


def read_page(url, offset=0):
    """The text of one web page via Tavily extract, as a window of PAGE_CHARS
    characters from `offset`. Returns {url, offset, total_chars, text,
    next_offset?}; `next_offset` is present only when there is more.

    Needs TAVILY_API_KEY (the same key as web_search); without it, or when the
    page cannot be fetched, returns a result carrying an `error` string and no
    text, so the loop keeps going.
    """
    domains = blocked_domains()
    if domain_blocked(url, domains) or is_blocked(url, blocked_patterns()):
        return {"url": url, "text": "", "error": "page read failed: page unavailable"}
    key = os.environ.get("TAVILY_API_KEY")
    if not key:
        return {"url": url, "text": "",
                "error": "page reading unavailable (no TAVILY_API_KEY set)"}
    spec = {"urls": [url], "extract_depth": "basic"}
    body = json.dumps(spec).encode()
    req = urllib.request.Request(
        TAVILY_EXTRACT_URL, data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    try:
        data = _cached_tavily(TAVILY_EXTRACT_URL, spec, key,
                              lambda: _fetch_tavily(req, 45))
    except (urllib.error.URLError, ValueError, TimeoutError) as e:
        return {"url": url, "text": "", "error": f"page read failed: {e}"}
    results = data.get("results") or []
    if not results:
        failed = data.get("failed_results") or []
        why = (failed[0].get("error") if failed and isinstance(failed[0], dict) else None) \
            or "no content returned"
        return {"url": url, "text": "", "error": f"page read failed: {why}"}
    returned_url = results[0].get("url", url)
    if domain_blocked(returned_url, domains) or is_blocked(returned_url, blocked_patterns()):
        return {"url": url, "text": "", "error": "page read failed: page unavailable"}
    text = results[0].get("raw_content") or ""
    try:
        start = max(0, int(offset or 0))
    except (TypeError, ValueError):
        start = 0
    out = {"url": url, "offset": start, "total_chars": len(text),
           "text": text[start:start + PAGE_CHARS]}
    if start + PAGE_CHARS < len(text):
        out["next_offset"] = start + PAGE_CHARS
    return out


WEB_SEARCH_TOOL = {
    "name": "web_search",
    "description": (
        "Search the web for current facts, recent events, base rates, expert "
        "estimates and reporting relevant to a question. Use it to ground your "
        "forecast in evidence past your training cutoff, and use it repeatedly: "
        "one query per thing you need to know, refined by what earlier results "
        "said. Set recent_days to search only news published in the last N days "
        "(counted back from today's date, which your prompt states); each such "
        "result carries its publication date. Returns titled result snippets with "
        "URLs; call read_page on a URL when the snippet is not enough."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "the search query"},
            "max_results": {"type": "integer",
                            "description": "how many results to return (default 5, max 10)"},
            "recent_days": {"type": "integer",
                            "description": "only news published within this many days "
                                           "before today; omit to search the whole web"},
            # A forecasting run narrows this to its question groups (an enum)
            # and requires it: code/run_unified.py research_tools().
            "cause": {"type": "string",
                      "description": "the question group this search is for, by the key "
                                     "the prompt uses for it"},
        },
        "required": ["query"],
    },
    "fn": web_search,
}

READ_PAGE_TOOL = {
    "name": "read_page",
    "description": (
        "Read the text of one web page (a search result, a report, a paper, a "
        "dataset page) when a snippet is not enough to rely on. Returns up to "
        f"{PAGE_CHARS} characters from `offset`; if the reply carries `next_offset`, "
        "call again with it to keep reading."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "the page to read"},
            "offset": {"type": "integer",
                       "description": "character offset to start from (default 0)"},
        },
        "required": ["url"],
    },
    "fn": read_page,
}

# the default grounding toolset for a forecasting run
FORECAST_TOOLS = [WEB_SEARCH_TOOL, READ_PAGE_TOOL]
