#!/usr/bin/env python3
"""The research tools on Perplexity Search API (`fast` tier) + Exa `/contents`.

Same two tools as tools.py -- `web_search` and `read_page` -- with the same
arguments and the same result shapes, so pi_tools.ts, the tool descriptions
and the evidence records do not change. tool_cli.py uses this module when the
environment sets FORECASTER_SEARCH=perplexity-fast.

`web_search` calls Perplexity's Search API (`POST https://api.perplexity.ai/search`)
with `search_type="fast"` ($1.00 per 1,000 successful requests; flat per-request
pricing, no token charges). Each successful search records `cost_usd: 0.001` so
`fri_forecaster.service.worker._extract_research_cost()` tracks Perplexity spend
automatically. Perplexity Search API returns ranked snippets only (no summary),
so `answer` is always None.

`read_page` delegates to `exa_tools.read_page` (Exa `/contents`, $1/1k pages)
because `api.perplexity.ai/search` has no standalone URL-fetch endpoint and
keeping page extraction identical across `exa`, `exa-lite`, and `perplexity-fast`
isolates the web search backend cleanly.

Blocking follows exa_tools.py:
  * FORECASTER_BLOCK_DOMAINS: excluded domains are sent to Perplexity via
    `search_domain_filter` as `-domain.com` (capped to Perplexity's 200-entry
    limit) and enforced client-side on returned URLs.
  * FORECASTER_BLOCK_URL_PATTERNS: matching URLs and BLOCK_TITLES are dropped
    client-side; `read_page` enforces both guards before fetching.

Needs PERPLEXITY_API_KEY (for `web_search`) and EXA_API_KEY (for `read_page`).
On missing key or network error, returns a result carrying an `error` string so
the forecasting loop continues cleanly. Pure stdlib.
"""
import json
import os
import urllib.error
import urllib.request
from datetime import date, timedelta
from urllib.parse import urlsplit

from fri_forecaster import exa_tools
from fri_forecaster.exa_tools import SNIPPET_CHARS
from fri_forecaster.tools import (
    BLOCK_TITLES,
    blocked_domains,
    blocked_patterns,
    domain_blocked,
    is_blocked,
)

PERPLEXITY_SEARCH_URL = "https://api.perplexity.ai/search"
SEARCH_TYPE = "fast"
MAX_TOKENS_PER_PAGE = 512
MAX_DOMAIN_FILTER = 200
# Perplexity Search API `fast` tier: $1.00 / 1,000 successful requests (flat; failed calls are free).
FAST_SEARCH_COST_USD = 0.001


def _post(url, body, timeout):
    key = os.environ.get("PERPLEXITY_API_KEY")
    if not key:
        raise LookupError("no PERPLEXITY_API_KEY set")
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def _fmt_date(d):
    return f"{d.month:02d}/{d.day:02d}/{d.year:04d}"


def _normalize_domain(raw):
    text = (raw or "").strip().lower()
    if not text:
        return ""
    if "://" in text:
        host = (urlsplit(text).hostname or "").lower()
    else:
        host = text.lstrip("-").split("/", 1)[0]
    host = host.strip(".")
    if host.startswith("www."):
        host = host[4:]
    return host


def search_body(query, max_results=5, recent_days=None, today=None, exclude=()):
    """The Perplexity Search API request for a `fast` search.

    With `recent_days`, bounds publication dates to `[today - recent_days, today]`
    using `search_after_date_filter` and `search_before_date_filter` in
    `MM/DD/YYYY` format (never combined with `search_recency_filter`, which
    Perplexity rejects with HTTP 400).
    """
    body = {
        "query": query,
        "search_type": SEARCH_TYPE,
        "max_results": max(1, min(int(max_results or 5), 10)),
        "max_tokens_per_page": MAX_TOKENS_PER_PAGE,
    }
    if exclude:
        seen = set()
        entries = []
        for raw in exclude:
            host = _normalize_domain(raw)
            if host and host not in seen:
                seen.add(host)
                entries.append(f"-{host}")
                if len(entries) >= MAX_DOMAIN_FILTER:
                    break
        if entries:
            body["search_domain_filter"] = entries
    if recent_days:
        today = today or date.today()
        days = max(1, min(int(recent_days), 3650))
        start = today - timedelta(days=days)
        body["search_after_date_filter"] = _fmt_date(start)
        body["search_before_date_filter"] = _fmt_date(today)
    return body


def web_search(query, max_results=5, recent_days=None, cause=None):
    """Search the web via Perplexity Search API (`fast` tier).

    Returns {query, answer, results:[{title, url, content, published?}],
    cost_usd}, matching the shape of exa_tools.web_search / tools.web_search.
    """
    tag = {"cause": cause} if cause is not None else {}
    exclude = blocked_domains()
    today = date.today() if recent_days else None
    spec = search_body(query, max_results, recent_days, today=today, exclude=exclude)
    try:
        data = _post(PERPLEXITY_SEARCH_URL, spec, timeout=45)
    except LookupError:
        return {
            "query": query,
            **tag,
            "results": [],
            "error": "web search unavailable (no PERPLEXITY_API_KEY set)",
        }
    except (urllib.error.URLError, ValueError, TimeoutError) as e:
        return {
            "query": query,
            **tag,
            "results": [],
            "error": f"web search failed: {e}",
        }
    out = {
        "query": query,
        **tag,
        "answer": None,
        "results": [],
        "cost_usd": FAST_SEARCH_COST_USD,
    }
    if exclude:
        out["excluded_domains"] = len(exclude)
    if recent_days:
        days = max(1, min(int(recent_days), 3650))
        out["window"] = {
            "start": (today - timedelta(days=days)).isoformat(),
            "end": today.isoformat(),
        }
    guard = blocked_patterns()
    for r in data.get("results") or []:
        if not isinstance(r, dict):
            continue
        url = r.get("url")
        title = r.get("title") or ""
        if domain_blocked(url, exclude) or (
            guard and (is_blocked(url, guard) or any(t in title for t in BLOCK_TITLES))
        ):
            continue
        item = {
            "title": r.get("title"),
            "url": url,
            "content": (r.get("snippet") or "")[:SNIPPET_CHARS],
        }
        if r.get("date"):
            item["published"] = r["date"]
        out["results"].append(item)
    return out


def read_page(url, offset=0):
    """Read a page via Exa `/contents`, keeping page extraction identical to Exa."""
    return exa_tools.read_page(url, offset=offset)
