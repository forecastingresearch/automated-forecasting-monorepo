"""Experimental RSS/Atom ingestion and Jev event deduplication.

See experiments/recent-news/README.md. No forecast, survey scoring, full-text
extraction, or production integration. State and decision logs are private.
"""
import fcntl
import hashlib
import html
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
FEEDS_PATH = os.path.join(ROOT, "experiments", "recent-news", "feeds.json")
STATE_DIR = os.environ.get("AIRO_NEWS_DIR") or os.path.join(ROOT, ".local", "recent-news")

USER_AGENT = "Mozilla/5.0 (compatible; airo-news/0.1; +https://github.com/forecastingresearch/airo)"
FETCH_TIMEOUT = 30
# Seconds before the second to fourth attempt at one RSS/Atom feed fetch.
FEED_RETRY_DELAYS = (2, 6, 18)
TRANSIENT_HTTP = frozenset({429, 500, 502, 503, 504})
SUMMARY_CHARS = 600   # what an item keeps of a feed's description, after HTML is stripped


# ---------------------------------------------------------------- feeds

def load_feeds(path=FEEDS_PATH):
    return json.load(open(path))["feeds"]


def http_get(url, timeout=FETCH_TIMEOUT, data=None, headers=None):
    """(status, body bytes, error). Never raises: a feed that is down is a row
    in fetches.jsonl, not a failed poll."""
    req = urllib.request.Request(url, data=data,
                                 headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), None
    except urllib.error.HTTPError as e:
        e.close()
        return e.code, b"", f"HTTP {e.code}"
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
        return None, b"", f"{type(e).__name__}: {e}"


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _text(el):
    return (el.text or "").strip() if el is not None else ""


def strip_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def parse_time(s):
    """An ISO-8601 UTC string from an RSS (RFC 822) or Atom (RFC 3339) date,
    or None."""
    s = (s or "").strip()
    if not s:
        return None
    try:
        dt = parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_feed(body):
    """The entries of an RSS 2.0 or Atom document, as
    [{title, link, summary, published, guid, categories}]. Raises
    ET.ParseError on a document that is not XML (a block page, say)."""
    root = ET.fromstring(body)
    if _local(root.tag) not in ("rss", "feed", "RDF"):
        raise ET.ParseError("expected RSS or Atom document")
    out = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        e = {"title": "", "link": "", "summary": "", "published": None, "guid": "",
             "categories": []}
        updated = None
        for c in el:
            tag = _local(c.tag)
            if tag == "title":
                e["title"] = strip_html(_text(c))
            elif tag == "link":
                # RSS: <link>url</link>. Atom: <link href rel>. NYT carries both,
                # the Atom one empty; the first non-empty alternate wins.
                href = c.get("href") or _text(c)
                if href and not e["link"] and c.get("rel", "alternate") == "alternate":
                    e["link"] = href
            elif tag in ("description", "summary") and not e["summary"]:
                e["summary"] = strip_html(_text(c))
            elif tag in ("pubDate", "published", "date") and not e["published"]:
                e["published"] = parse_time(_text(c))
            elif tag == "updated":
                updated = parse_time(_text(c))
            elif tag in ("guid", "id"):
                e["guid"] = _text(c)
            elif tag == "category":
                v = c.get("term") or _text(c)
                if v:
                    e["categories"].append(v)
        e["published"] = e["published"] or updated   # Atom: <updated> only when unpublished
        if not e["link"] and e["guid"].startswith("http"):
            e["link"] = e["guid"]
        if e["title"] or e["link"]:
            out.append(e)
    return out


def canonical_url(url):
    """The URL two sightings of one article share: https, lower-case host with
    no `www.`, no fragment, no trailing slash, and NO QUERY STRING, because on
    news sites the query is tracking (FT's `?syn-25`, `utm_*`). The one
    exception is a bare path (`/?p=123`), where the query is the article."""
    p = urllib.parse.urlsplit((url or "").strip())
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = p.path.rstrip("/")
    query = p.query if path in ("", "/") else ""
    return urllib.parse.urlunsplit(("https", host, path, query, ""))


