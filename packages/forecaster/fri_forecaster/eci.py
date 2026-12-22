"""Epoch Capabilities Index: fetch, snapshots, rank -- one implementation.

The published index (https://epoch.ai/data/eci_scores.csv) is the source of
truth for which models are the frontier, FETCHED into dated snapshots and
never hand-copied. AIRO selects its panel from the newest snapshot
(redlines.eci binds this module to its data/ directory and adds the vintages
its charts pin); a ForecastBench round checks that a condition's members are
still the top N (scripts/fb_round.sh). Until 2026-10-19 each carried its own
copy of this code; this is the one.

Snapshots are files named epoch_capabilities_index_YYYY-MM-DD.csv in a
directory: `snapshot_dir`, default $FORECASTER_ECI_DIR, else
~/.cache/fri-forecaster/eci. load() reads the three formats a snapshot has
come in:

  rank format     rank,model,eci,ci_low,ci_high,retrieved -- the leaderboard
                  as retrieved by hand from epoch.ai, integer scores with a
                  confidence interval.
  raw export      Epoch's own CSV export: one row per model VARIANT
                  ("Model version" gpt-5.6-sol_high, "ECI Score" 161.08,
                  "Model name" GPT-5.6 Sol, ...), no interval. Read as the
                  best variant per model name.
  published       Epoch's published per-model scores (Model,Display name,eci,
                  eci_ci_low,eci_ci_high,date,Organization,Country (of
                  organization),...): one row per model, with its interval,
                  release date and developer country. What fetch() writes.

Model names are Epoch's, the strings a registry keys `epoch_name` on. What
is runnable, and the one-seat-per-family rule, belong to the caller's
registry: this module ranks the index and nothing more.

    python -m fri_forecaster.eci [--dir DIR] [--fetch] [--names] [K]
        # the top K (default 8); --names prints model names only, best first,
        # one per line (what a round's `eci_ranked` is expected to print)
"""
import csv
import gzip
import hashlib
import json
import os
import sys
import tempfile
import time
from datetime import date, datetime, timezone
from pathlib import Path

SNAPSHOT_PREFIX = "epoch_capabilities_index_"
FRESHNESS_FILE = ".eci_freshness.json"
SCORES_URL = "https://epoch.ai/data/eci_scores.csv"
SCORES_COLUMNS = ("Model", "eci", "eci_ci_low", "eci_ci_high", "date",
                  "Country (of organization)")
# A fetched file is refused (and the previous snapshot kept) below this many
# scored models: a truncated or reshaped download must never become a panel.
MIN_SCORED = 100
# About a month. The index moves whenever a frontier model ships; a model set
# chosen on a snapshot older than this may no longer be the top of the index.
STALE_AFTER_DAYS = 31
US = "United States of America"


def default_dir():
    return Path(os.environ.get("FORECASTER_ECI_DIR") or os.path.expanduser("~/.cache/fri-forecaster/eci"))


def _dir(snapshot_dir):
    return Path(snapshot_dir) if snapshot_dir else default_dir()


def snapshot_path(day, snapshot_dir=None):
    return _dir(snapshot_dir) / f"{SNAPSHOT_PREFIX}{day.isoformat()}.csv"


def snapshots(snapshot_dir=None):
    """[(date, path)] of every snapshot in the directory, oldest first."""
    out = []
    for p in _dir(snapshot_dir).glob(f"{SNAPSHOT_PREFIX}*.csv"):
        stamp = p.stem[len(SNAPSHOT_PREFIX):]
        try:
            out.append((date.fromisoformat(stamp), p))
        except ValueError:
            continue           # not a dated snapshot; not ours to read
    return sorted(out)


def latest(snapshot_dir=None):
    """(date, path) of the newest snapshot. Raises if there is none."""
    snaps = snapshots(snapshot_dir)
    if not snaps:
        raise FileNotFoundError(f"no {SNAPSHOT_PREFIX}*.csv under {_dir(snapshot_dir)} "
                                f"(python -m fri_forecaster.eci --fetch)")
    return snaps[-1]


