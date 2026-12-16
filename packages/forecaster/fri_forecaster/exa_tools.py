#!/usr/bin/env python3
"""The research tools on Exa instead of Tavily (2026-11-17).

Same two tools as tools.py -- `web_search` and `read_page` -- with the same
arguments and the same result shapes, so pi_tools.ts, the tool descriptions
and the evidence records do not change. tool_cli.py uses this module when the
environment selects `exa` (default, Exa `deep` search) or `exa-lite` (Exa
`lite` search via LITE_BACKEND; both share Exa `/contents` for `read_page`).

Two additions to each result: `cost_usd`, Exa's own `costDollars.total` for
the request (falling back to the tier's published per-search price when Exa
omits `costDollars` on a successful search), so a run can total its search
cost from its evidence; and, on web_search, `excluded_domains` when the
domain block below is on.

Blocking, both OFF unless the environment sets them, with the rules of tools.py:
  * FORECASTER_BLOCK_URL_PATTERNS (the URL guard): web_search drops matching
    results, read_page refuses a matching URL.
  * FORECASTER_BLOCK_DOMAINS (the domain block): the hosts go to Exa as
    `excludeDomains`, so blocked sites never take a result slot. web_search
    also drops a result on one of these hosts, and read_page refuses its URL.

Needs EXA_API_KEY; without it (or on any network error) a tool returns a
result carrying an `error` string, so the loop keeps going. Pure stdlib.
"""
import json
import os
import re
import urllib.error
import urllib.request
from datetime import date, timedelta

from fri_forecaster.tools import (BLOCK_TITLES, PAGE_CHARS, blocked_domains, blocked_patterns, domain_blocked,
                                  is_blocked)

# Where the requests go. EXA_BASE_URL sends them elsewhere instead, e.g. to a proxy
# that adds the real key on the way out, so the machine running the tools never
# holds it (for example https://proxy.example.com). EXA_API_KEY must still be
# set, to anything: the proxy replaces it.
EXA_BASE_URL = "https://api.exa.ai"
BASE_ENV = "EXA_BASE_URL"
SNIPPET_CHARS = 1500       # one result's `content`, as tools.py caps Tavily's
# Exa's search of more than one step: $0.012 and 6 to 7 seconds for each search (2 live searches, 2026-11-19).
# "auto", the search of one step, costs $0.007. "lite" costs $0.004 (cached contents, no outputSchema).
SEARCH_TYPE = "deep"
LITE_SEARCH_TYPE = "lite"
DEFAULT_SEARCH_COSTS_USD = {
    "deep": 0.012,
    "lite": 0.004,
}
# Exa writes about 1000 characters for this (4 live searches, 2026-11-18). Tavily's `answer` is about 250.
ANSWER = "A short answer to the query, in two or three sentences."
PAGE_FETCH_CHARS = 200000  # the most of one page read_page asks Exa for


def base_url():
    """Exa's address, or the one EXA_BASE_URL gives instead."""
    return (os.environ.get(BASE_ENV) or "").strip().rstrip("/") or EXA_BASE_URL


def _post(path, body, timeout):
    key = os.environ.get("EXA_API_KEY")
    if not key:
        raise LookupError("no EXA_API_KEY set")
    req = urllib.request.Request(base_url() + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "x-api-key": key})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def _cost(data, default=None):
    total = ((data or {}).get("costDollars") or {}).get("total")
    return default if total is None else total


def search_body(query, max_results=5, recent_days=None, today=None, exclude=(), search_type=SEARCH_TYPE):
    """The Exa request for a search. With `recent_days`, news published in
    [today - recent_days, today], as tools.search_body bounds Tavily's.
    Exa's `outputSchema` works with every search type except `lite`, so `lite`
    always omits it."""
    body = {"query": query, "type": search_type, "numResults": max(1, min(int(max_results or 5), 10)),
            "contents": {"highlights": {"maxCharacters": SNIPPET_CHARS}}}
    if exclude:
        body["excludeDomains"] = list(exclude)
    if recent_days:
        today = today or date.today()
        days = max(1, min(int(recent_days), 3650))
        body.update({"category": "news",
                     "startPublishedDate": f"{(today - timedelta(days=days)).isoformat()}T00:00:00.000Z",
                     "endPublishedDate": f"{today.isoformat()}T23:59:59.999Z"})
    elif not exclude and search_type != LITE_SEARCH_TYPE:
        # as tools.py: no summary on a news search, with the domain block, or on Exa lite
        body["outputSchema"] = {"type": "text", "description": ANSWER}
    return body


def _snippet(r):
    hl = r.get("highlights") or []
    text = " … ".join(h for h in hl if isinstance(h, str)) if hl else (r.get("text") or "")
    return text[:SNIPPET_CHARS]