def item_id(canonical):
    return hashlib.sha1(canonical.encode()).hexdigest()[:16]


# ---------------------------------------------------------- Google News

GNEWS_DECODE_URL = "https://news.google.com/_/DotsSplashUi/data/batchexecute"


def resolve_google_news(link, get=http_get):
    """The publisher URL behind a news.google.com/rss/articles/... link, or
    None. Google serves no redirect: the article page carries a signature
    (data-n-a-sg, data-n-a-ts) that its own batchexecute endpoint exchanges
    for the URL. Two requests per new item. Unofficial and liable to break;
    when it does, the item keeps its Google link and is still de-duplicated
    by it ."""
    status, body, err = get(link)
    if err or not body:
        return None
    page = body.decode("utf-8", "replace")
    m = {k: re.search(rf'data-n-a-{k}="([^"]+)"', page) for k in ("id", "ts", "sg")}
    if not all(m.values()):
        return None
    inner = ["garturlreq",
             [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None,
               None, None, None, 0, 1], "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0],
             m["id"][1], int(m["ts"][1]), m["sg"][1]]
    form = urllib.parse.urlencode(
        {"f.req": json.dumps([[["Fbv4je", json.dumps(inner), None, "generic"]]])}).encode()
    status, body, err = get(GNEWS_DECODE_URL, data=form, headers={
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
    if err:
        return None
    hit = re.search(r'\\"garturlres\\",\\"(https?://[^"\\]+)\\"', body.decode("utf-8", "replace"))
    return hit[1] if hit else None


def _gnews_title(title, source):
    """Google News appends ' - Reuters' to every headline."""
    suffix = f" - {source}"
    return title[:-len(suffix)] if title.endswith(suffix) else title


# ---------------------------------------------------------------- state

def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_jsonl(path):
    if not os.path.exists(path):
        return []
    rows = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass   # a torn last line from a killed poll; the next append is whole
    return rows


def append_jsonl(path, rows):
    if not rows:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def load_items(state_dir=STATE_DIR):
    """{id: item} in first-sighting order, with `feeds` the list of every feed
    that has carried it."""
    items = {}
    for r in read_jsonl(os.path.join(state_dir, "items.jsonl")):
        if "also_in" in r:
            it = items.get(r["id"])
            if it and r["also_in"] not in it["feeds"]:
                it["feeds"].append(r["also_in"])
        else:
            items[r["id"]] = dict(r, feeds=[r["feed"]])
    return items


# ----------------------------------------------------------------- poll

def poll(feeds=None, state_dir=STATE_DIR, get=http_get, resolve=resolve_google_news, now=None):
    """Fetch every feed once and append what is new. Free: no keys, no model.
    Returns the fetch rows it logged."""
    os.makedirs(state_dir, exist_ok=True)
    with open(os.path.join(state_dir, ".poll.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _poll(feeds, state_dir, get, resolve, now)


def _fetch_feed(feed, get, retry_delays=FEED_RETRY_DELAYS):
    """Fetch one feed with bounded backoff on transient HTTP/network faults."""
    for attempt, delay in enumerate((*retry_delays, None), 1):
        status, body, err = get(feed["url"])
        if not err:
            return status, body, None, attempt
        if status not in TRANSIENT_HTTP and status is not None:
            return status, body, err, attempt
        if delay is None:
            return status, body, err, attempt
        print(f"recent_news: {feed['id']} fetch failed ({err}); retrying in {delay}s",
              file=sys.stderr, flush=True)
        time.sleep(delay)


def _poll(feeds, state_dir, get, resolve, now):
    feeds = feeds if feeds is not None else load_feeds()
    now = now or _now()
    items = load_items(state_dir)
    by_url = {it["url"]: it for it in items.values()}
    by_link = {it["link"]: it for it in items.values()}
    new_rows, fetch_rows = [], []
    for feed in feeds:
        t0 = time.time()
        status, body, err, attempts = _fetch_feed(feed, get)
        row = {"at": now, "feed": feed["id"], "status": status, "bytes": len(body),
               "entries": 0, "new": 0}
        if attempts > 1:
            row["attempts"] = attempts
        entries = []
        if not err:
            try:
                entries = parse_feed(body)
            except ET.ParseError as e:
                err = f"not a feed: {e}"
        row["entries"] = len(entries)
        for e in entries:
            link = e["link"]
            parsed = urllib.parse.urlsplit(link)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                row["skipped_invalid_url"] = row.get("skipped_invalid_url", 0) + 1
                continue
            seen = by_link.get(link)
            if seen is None:
                url = link
                if feed.get("resolve") == "google_news":
                    url = resolve(link) or link
                seen = by_url.get(canonical_url(url))
                if seen is None:
                    canon = canonical_url(url)
                    title = e["title"]
                    if feed.get("resolve") == "google_news":
                        title = _gnews_title(title, feed["source"])
                    summary = e["summary"][:SUMMARY_CHARS]
                    if feed.get("resolve") == "google_news":
                        summary = ""   # Google News's description is the headline again
                    it = {"id": item_id(canon), "feed": feed["id"], "source": feed["source"],
                          "title": title, "summary": summary, "url": canon, "link": link,
                          "published": e["published"], "first_fetched": now,
                          "categories": e["categories"][:12],
                          "open_access": bool(feed.get("open_access")),
                          "ai_only_feed": bool(feed.get("ai_only"))}
                    new_rows.append(it)
                    seen = dict(it, feeds=[feed["id"]])
                    items[it["id"]] = seen
                    by_url[canon] = seen
                    row["new"] += 1
            by_link[link] = seen
            if feed["id"] not in seen["feeds"]:
                seen["feeds"].append(feed["id"])
                new_rows.append({"id": seen["id"], "also_in": feed["id"], "at": now})
        if err:
            row["error"] = err
        row["seconds"] = round(time.time() - t0, 2)
        fetch_rows.append(row)
    append_jsonl(os.path.join(state_dir, "items.jsonl"), new_rows)
    append_jsonl(os.path.join(state_dir, "fetches.jsonl"), fetch_rows)
    return fetch_rows


# --------------------------------------------------------------- reduce
#
# ONE REAL-WORLD EVENT IS ONE STORY. Twelve write-ups of one incident are one
# story; two different OpenAI announcements on the same day are two. Items are
# folded in a fixed order (first fetched, then published, then id), and for
# each one:
#
#   1. AI GATE, only for an item no AI-only feed has carried (NYT Technology):
#      one Jev Noul, "is this item about AI". Below AI_AT it is dropped.
#   2. SHORTLIST, in code: the stories whose span is within WINDOW_HOURS of
#      the item, ranked by word overlap with it, at most SHORTLIST. None means
#      a new story with no model call.
#   3. MATCH: one Jev call, one Noul per candidate story ("does the new item
#      report the same real-world event as this story"), all fanned out against
#      the same state. The best candidate at or above SAME_AT takes the item;
#      otherwise it seeds a new story.
#
# WHY NOULS AND NOT A CHOICE. A Choice over [candidates + new] is one
# normalised distribution, but jev-1.13 leans toward a Choice's FIRST option
# (docs: model-jaggedness/jev-1.13, "Choice option order"), and a shortlist
# sorted by similarity puts the likeliest merge first, so the bias would land
# on exactly the decision that matters. One Noul per candidate is a literal,
# single-hop yes/no with the state holding only the new item and the question
# holding only one story (docs: large state is a distractor), it is the shape
# the docs' own duplicate check uses (primitives/noul, structured instructions),
# each pair gets its own probability (so an item that matches two stories shows
# up, and the close calls can be audited and re-thresholded), and "new" is a
# rule in code (no candidate >= SAME_AT) rather than an option Jev weighs.
#
# FOLLOW-UPS (an official response, a revised casualty count): the same call
# asks, per candidate, whether the new item is a later development. A follow-up
# that is not the "same event" seeds its own story and is linked as `related`.
#
# THE LOG. Every decision (gate or match) is appended to decisions.jsonl with
# the item, the candidates, every probability, the model and the thresholds in
# force. stories.json is never edited: it is rebuilt by folding the items over
# the log, so the fold replays deterministically and a threshold change is a
# replay (`reduce --replay`), not a re-run. A logged match is reused when its
# candidate set is the one the fold arrives at; when an earlier change has
# altered the candidates, the item is asked again (or, in replay, decided from
# the probabilities logged for the candidates that are still there).

WINDOW_HOURS = 72       # a story is open to items within this long of its span
SHORTLIST = 20          # at most this many candidate stories per Jev call
MIN_OVERLAP = 1         # shared content words a candidate needs to be shortlisted
SAME_AT = 0.5           # p(same event) at which an item joins a story
AI_AT = 0.5             # p(about AI) at which a gated item is kept
FOLLOWUP_AT = 0.5       # p(follow-up) at which a new story is linked as related
STORY_REPORTS = 3       # member items a story shows Jev: its first and latest
THRESHOLDS = {"window_hours": WINDOW_HOURS, "shortlist": SHORTLIST, "same_at": SAME_AT,
              "ai_at": AI_AT, "followup_at": FOLLOWUP_AT}

JEV_URL = "https://api.typesafe.ai/v1/systemone"
JEV_MODEL = "jev-latest"

AI_Q = {
    "type": "noul",
    "instructions": "Is `item` about artificial intelligence?",
    "criteria": {
        "true": "Yes: artificial intelligence is a main subject of the item: AI models, "
                "chatbots or agents, AI companies or labs, AI chips and data centres, AI "
                "policy or regulation, or harms, incidents or misuse involving AI.",
        "false": "No: the item is about something else (gadgets, social media, space, "
                 "telecoms, entertainment, business) and AI is absent or mentioned only "
                 "in passing.",
    },
}

SAME_Q = "Does `new_item` report the same real-world event as the reports in `story`?"
SAME_CRITERIA = {
    "true": "Yes: they are about one specific event, the same announcement, release, "
            "incident, attack, ruling, deal, report or publication, even if the outlets, "
            "wording, angle or details differ.",
    "false": "No: they are about different events, even if they involve the same company, "
             "product, person or topic. Two different announcements by the same company "
             "are two events. A general analysis or opinion piece about a topic is not the "
             "same event as a report of one specific development.",
}
FOLLOWUP_Q = ("Does `new_item` report a later development of the event in `story`: a "
              "response, reaction, investigation, correction, update or consequence that "
              "came after that event?")
FOLLOWUP_CRITERIA = {
    "true": "Yes: `new_item` is about something that happened because of, or after, the "
            "event in `story`, such as an official response, a revised figure, a lawsuit "
            "or a policy reaction.",
    "false": "No: `new_item` reports the original event itself, or an unrelated event.",
}


class JevError(RuntimeError):
    pass


def jev_ask(state, questions, key=None, model=JEV_MODEL, post=None, tries=4):
    """One System One call: {"model", "answers", "usage"}. Retries 429/529/5xx
    with backoff (the docs ask for it). `post(url, body, headers)` -> (status,
    bytes, error) is injectable; tests pass a fake client instead of this."""
    key = key or os.environ.get("TYPESAFE_API_KEY")
    if not key:
        raise JevError("no TYPESAFE_API_KEY set")
    post = post or (lambda url, body, headers: http_get(url, timeout=60, data=body,
                                                       headers=headers))
    body = json.dumps({"state": state, "model": model, "questions": questions}).encode()
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    for attempt in range(tries):
        status, resp, err = post(JEV_URL, body, headers)
        if not err:
            return json.loads(resp)
        if status not in (429, 529, 500, 502, 503, 504, None) or attempt == tries - 1:
            raise JevError(f"jev call failed: {err}")
        time.sleep(2 ** attempt)


def _ts(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def item_time(it):
    return it.get("published") or it["first_fetched"]


STOPWORDS = set("""a about after again against all also an and any are as at be been before
being but by can could did do does for from had has have he her his how i if in into is it
its just more most new no not now of on one or our out over says said she so some than that
the their them then there these they this those to too under up us was we were what when
where which who why will with would you your ai a.i artificial intelligence""".split())


def words(text):
    out = set()
    for w in re.findall(r"[a-z0-9][a-z0-9'.-]*", (text or "").lower()):
        w = w.strip(".'-")
        if w.endswith("'s"):
            w = w[:-2]
        if len(w) > 2 and w not in STOPWORDS:
            out.add(w[:-1] if len(w) > 4 and w.endswith("s") else w)
    return out


def item_view(it):
    """What Jev sees of an item: no URL, no ids, nothing the decision does not need."""
    v = {"source": it["source"], "published": item_time(it)[:10], "headline": it["title"]}
    if it.get("summary"):
        v["standfirst"] = it["summary"]
    return v


def story_view(story, items):
    ids = [m["item"] for m in story["members"]]
    shown = ids[:1] + ids[1:][-(STORY_REPORTS - 1):]
    return {"reports": [item_view(items[i]) for i in shown]}


def shortlist(item, stories, items):
    """[(story, overlap score)], best first, at most SHORTLIST: the stories
    whose span [first_seen, last_seen] comes within WINDOW_HOURS of the item
    and that share at least MIN_OVERLAP content words with it."""
    t = _ts(item_time(item))
    w = timedelta(hours=WINDOW_HOURS)
    mine = words(item["title"] + " " + item.get("summary", ""))
    out = []
    for s in stories:
        if not (_ts(s["first_seen"]) - w <= t <= _ts(s["last_seen"]) + w):
            continue
        theirs = s["_words"]
        shared = len(mine & theirs)
        if shared < MIN_OVERLAP:
            continue
        out.append((s, shared / ((len(mine) * len(theirs)) ** 0.5 or 1)))
    out.sort(key=lambda p: (-p[1], p[0]["id"]))
    return out[:SHORTLIST]


def match_questions(cands, items):
    qs = {}
    for k, (s, _) in enumerate(cands):
        view = story_view(s, items)
        qs[f"same_{k}"] = {"type": "noul", "criteria": SAME_CRITERIA,
                           "instructions": {"story": view, "question": SAME_Q}}
        qs[f"followup_{k}"] = {"type": "noul", "criteria": FOLLOWUP_CRITERIA,
                               "instructions": {"story": view, "question": FOLLOWUP_Q}}
    return qs


def _noul(answers, qid):
    a = answers.get(qid) or {}
    v = a.get("noul")
    try:
        p = float(v)
    except (TypeError, ValueError) as e:
        raise JevError(f"missing or invalid probability for {qid}") from e
    if not 0 <= p <= 1:
        raise JevError(f"probability outside [0, 1] for {qid}")
    return round(p, 4)


def _new_story(it, via="seed"):
    return {"id": "s-" + it["id"], "title": it["title"],
            "first_seen": item_time(it), "last_seen": item_time(it),
            "members": [], "sources": [], "related": [],
            "_words": set()}


def _add_member(story, it, via, p_same=None):
    story["members"].append({
        "item": it["id"], "source": it["source"], "feeds": it["feeds"], "title": it["title"],
        "url": it["url"], "published": it.get("published"),
        "open_access": it.get("open_access", False), "via": via, "p_same": p_same})
    t = item_time(it)
    story["first_seen"] = min(story["first_seen"], t)
    story["last_seen"] = max(story["last_seen"], t)
    if it["source"] not in story["sources"]:
        story["sources"].append(it["source"])
    story["_words"] |= words(it["title"] + " " + it.get("summary", ""))


def fold(items, decisions, ask=None, log=None, now=None, ai_feeds=None):
    """Fold `items` ({id: item}) into stories. `decisions` is the decision log
    (rows as logged); `ask(state, questions)` -> Jev response is called for a
    decision the log cannot supply, and `log(row)` records it. With ask=None
    (replay) nothing is called. `ai_feeds` is the ids of the AI-only feeds
    (default: experiments/recent-news/feeds.json). Returns (stories, dropped ids, stats)."""
    now = now or _now()
    if ai_feeds is None:
        ai_feeds = {f["id"] for f in load_feeds() if f.get("ai_only")}
    gates, matches = {}, {}
    for d in decisions:
        (gates if d["kind"] == "gate" else matches)[d["item"]] = d
    order = sorted(items.values(), key=lambda it: (it["first_fetched"], item_time(it), it["id"]))
    stories, by_id, dropped = [], {}, []
    stats = {"items": len(order), "calls": 0, "reused": 0, "asked_again": 0,
             "undecided": 0, "input_tokens": 0}

    def call(state, qs):
        r = ask(state, qs)
        stats["calls"] += 1
        stats["input_tokens"] += (r.get("usage") or {}).get("input_tokens", 0)
        return r

    for it in order:
        # 1. the AI gate, for items only a non-AI feed has carried
        if not (it.get("ai_only_feed") or ai_feeds & set(it["feeds"])):
            g = gates.get(it["id"])
            if g is None:
                if ask is None:
                    stats["undecided"] += 1
                    continue
                r = call({"item": item_view(it)}, {"about_ai": AI_Q})
                g = {"at": now, "kind": "gate", "item": it["id"], "title": it["title"],
                     "model": r.get("model"), "p_ai": _noul(r["answers"], "about_ai"),
                     "usage": r.get("usage"), "thresholds": THRESHOLDS}
                gates[it["id"]] = g
                log and log(g)
            if (g["p_ai"] or 0) < AI_AT:
                dropped.append(it["id"])
                continue

        # 2. the shortlist, in code
        cands = shortlist(it, stories, items)
        if not cands:
            s = _new_story(it)
            _add_member(s, it, "seed")
            stories.append(s)
            by_id[s["id"]] = s
            continue

        # 3. the match: reuse the logged call if the candidates are the same
        ids = [s["id"] for s, _ in cands]
        logged = matches.get(it["id"])
        probs = None
        if logged and [c["story"] for c in logged["candidates"]] == ids:
            probs = {c["story"]: c for c in logged["candidates"]}
            stats["reused"] += 1
        elif ask is not None:
            if logged:
                stats["asked_again"] += 1
            r = call({"new_item": item_view(it)}, match_questions(cands, items))
            row = {"at": now, "kind": "match", "item": it["id"], "title": it["title"],
                   "model": r.get("model"), "usage": r.get("usage"), "thresholds": THRESHOLDS,
                   "candidates": [{"story": s["id"], "story_title": s["title"],
                                   "overlap": round(sim, 4),
                                   "p_same": _noul(r["answers"], f"same_{k}"),
                                   "p_followup": _noul(r["answers"], f"followup_{k}")}
                                  for k, (s, sim) in enumerate(cands)]}
            matches[it["id"]] = row
            log and log(row)
            probs = {c["story"]: c for c in row["candidates"]}
        elif logged:
            # replay with a changed candidate set: decide from what was logged
            probs = {c["story"]: c for c in logged["candidates"] if c["story"] in by_id}
            stats["reused"] += 1
        else:
            stats["undecided"] += 1
            continue

        scored = [(probs[sid]["p_same"] or 0, sid) for sid in ids if sid in probs]
        best = max(scored, key=lambda p: p[0], default=(0, None))   # ties: shortlist order
        if best[1] is not None and best[0] >= SAME_AT:
            _add_member(by_id[best[1]], it, "jev", best[0])
            continue
        s = _new_story(it)
        _add_member(s, it, "seed")
        for sid in ids:
            c = probs.get(sid)
            if c and (c.get("p_followup") or 0) >= FOLLOWUP_AT:
                s["related"].append({"story": sid, "p_followup": c["p_followup"],
                                     "p_same": c["p_same"]})
        stories.append(s)
        by_id[s["id"]] = s

    for s in stories:
        del s["_words"]
    stats.update(stories=len(stories), dropped=len(dropped))
    return stories, dropped, stats


def run_reduce(state_dir=STATE_DIR, replay=False, ask=None, now=None):
    """Fold every item into stories, asking Jev only for what the log lacks
    (nothing with replay=True), and atomically rewrite stories.json only when
    every item is decided. An incomplete replay preserves the previous file."""
    items = load_items(state_dir)
    log_path = os.path.join(state_dir, "decisions.jsonl")
    decisions = read_jsonl(log_path)
    if not replay and ask is None:
        if not os.environ.get("TYPESAFE_API_KEY"):
            raise JevError("no TYPESAFE_API_KEY set; `reduce --replay` needs none")
        ask = jev_ask
    stories, dropped, stats = fold(items, decisions, ask=None if replay else ask,
                                   log=lambda row: append_jsonl(log_path, [row]), now=now)
    if stats["undecided"]:
        raise JevError(f"{stats['undecided']} items undecided; stories.json was not replaced")
    stories.sort(key=lambda s: (s["last_seen"], s["id"]), reverse=True)
    out = {"built_at": now or _now(), "thresholds": THRESHOLDS, "stats": stats,
           "dropped": dropped, "stories": stories}
    os.makedirs(state_dir, exist_ok=True)
    tmp = os.path.join(state_dir, "stories.json.tmp")
    with open(tmp, "w") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    os.replace(tmp, os.path.join(state_dir, "stories.json"))
    return stats


# --------------------------------------------------------------- report

def _md(s):
    return (s or "").replace("|", "\\|").replace("\n", " ")


def report(state_dir=STATE_DIR, close_calls=10):
    """A markdown audit of the state: what came in, what came out, the closest
    merge calls, the follow-up candidates and any feed that failed. Reads the
    state only; it contains headlines, so it belongs outside the repo."""
    items = load_items(state_dir)
    fetches = read_jsonl(os.path.join(state_dir, "fetches.jsonl"))
    decisions = read_jsonl(os.path.join(state_dir, "decisions.jsonl"))
    built = json.load(open(os.path.join(state_dir, "stories.json"))) \
        if os.path.exists(os.path.join(state_dir, "stories.json")) else {"stories": [], "dropped": []}
    stories = built["stories"]
    L = ["# AIRO news stories: sample report", ""]
    polls = sorted({f["at"] for f in fetches})
    if polls:
        L.append(f"{len(polls)} polls, {polls[0]} to {polls[-1]}. Stories built {built.get('built_at')}, "
                 f"thresholds {json.dumps(built.get('thresholds'))}.")
    multi = [s for s in stories if len(s["members"]) > 1]
    L += ["", "## In and out", "",
          f"- items in: **{len(items)}**",
          f"- dropped by the AI gate: **{len(built['dropped'])}**",
          f"- stories out: **{len(stories)}**, of which **{len(multi)}** have more than one item "
          f"and **{sum(len(set(s['sources'])) > 1 for s in stories)}** more than one source",
          f"- Jev calls logged: {sum(d['kind'] == 'match' for d in decisions)} match, "
          f"{sum(d['kind'] == 'gate' for d in decisions)} gate; input tokens "
          f"{sum((d.get('usage') or {}).get('input_tokens', 0) for d in decisions):,}", ""]
    L += ["| feed | fetches | failed | items first seen here |", "|---|---|---|---|"]
    by_feed = {}
    for f in fetches:
        b = by_feed.setdefault(f["feed"], [0, 0])
        b[0] += 1
        b[1] += bool(f.get("error") or not f.get("entries"))
    for fid, (n, bad) in sorted(by_feed.items()):
        L.append(f"| {fid} | {n} | {bad} | {sum(it['feed'] == fid for it in items.values())} |")

    bad = [f for f in fetches if f.get("error") or not f.get("entries")]
    L += ["", "## Feeds that broke or were blocked", ""]
    if not bad:
        L.append("None: every fetch returned a parseable feed with entries.")
    for f in bad[:40]:
        L.append(f"- {f['at']} {f['feed']}: status {f.get('status')}, "
                 f"{f.get('error') or 'no entries'}")

    pairs = [(abs((c["p_same"] or 0) - SAME_AT), d, c) for d in decisions if d["kind"] == "match"
             for c in d["candidates"]]
    pairs.sort(key=lambda p: p[0])
    L += ["", f"## The {close_calls} closest merge calls", "",
          f"Item and candidate story, ordered by distance of p(same event) from {SAME_AT}.", "",
          "| p_same | p_followup | new item | candidate story |", "|---|---|---|---|"]
    for _, d, c in pairs[:close_calls]:
        it = items.get(d["item"], {})
        L.append(f"| {c['p_same']} | {c['p_followup']} | {_md(it.get('source'))}: {_md(d['title'])} "
                 f"| {_md(c['story_title'])} |")

    fu = [(c["p_followup"], d, c) for d in decisions if d["kind"] == "match"
          for c in d["candidates"] if (c.get("p_followup") or 0) >= FOLLOWUP_AT]
    fu.sort(key=lambda p: -p[0])
    L += ["", "## Follow-up candidates (for the follow-up policy)", "",
          f"Pairs Jev rated p(follow-up) >= {FOLLOWUP_AT}. Under the current rule a follow-up that is "
          "not the same event seeds its own story and is linked as related.", "",
          "| p_followup | p_same | new item | earlier story |", "|---|---|---|---|"]
    for _, d, c in fu[:25]:
        L.append(f"| {c['p_followup']} | {c['p_same']} | {_md(d['title'])} | {_md(c['story_title'])} |")

    gates = [d for d in decisions if d["kind"] == "gate"]
    L += ["", "## AI gate", "", "| p_ai | kept | item |", "|---|---|---|"]
    for d in sorted(gates, key=lambda d: d["p_ai"] or 0):
        L.append(f"| {d['p_ai']} | {'yes' if (d['p_ai'] or 0) >= AI_AT else 'no'} | {_md(d['title'])} |")

    L += ["", "## Stories with more than one item", ""]
    for s in multi:
        L.append(f"### {_md(s['title'])}")
        L.append(f"{s['first_seen']} to {s['last_seen']}; sources: {', '.join(s['sources'])}")
        L.append("")
        for m in s["members"]:
            p = "seed" if m["via"] == "seed" else f"p_same {m['p_same']}"
            oa = "open" if m["open_access"] else "paywalled"
            L.append(f"- [{p}] {m['source']} ({oa}): {_md(m['title'])} <{m['url']}>")
        for r in s["related"]:
            L.append(f"- related: {r['story']} (p_followup {r['p_followup']})")
        L.append("")

    L += ["## Single-item stories", "", "| last seen | source | headline |", "|---|---|---|"]
    for s in stories:
        if len(s["members"]) == 1:
            L.append(f"| {s['last_seen'][:16]} | {_md(s['sources'][0])} | {_md(s['title'])} |")
    return "\n".join(L) + "\n"


def stories_since(since, state_dir=STATE_DIR):
    """Offline export of events first reported on/after an inclusive UTC cutoff.

    Reduce the full history before filtering, so a new report of an old event
    does not become a new event. Undated items use their first fetch time.
    This is a publication-date filter, not a historical as-of reconstruction.
    """
    cutoff = parse_time(since)
    if cutoff is None:
        raise ValueError("since must be an ISO date or timestamp")
    with open(os.path.join(state_dir, "stories.json")) as f:
        built = json.load(f)
    if built["stats"].get("undecided"):
        raise JevError("cannot export an incomplete reduction")
    stories = sorted((s for s in built["stories"] if s["first_seen"] >= cutoff),
                     key=lambda s: (s["first_seen"], s["id"]))
    return {"since": cutoff, "date_basis": "earliest member publication, else first fetch",
            "relevance": "broad AI topic; not a safety or survey-impact screen",
            "built_at": built["built_at"], "thresholds": built["thresholds"],
            "reduction_stats": built["stats"], "stories": stories}