def _rank_format(rows):
    out = {}
    for r in rows:
        out[r["model"]] = {"model": r["model"], "eci": float(r["eci"]),
                           "ci_low": int(r["ci_low"]) if r.get("ci_low") else None,
                           "ci_high": int(r["ci_high"]) if r.get("ci_high") else None,
                           "rank": int(r["rank"]), "retrieved": r.get("retrieved")}
    return out


def _raw_export(rows):
    best = {}
    for r in rows:
        name, score = r.get("Model name") or r.get("Model version"), r.get("ECI Score")
        if not name or not score:
            continue
        s = float(score)
        if name not in best or s > best[name]["eci"]:
            best[name] = {"model": name, "eci": s, "ci_low": None, "ci_high": None,
                          "variant": r.get("Display name") or r.get("Model version"),
                          "release_date": r.get("Release date"),
                          "model_accessibility": (r.get("Model accessibility") or "").strip() or None}
    for i, rec in enumerate(sorted(best.values(), key=lambda x: -x["eci"]), 1):
        rec["rank"] = i
    return best


def _float_or_none(v):
    return float(v) if v else None


def _published(rows):
    out = {}
    for r in rows:
        if not r.get("Model") or not r.get("eci"):
            continue
        out[r["Model"]] = {"model": r["Model"], "eci": float(r["eci"]),
                           "ci_low": _float_or_none(r.get("eci_ci_low")),
                           "ci_high": _float_or_none(r.get("eci_ci_high")),
                           "release_date": r.get("date") or None,
                           "country": r.get("Country (of organization)") or None,
                           "organization": r.get("Organization") or None,
                           "access": r.get("Accessibility group") or None,
                           "model_accessibility": (r.get("Model accessibility") or "").strip() or None}
    for i, rec in enumerate(sorted(out.values(), key=lambda x: (-x["eci"], x["model"])), 1):
        rec["rank"] = i
    return out


def load(path):
    """One snapshot -> {model name: {model, eci, ci_low, ci_high, rank, ...}},
    in any of the three formats."""
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames or []
        rows = list(reader)
    if "eci" in fields and "model" in fields:
        return _rank_format(rows)
    if "ECI Score" in fields:
        return _raw_export(rows)
    if "eci" in fields and "Model" in fields:
        return _published(rows)
    raise ValueError(f"{path}: not an ECI snapshot in any known format (columns {fields})")


def freshness_path(snapshot_dir=None):
    """Sidecar metadata recording the last verified Epoch ECI freshness check."""
    return _dir(snapshot_dir) / FRESHNESS_FILE


def load_freshness(snapshot_dir=None):
    """Read `.eci_freshness.json` from `snapshot_dir`, or None if missing/corrupt."""
    path = freshness_path(snapshot_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_bytes_atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp.write(data)
            tmp.flush()
            tmp_path = Path(tmp.name)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def save_freshness(data, snapshot_dir=None):
    """Atomically write `.eci_freshness.json` under `snapshot_dir`."""
    payload = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _write_bytes_atomic(freshness_path(snapshot_dir), payload)


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path):
    try:
        return _sha256_bytes(Path(path).read_bytes())
    except OSError:
        return None


def _utc_today():
    return datetime.now(timezone.utc).date()