def web_search(query, max_results=5, recent_days=None, cause=None, search_type=SEARCH_TYPE):
    """Search the web via Exa. Returns {query, answer, results:[{title, url,
    content, published?}], cost_usd}, the shape of tools.web_search. `answer`
    is the text that Exa writes from the results (`outputSchema`), with the
    rules of tools.py: a general search only, None for `lite`, and None when
    the guard drops a result. The function removes Exa's citation marks ([1]):
    they refer to a source list that is not in the result."""
    tag = {"cause": cause} if cause is not None else {}
    exclude = blocked_domains()
    spec = search_body(query, max_results, recent_days, exclude=exclude, search_type=search_type)
    try:
        data = _post("/search", spec, timeout=45)
    except LookupError:
        return {"query": query, **tag, "results": [], "error": "web search unavailable (no EXA_API_KEY set)"}
    except (urllib.error.URLError, ValueError, TimeoutError) as e:
        return {"query": query, **tag, "results": [], "error": f"web search failed: {e}"}
    answer = (
        ""
        if search_type == LITE_SEARCH_TYPE
        else re.sub(r" ?\[\d+\]", "", (data.get("output") or {}).get("content") or "")
    )
    out = {
        "query": query,
        **tag,
        "answer": answer or None,
        "results": [],
        "cost_usd": _cost(data, DEFAULT_SEARCH_COSTS_USD.get(search_type)),
    }
    if exclude:
        out["excluded_domains"] = len(exclude)
    if recent_days:
        out["window"] = {"start": spec["startPublishedDate"][:10], "end": spec["endPublishedDate"][:10]}
    guard = blocked_patterns()
    for r in data.get("results") or []:
        if domain_blocked(r.get("url"), exclude) or (guard and (
                is_blocked(r.get("url"), guard) or any(t in (r.get("title") or "") for t in BLOCK_TITLES))):
            out["answer"] = None   # Exa wrote it from the results before the guard
            continue
        item = {"title": r.get("title"), "url": r.get("url"), "content": _snippet(r)}
        if r.get("publishedDate"):
            item["published"] = r["publishedDate"]
        out["results"].append(item)
    return out


def read_page(url, offset=0):
    """The text of one web page via Exa contents, as a window of PAGE_CHARS
    characters from `offset`: {url, offset, total_chars, text, next_offset?,
    cost_usd}, the shape of tools.read_page."""
    if domain_blocked(url, blocked_domains()) or is_blocked(url, blocked_patterns()):
        return {"url": url, "text": "", "error": "page read failed: page unavailable"}
    try:
        data = _post("/contents", {"urls": [url], "text": {"maxCharacters": PAGE_FETCH_CHARS}}, timeout=60)
    except LookupError:
        return {"url": url, "text": "", "error": "page reading unavailable (no EXA_API_KEY set)"}
    except (urllib.error.URLError, ValueError, TimeoutError) as e:
        return {"url": url, "text": "", "error": f"page read failed: {e}"}
    results = data.get("results") or []
    result = results[0] if results else {}
    returned_url = result.get("url") or url
    if domain_blocked(returned_url, blocked_domains()) or is_blocked(returned_url, blocked_patterns()):
        return {"url": url, "text": "", "error": "page read failed: page unavailable"}
    text = result.get("text") or ""
    if not text:
        st = [s for s in data.get("statuses") or [] if isinstance(s, dict)]
        why = ((st[0].get("error") or {}).get("tag") if st and isinstance(st[0].get("error"), dict)
               else (st[0].get("status") if st else None)) or "no content returned"
        return {"url": url, "text": "", "error": f"page read failed: {why}", "cost_usd": _cost(data)}
    try:
        start = max(0, int(offset or 0))
    except (TypeError, ValueError):
        start = 0
    out = {"url": url, "offset": start, "total_chars": len(text),
           "text": text[start:start + PAGE_CHARS], "cost_usd": _cost(data)}
    if start + PAGE_CHARS < len(text):
        out["next_offset"] = start + PAGE_CHARS
    return out


def web_search_lite(query, max_results=5, recent_days=None, cause=None):
    """Search the web via Exa's `lite` tier ($4/1k; cached contents, no outputSchema)."""
    return web_search(query, max_results=max_results, recent_days=recent_days,
                      cause=cause, search_type=LITE_SEARCH_TYPE)


class _ExaLiteBackend:
    """Backend adapter pairing Exa `lite` search with shared Exa `/contents` read_page."""

    @staticmethod
    def web_search(query, max_results=5, recent_days=None, cause=None):
        return web_search(query, max_results=max_results, recent_days=recent_days,
                          cause=cause, search_type=LITE_SEARCH_TYPE)

    @staticmethod
    def read_page(url, offset=0):
        return read_page(url, offset=offset)


LITE_BACKEND = _ExaLiteBackend()