def fetch_if_changed(today=None, url=SCORES_URL, timeout=60, snapshot_dir=None, *,
                     etag=None, use_cached_etag=True, now_fn=None):
    """Fetch Epoch's published ECI CSV with optional conditional-GET (`If-None-Match`).

    Returns a dict with:
      path          Path to today's snapshot file
      day           date of the snapshot
      changed       True iff snapshot bytes differ from the previous latest snapshot
      not_modified  True iff the server returned HTTP 304 Not Modified
      etag          ETag returned by the server (or carried forward on 304), if any
      sha256        SHA-256 hex digest of the snapshot bytes
      checked_at    POSIX timestamp (seconds) of this check

    Raises (writing nothing) when the download fails or fails schema/count
    validation (`SCORES_COLUMNS`, `>= MIN_SCORED`), leaving the previous
    snapshot untouched.
    """
    import urllib.error
    import urllib.request

    today = today or _utc_today()
    now = float(now_fn()) if now_fn is not None else time.time()

    existing = snapshots(snapshot_dir)
    prev_day, prev_path = existing[-1] if existing else (None, None)
    prev_sha256 = _sha256_file(prev_path) if prev_path is not None else None

    send_etag = etag
    if send_etag is None and use_cached_etag and prev_path is not None:
        meta = load_freshness(snapshot_dir)
        cached_etag = meta.get("etag") if isinstance(meta, dict) else None
        cached_sha = meta.get("sha256") if isinstance(meta, dict) else None
        cached_url = meta.get("url") if isinstance(meta, dict) else None
        if (
            isinstance(cached_etag, str)
            and cached_etag.strip()
            and (not cached_sha or cached_sha == prev_sha256)
            and (not cached_url or cached_url == url)
        ):
            send_etag = cached_etag.strip()

    def _do_request(cond_etag):
        headers = {
            "User-Agent": "fri-forecaster (fri_forecaster.eci)",
            "Accept-Encoding": "gzip",
        }
        if cond_etag:
            headers["If-None-Match"] = cond_etag
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            resp_headers = getattr(resp, "headers", None)
        return raw, resp_headers

    try:
        raw, resp_headers = _do_request(send_etag)
    except urllib.error.HTTPError as exc:
        if exc.code != 304:
            raise
        if prev_path is None or prev_sha256 is None:
            # Server answered 304 despite no local snapshot; retry unconditionally.
            raw, resp_headers = _do_request(None)
        else:
            target = snapshot_path(today, snapshot_dir)
            if not target.exists():
                _write_bytes_atomic(target, prev_path.read_bytes())
            resp_etag = (exc.headers.get("ETag") if getattr(exc, "headers", None) else None) or send_etag
            save_freshness(
                {
                    "checked_at": now,
                    "etag": resp_etag,
                    "sha256": prev_sha256,
                    "snapshot_date": today.isoformat(),
                    "snapshot_file": target.name,
                    "url": url,
                    "not_modified": True,
                },
                snapshot_dir=snapshot_dir,
            )
            return {
                "path": target,
                "day": today,
                "changed": False,
                "not_modified": True,
                "etag": resp_etag,
                "sha256": prev_sha256,
                "checked_at": now,
            }

    encoding = (resp_headers.get("Content-Encoding") if resp_headers else "") or ""
    if encoding.strip().lower() == "gzip":
        raw = gzip.decompress(raw)
    text = raw.decode("utf-8-sig")
    reader = csv.DictReader(text.splitlines())
    missing = [c for c in SCORES_COLUMNS if c not in (reader.fieldnames or [])]
    if missing:
        raise ValueError(f"{url}: columns {missing} missing (got {reader.fieldnames})")
    scored = _published(list(reader))
    if len(scored) < MIN_SCORED:
        raise ValueError(f"{url}: only {len(scored)} scored models (< {MIN_SCORED})")

    normalized_text = text if text.endswith("\n") else text + "\n"
    normalized_bytes = normalized_text.encode("utf-8")
    new_sha256 = _sha256_bytes(normalized_bytes)
    content_changed = (prev_sha256 is None) or (new_sha256 != prev_sha256)

    target = snapshot_path(today, snapshot_dir)
    if content_changed or not target.exists():
        _write_bytes_atomic(target, normalized_bytes)

    resp_etag = resp_headers.get("ETag") if resp_headers else None
    save_freshness(
        {
            "checked_at": now,
            "etag": resp_etag,
            "sha256": new_sha256,
            "snapshot_date": today.isoformat(),
            "snapshot_file": target.name,
            "url": url,
            "not_modified": False,
        },
        snapshot_dir=snapshot_dir,
    )
    return {
        "path": target,
        "day": today,
        "changed": content_changed,
        "not_modified": False,
        "etag": resp_etag,
        "sha256": new_sha256,
        "checked_at": now,
    }


def fetch(today=None, url=SCORES_URL, timeout=60, snapshot_dir=None):
    """Download Epoch's published scores as today's snapshot and return its
    path. Raises (writing nothing) when the download fails or does not look
    like the index -- missing columns, fewer than MIN_SCORED scored models --
    so a bad day leaves the previous snapshot in charge."""
    return fetch_if_changed(
        today=today,
        url=url,
        timeout=timeout,
        snapshot_dir=snapshot_dir,
        use_cached_etag=True,
    )["path"]


def latest_published(snapshot_dir=None):
    """(date, path) of the newest snapshot in the published format -- the
    only one that carries release dates and countries, which the frontier
    history needs. Raises if there is none."""
    for day, path in reversed(snapshots(snapshot_dir)):
        with open(path, newline="", encoding="utf-8") as f:
            if "Country (of organization)" in (csv.DictReader(f).fieldnames or []):
                return day, path
    raise FileNotFoundError(f"no published-format {SNAPSHOT_PREFIX}*.csv under {_dir(snapshot_dir)} "
                            f"(python -m fri_forecaster.eci --fetch)")


def frontier_history(path=None, since="2023-03-01", country=US, snapshot_dir=None):
    """Every release from a `country` developer that set a new ECI high, in
    release order, from `since` on: [(date, score, model)]. Same-day releases
    go in score order, so each is a new high when it beats the one before.
    Models released before `since` still raise the bar."""
    path = path or latest_published(snapshot_dir)[1]
    rows = sorted((r for r in load(path).values()
                   if r.get("country") == country and r.get("release_date")),
                  key=lambda r: (r["release_date"], r["eci"]))
    out, high = [], float("-inf")
    for r in rows:
        if r["eci"] > high:
            high = r["eci"]
            if r["release_date"] >= since:
                out.append((r["release_date"], round(r["eci"], 1), r["model"]))
    return out


def ranked(path=None, snapshot_dir=None):
    """The snapshot's models, best first: by ECI descending, then Epoch's rank."""
    idx = load(path or latest(snapshot_dir)[1])
    return sorted(idx.values(), key=lambda r: (-r["eci"], r["rank"]))


def age_days(today=None, snapshot_dir=None):
    """Days since the newest snapshot was retrieved (by its filename date)."""
    today = today or date.today()
    day, _ = latest(snapshot_dir)
    return (today - day).days


def stale_message(today=None, snapshot_dir=None):
    """The WARN text if the newest snapshot is older than STALE_AFTER_DAYS, else None."""
    today = today or date.today()
    day, path = latest(snapshot_dir)
    age = (today - day).days
    if age <= STALE_AFTER_DAYS:
        return None
    return (f"ECI snapshot {path.name} is {age} days old (> {STALE_AFTER_DAYS}); a model "
            f"set chosen from it may no longer be the top of the index. Fetch a new one: "
            f"python -m fri_forecaster.eci --fetch")


def warn_if_stale(today=None, file=sys.stderr, snapshot_dir=None):
    """Print the staleness WARN (if any) to `file`; return the message or None."""
    msg = stale_message(today, snapshot_dir)
    if msg:
        print(f"WARN: {msg}", file=file)
    return msg


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    snapshot_dir = None
    if "--dir" in args:
        i = args.index("--dir")
        snapshot_dir = args[i + 1]
        del args[i:i + 2]
    refetch, names = "--fetch" in args, "--names" in args
    k = next((int(a) for a in args if a.isdigit()), 8)
    if refetch:
        try:
            path = fetch(snapshot_dir=snapshot_dir)
        except Exception as e:
            print(f"ECI fetch failed: {type(e).__name__}: {e}", file=sys.stderr)
            return 1
    else:
        try:
            path = latest(snapshot_dir)[1]
        except FileNotFoundError as e:
            print(e, file=sys.stderr)
            return 1
    warn_if_stale(snapshot_dir=snapshot_dir)
    top = ranked(path, snapshot_dir)[:k]
    if names:
        print("\n".join(r["model"] for r in top))
    else:
        print(f"{path}: top {len(top)} of {len(load(path))} scored models")
        for r in top:
            ci = f"  [{r['ci_low']}, {r['ci_high']}]" if r.get("ci_low") is not None else ""
            print(f"  {r['rank']:2d}  {r['eci']:6.1f}  {r['model']}{ci}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
