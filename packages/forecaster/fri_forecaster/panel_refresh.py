"""fri_forecaster.panel_refresh -- shared Rule B ECI snapshot refresh and change notice.

Used symmetrically by `fri-forecastd` (pre-forecast freshness check), AIRO,
RSI, EEAI, and ForecastBench so every job reads and refreshes the same Rule B
panel through one mechanism:

  1. Acquire the shared single-flight lock (in-process thread lock + cross-process
     `fcntl.flock` on `$FORECASTER_PANEL_LOCK` / `$AIRO_PANEL_LOCK` /
     `<snapshot_dir>/.panel.lock`).
  2. Record the current panel roster and H=5 ECI weights before fetching.
  3. Check Epoch's ECI endpoint (`fri_forecaster.eci.fetch_if_changed`) using
     conditional GET (`If-None-Match` -> `304 Not Modified` when unchanged).
  4. Auto-register and probe any newly ranked un-registered keyed model
     (`fri_forecaster.autoreg.resolve`), doing zero provider calls or LLM probes
     when ECI is unchanged and all keyed top-k models are already registered.
  5. Verify the panel can be seated (`fri_forecaster.panel.unseated`); alert on
     any missing direct lab keys and fail hard if a keyed top-k model cannot run.
  6. If the ensemble membership changed (a model entered or left the panel,
     ignoring rank-only or weight-only changes among the same models), emit ONE
     shared `ensemble changed` notice under deployment `panel` with `Was:` /
     `Now:` weighted summaries. Whichever job fetches the change first emits
     it; subsequent jobs see the updated snapshot and emit nothing.

    python3 -m fri_forecaster.panel_refresh [--dir DIR] [--lock PATH] [--deployment panel]
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import sys
import threading
import time

from . import alert, autoreg, eci, keys, panel

DEFAULT_DEPLOYMENT = "panel"
# 5-minute TTL balances near-instant freshness (<=5m behind Epoch) with zero
# overhead on estimate->submit pairs and bursts. Set FORECASTER_ECI_FRESHNESS_TTL_SEC=0
# to send a ~70ms conditional GET before every forecast.
DEFAULT_FRESHNESS_TTL_SEC = 300.0
DEFAULT_FRESHNESS_TIMEOUT_SEC = 15.0
DEFAULT_FAILURE_COOLDOWN_SEC = 60.0

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}
_FAILURE_COOLDOWN_GUARD = threading.Lock()
_LAST_FAILURE_BY_DIR: dict[str, tuple[float, str]] = {}


def freshness_ttl_sec(default=DEFAULT_FRESHNESS_TTL_SEC):
    """Return configured ECI freshness TTL in seconds (`$FORECASTER_ECI_FRESHNESS_TTL_SEC`)."""
    raw = os.environ.get("FORECASTER_ECI_FRESHNESS_TTL_SEC")
    if raw is None or not raw.strip():
        return max(0.0, float(default))
    try:
        val = float(raw.strip())
    except ValueError:
        return max(0.0, float(default))
    return max(0.0, val)


def _resolve_lock_path(lock_path=None, snapshot_dir=None):
    raw = lock_path or os.environ.get("FORECASTER_PANEL_LOCK") or os.environ.get("AIRO_PANEL_LOCK")
    if raw:
        return Path(raw).expanduser().resolve()
    return (eci._dir(snapshot_dir).expanduser().resolve()) / ".panel.lock"


def _thread_lock_for(key: str) -> threading.Lock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def _clear_failure_cooldown(dir_key: str | None = None) -> None:
    with _FAILURE_COOLDOWN_GUARD:
        if dir_key is None:
            _LAST_FAILURE_BY_DIR.clear()
        else:
            _LAST_FAILURE_BY_DIR.pop(dir_key, None)


def _record_failure_cooldown(dir_key: str, now: float, err: str) -> None:
    with _FAILURE_COOLDOWN_GUARD:
        _LAST_FAILURE_BY_DIR[dir_key] = (now, err)


def _active_failure_cooldown(dir_key: str, now: float, cooldown_sec: float) -> tuple[bool, str | None]:
    if cooldown_sec <= 0:
        return False, None
    with _FAILURE_COOLDOWN_GUARD:
        entry = _LAST_FAILURE_BY_DIR.get(dir_key)
    if entry is None:
        return False, None
    failed_at, err = entry
    if 0.0 <= (now - failed_at) < cooldown_sec:
        return True, err
    return False, None


@contextmanager
def _panel_lock(lock_path=None, *, snapshot_dir=None):
    """Single-flight lock across both threads (in-process) and processes (`fcntl.flock`)."""
    path = _resolve_lock_path(lock_path, snapshot_dir)
    tlock = _thread_lock_for(str(path))
    with tlock:
        handle = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = path.open("a", encoding="utf-8")
            fcntl.flock(handle, fcntl.LOCK_EX)
        except OSError:
            # Read-only directory or unavailable flock: keep in-process single-flight lock
            # and let the caller decide whether to fail open on writes.
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
                handle = None
        try:
            yield
        finally:
            if handle is not None:
                try:
                    fcntl.flock(handle, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    handle.close()
                except OSError:
                    pass


def _effective_key_lookup(*, held=None, env=None, env_file=None):
    """Return `(effective_held, effective_env)` without mutating `os.environ`."""
    if env is not None:
        eff_held = held if held is not None else (lambda provider: bool(env.get(keys.KEY_FOR.get(provider, ""))))
        return eff_held, env
    if env_file is not None:
        parsed = {k: v for k, v in keys.parse_env(Path(env_file).expanduser()).items() if v}
        eff_held = held if held is not None else (lambda provider: bool(parsed.get(keys.KEY_FOR.get(provider, ""))))
        return eff_held, parsed
    if held is not None:
        return held, None
    # Read key presence from $FORECASTER_ENV_FILE + os.environ without writing secrets into os.environ.
    parsed = {k: v for k, v in keys.parse_env(keys.path()).items() if v}
    for k in set(keys.KEYS) | set(keys.KEY_FOR.values()):
        val = os.environ.get(k)
        if val:
            parsed.setdefault(k, val)
    return (lambda provider: bool(parsed.get(keys.KEY_FOR.get(provider, "")))), parsed


def _snapshot_panel(k, snapshot_dir, auto_path, *, rule, half_life, held=None, env=None):
    """Return `(labels, summary)` for the newest snapshot in `snapshot_dir`, or `(None, None)`."""
    try:
        members, _ = panel.panel(
            k,
            snapshot_dir=snapshot_dir,
            auto=auto_path,
            warn=False,
            require_today=False,
            rule=rule,
            half_life=half_life,
            require_keys=True,
            held=held,
            env=env,
        )
    except FileNotFoundError:
        return None, None
    except panel.PanelError:
        try:
            members, _ = panel.panel(
                k,
                snapshot_dir=snapshot_dir,
                auto=auto_path,
                warn=False,
                require_today=False,
                rule=rule,
                half_life=half_life,
                require_keys=False,
                held=held,
                env=env,
            )
        except (FileNotFoundError, panel.PanelError):
            return None, None
    labels = [m["label"] for m in members]
    summary = ", ".join(f"{m['label']} ({m['weight'] * 100:.1f}%)" for m in members)
    return labels, summary


def is_fresh(*, snapshot_dir=None, max_age_sec=None, today=None, now_fn=None):
    """Check whether `snapshot_dir` holds a verified fresh snapshot within `max_age_sec`.

    Returns `(fresh: bool, info: dict)`.
    """
    ttl = freshness_ttl_sec() if max_age_sec is None else max(0.0, float(max_age_sec))
    today = today or datetime.now(timezone.utc).date()
    now = float(now_fn()) if now_fn is not None else time.time()

    snaps = eci.snapshots(snapshot_dir)
    if not snaps:
        return False, {"reason": "no_snapshot", "snapshot_date": None, "checked_at": None, "age_sec": None}
    latest_day, _ = snaps[-1]
    if latest_day < today:
        return False, {
            "reason": "snapshot_older_than_today",
            "snapshot_date": latest_day.isoformat(),
            "checked_at": None,
            "age_sec": None,
        }
    if ttl <= 0.0:
        return False, {
            "reason": "ttl_zero",
            "snapshot_date": latest_day.isoformat(),
            "checked_at": None,
            "age_sec": None,
        }
    meta = eci.load_freshness(snapshot_dir)
    if not isinstance(meta, dict):
        return False, {
            "reason": "no_freshness_metadata",
            "snapshot_date": latest_day.isoformat(),
            "checked_at": None,
            "age_sec": None,
        }
    checked_at = meta.get("checked_at")
    if not isinstance(checked_at, (int, float)) or isinstance(checked_at, bool):
        return False, {
            "reason": "invalid_freshness_metadata",
            "snapshot_date": latest_day.isoformat(),
            "checked_at": None,
            "age_sec": None,
        }
    if meta.get("snapshot_date") != latest_day.isoformat():
        return False, {
            "reason": "metadata_date_mismatch",
            "snapshot_date": latest_day.isoformat(),
            "checked_at": float(checked_at),
            "age_sec": None,
        }
    age_sec = now - float(checked_at)
    if age_sec < -60.0:
        return False, {
            "reason": "clock_skew",
            "snapshot_date": latest_day.isoformat(),
            "checked_at": float(checked_at),
            "age_sec": round(age_sec, 3),
        }
    age_clamped = max(0.0, age_sec)
    if age_clamped < ttl:
        return True, {
            "reason": "within_ttl",
            "snapshot_date": latest_day.isoformat(),
            "checked_at": float(checked_at),
            "age_sec": round(age_clamped, 3),
        }
    return False, {
        "reason": "ttl_expired",
        "snapshot_date": latest_day.isoformat(),
        "checked_at": float(checked_at),
        "age_sec": round(age_clamped, 3),
    }


def _has_unrunnable_keyed(k, snapshot_dir, auto_path, *, rule, half_life, held=None, env=None):
    try:
        _, path = eci.latest(snapshot_dir)
    except FileNotFoundError:
        return False
    ranked = eci.ranked(path, snapshot_dir)
    table = panel.models(auto_path, snapshot_dir)
    check = panel.validate_ensemble_keys(
        ranked, table, k, path.name, rule=rule, half_life=half_life, held=held, env=env,
    )
    return bool(check["unrunnable_with_key"])


def _invoke_fetch(fetch_fn, *, snapshot_dir, today, timeout, now_fn):
    if fetch_fn is None:
        return eci.fetch_if_changed(
            today=today,
            timeout=timeout,
            snapshot_dir=snapshot_dir,
            use_cached_etag=True,
            now_fn=now_fn,
        )
    before = eci.snapshots(snapshot_dir)
    prev_sha = eci._sha256_file(before[-1][1]) if before else None
    result = fetch_fn(snapshot_dir=snapshot_dir)
    now = float(now_fn()) if now_fn is not None else time.time()
    if isinstance(result, dict):
        return result
    day, path = eci.latest(snapshot_dir)
    new_sha = eci._sha256_file(path)
    changed = (prev_sha is None) or (new_sha != prev_sha)
    meta = eci.load_freshness(snapshot_dir)
    if not isinstance(meta, dict) or meta.get("snapshot_date") != day.isoformat() or meta.get("sha256") != new_sha:
        try:
            eci.save_freshness(
                {
                    "checked_at": now,
                    "etag": None,
                    "sha256": new_sha,
                    "snapshot_date": day.isoformat(),
                    "snapshot_file": path.name,
                    "url": eci.SCORES_URL,
                    "not_modified": False,
                },
                snapshot_dir=snapshot_dir,
            )
        except OSError:
            pass
    return {
        "path": path,
        "day": day,
        "changed": changed,
        "not_modified": False,
        "etag": None,
        "sha256": new_sha,
        "checked_at": now,
    }


def ensure_fresh(
    *,
    snapshot_dir=None,
    lock_path=None,
    k=panel.PANEL_K,
    rule=panel.DEFAULT_RULE,
    half_life=panel.ECI_WEIGHT_HALF_LIFE,
    alert_deployment=DEFAULT_DEPLOYMENT,
    auto_path=None,
    max_age_sec=None,
    timeout=DEFAULT_FRESHNESS_TIMEOUT_SEC,
    fail_open=True,
    allow_autoreg=True,
    alert_on_missing_keys=False,
    failure_cooldown_sec=DEFAULT_FAILURE_COOLDOWN_SEC,
    fetch_fn=None,
    autoreg_fn=None,
    notify_fn=None,
    held=None,
    env=None,
    env_file=None,
    now_fn=None,
    today=None,
):
    """Ensure the shared ECI snapshot is fresh before resolving a Rule B panel.

    - Fast path: returns immediately when the cached snapshot is from today UTC
      and `.eci_freshness.json` is within `max_age_sec` (default 300s, or
      `$FORECASTER_ECI_FRESHNESS_TTL_SEC`), unless a keyed top-k model still
      needs `autoreg`.
    - Single-flight locked: concurrent threads and processes serialize on the
      shared panel lock and double-check freshness after acquiring it so bursts
      never stampede Epoch or duplicate probes.
    - Conditional GET: sends `If-None-Match` (`304 Not Modified`) and runs ZERO
      provider listings / LLM probes when ECI is unchanged and all keyed top-k
      models are already registered.
    - Fail-open: when `fail_open=True` and a valid cached snapshot exists, a
      transient Epoch or filesystem error logs a warning and returns the cached
      snapshot (with an in-process cooldown so consecutive requests don't stall).
    - Preserves PR #193: emits ONE `panel` `ensemble changed` notice strictly
      when the seated membership set changes (never on rank/weight-only shifts).
    """
    ttl = freshness_ttl_sec() if max_age_sec is None else max(0.0, float(max_age_sec))
    today = today or datetime.now(timezone.utc).date()
    now_callable = now_fn or time.time
    now = float(now_callable())
    dir_key = str(eci._dir(snapshot_dir).expanduser().resolve())
    eff_held, eff_env = _effective_key_lookup(held=held, env=env, env_file=env_file)
    send_alert = notify_fn or alert.send

    # 1. Lock-free fast path on fresh cache hit.
    fresh, info = is_fresh(snapshot_dir=snapshot_dir, max_age_sec=ttl, today=today, now_fn=lambda: now)
    if fresh and not (
        allow_autoreg
        and _has_unrunnable_keyed(k, snapshot_dir, auto_path, rule=rule, half_life=half_life, held=eff_held, env=eff_env)
    ):
        return {
            "ok": True,
            "status": "fresh",
            "refreshed": False,
            "changed": False,
            "not_modified": False,
            "membership_changed": False,
            "snapshot": info["snapshot_date"],
            "checked_at": info["checked_at"],
            "age_sec": info["age_sec"],
            "warning": None,
        }

    # 2. Fast fail-open during transient Epoch outage cooldown (skip when ttl == 0).
    if fail_open and ttl > 0.0:
        in_cooldown, last_err = _active_failure_cooldown(dir_key, now, failure_cooldown_sec)
        if in_cooldown and eci.snapshots(snapshot_dir):
            last_day, last_path = eci.latest(snapshot_dir)
            warn_msg = (
                f"ECI freshness check recently failed ({last_err}); "
                f"failing open to cached snapshot {last_path.name}"
            )
            return {
                "ok": True,
                "status": "fail_open",
                "refreshed": False,
                "changed": False,
                "not_modified": False,
                "membership_changed": False,
                "snapshot": last_day.isoformat(),
                "checked_at": None,
                "age_sec": None,
                "warning": warn_msg,
                "error": last_err,
            }

    # 3. Single-flight refresh under thread + flock lock.
    with _panel_lock(lock_path, snapshot_dir=snapshot_dir):
        now = float(now_callable())
        fresh, info = is_fresh(snapshot_dir=snapshot_dir, max_age_sec=ttl, today=today, now_fn=lambda: now)
        needs_retry_autoreg = bool(
            fresh
            and allow_autoreg
            and _has_unrunnable_keyed(k, snapshot_dir, auto_path, rule=rule, half_life=half_life, held=eff_held, env=eff_env)
        )
        if fresh and not needs_retry_autoreg:
            return {
                "ok": True,
                "status": "fresh",
                "refreshed": False,
                "changed": False,
                "not_modified": False,
                "membership_changed": False,
                "snapshot": info["snapshot_date"],
                "checked_at": info["checked_at"],
                "age_sec": info["age_sec"],
                "warning": None,
            }

        if fail_open and ttl > 0.0 and not needs_retry_autoreg:
            in_cooldown, last_err = _active_failure_cooldown(dir_key, now, failure_cooldown_sec)
            if in_cooldown and eci.snapshots(snapshot_dir):
                last_day, last_path = eci.latest(snapshot_dir)
                warn_msg = (
                    f"ECI freshness check recently failed ({last_err}); "
                    f"failing open to cached snapshot {last_path.name}"
                )
                return {
                    "ok": True,
                    "status": "fail_open",
                    "refreshed": False,
                    "changed": False,
                    "not_modified": False,
                    "membership_changed": False,
                    "snapshot": last_day.isoformat(),
                    "checked_at": None,
                    "age_sec": None,
                    "warning": warn_msg,
                    "error": last_err,
                }

        prev_labels, prev_summary = _snapshot_panel(
            k, snapshot_dir, auto_path, rule=rule, half_life=half_life, held=eff_held, env=eff_env,
        )

        if needs_retry_autoreg:
            latest_day, latest_path = eci.latest(snapshot_dir)
            fetch_res = {
                "path": latest_path,
                "day": latest_day,
                "changed": False,
                "not_modified": True,
                "checked_at": info["checked_at"],
            }
        else:
            try:
                fetch_res = _invoke_fetch(
                    fetch_fn,
                    snapshot_dir=snapshot_dir,
                    today=today,
                    timeout=timeout,
                    now_fn=lambda: now,
                )
            except Exception as exc:
                err_str = f"{type(exc).__name__}: {exc}"
                if fail_open and eci.snapshots(snapshot_dir):
                    _record_failure_cooldown(dir_key, now, err_str)
                    last_day, last_path = eci.latest(snapshot_dir)
                    warn_msg = f"ECI freshness check failed ({err_str}); failing open to cached snapshot {last_path.name}"
                    print(f"WARN: {warn_msg}", file=sys.stderr)
                    return {
                        "ok": True,
                        "status": "fail_open",
                        "refreshed": False,
                        "changed": False,
                        "not_modified": False,
                        "membership_changed": False,
                        "snapshot": last_day.isoformat(),
                        "checked_at": None,
                        "age_sec": None,
                        "warning": warn_msg,
                        "error": err_str,
                    }
                raise
            _clear_failure_cooldown(dir_key)

        latest_day, latest_path = eci.latest(snapshot_dir)
        ranked = eci.ranked(latest_path, snapshot_dir)
        table = panel.models(auto_path, snapshot_dir)
        key_check = panel.validate_ensemble_keys(
            ranked, table, k, latest_path.name, rule=rule, half_life=half_life, held=eff_held, env=eff_env,
        )

        content_changed = bool(fetch_res.get("changed"))
        not_modified = bool(fetch_res.get("not_modified"))
        added, skipped = [], []
        needs_autoreg = bool(
            allow_autoreg
            and (key_check["unrunnable_with_key"] or (autoreg_fn is not None and content_changed))
        )
        if needs_autoreg:
            try:
                if autoreg_fn is not None:
                    added, skipped = autoreg_fn(k=k, snapshot_dir=snapshot_dir, path=auto_path, rule=rule)
                else:
                    added, skipped = autoreg.resolve(k=k, snapshot_dir=snapshot_dir, path=auto_path, rule=rule)
            except Exception as exc:
                print(f"WARN: fri_forecaster.autoreg failed ({type(exc).__name__}: {exc})", file=sys.stderr)
                added, skipped = [], []
            table = panel.models(auto_path, snapshot_dir)
            key_check = panel.validate_ensemble_keys(
                ranked, table, k, latest_path.name, rule=rule, half_life=half_life, held=eff_held, env=eff_env,
            )

        problems, omitted = panel.unseated(ranked, table, k, latest_path.name, held=eff_held, rule=rule)
        if alert_on_missing_keys and omitted and key_check["missing_keys"]:
            body = panel.format_missing_keys(key_check["missing_keys"], latest_path.name)
            send_alert(alert_deployment, "missing API key for ensemble", body, severity="page")

        membership_changed = False
        if not problems:
            curr_labels, curr_summary = _snapshot_panel(
                k, snapshot_dir, auto_path, rule=rule, half_life=half_life, held=eff_held, env=eff_env,
            )
            if prev_labels and curr_labels and set(curr_labels) != set(prev_labels):
                membership_changed = True
                was_text = prev_summary or ", ".join(prev_labels)
                now_text = curr_summary or ", ".join(curr_labels)
                send_alert(
                    alert_deployment,
                    "ensemble changed",
                    f"Was: {was_text}\nNow: {now_text}",
                    severity="notice",
                )

        status = "not_modified" if not_modified else ("updated" if content_changed else "unchanged")
        return {
            "ok": not problems,
            "status": status,
            "refreshed": True,
            "changed": content_changed,
            "not_modified": not_modified,
            "membership_changed": membership_changed,
            "snapshot": latest_day.isoformat(),
            "checked_at": fetch_res.get("checked_at", now),
            "age_sec": 0.0,
            "problems": problems,
            "omitted": omitted,
            "added": added,
            "skipped": skipped,
            "warning": None,
        }


def refresh(*, snapshot_dir=None, lock_path=None, k=panel.PANEL_K, rule=panel.DEFAULT_RULE,
            half_life=panel.ECI_WEIGHT_HALF_LIFE, alert_deployment=DEFAULT_DEPLOYMENT,
            auto_path=None, fetch_fn=None, autoreg_fn=None, notify_fn=None,
            held=None, env=None, max_age_sec=0.0):
    """Refresh the shared ECI snapshot, auto-register new models, and emit a change notice.

    Returns 0 when the panel is seated and ready, or 1 when fetching failed or
    a keyed top-k model cannot be run.
    """
    if env is None and held is None:
        keys.load_keys()

    send_alert = notify_fn or alert.send

    with _panel_lock(lock_path, snapshot_dir=snapshot_dir):
        if max_age_sec and max_age_sec > 0.0:
            fresh, _ = is_fresh(snapshot_dir=snapshot_dir, max_age_sec=max_age_sec)
            effective_held = held
            if effective_held is None and env is not None:
                effective_held = lambda provider: bool(env.get(keys.KEY_FOR.get(provider, "")))
            if fresh and not _has_unrunnable_keyed(
                k, snapshot_dir, auto_path, rule=rule, half_life=half_life, held=effective_held, env=env,
            ):
                curr_labels, _ = _snapshot_panel(
                    k, snapshot_dir, auto_path, rule=rule, half_life=half_life, held=effective_held, env=env,
                )
                print(f"panel: {', '.join(curr_labels or ())}")
                return 0

        prev_labels, prev_summary = _snapshot_panel(
            k, snapshot_dir, auto_path, rule=rule, half_life=half_life, held=held, env=env,
        )

        try:
            fetch_res = _invoke_fetch(
                fetch_fn,
                snapshot_dir=snapshot_dir,
                today=None,
                timeout=60,
                now_fn=time.time,
            )
        except Exception as exc:
            print(f"ECI fetch failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            send_alert(
                alert_deployment,
                "ECI fetch failed",
                "The forecast job has stopped. Check https://epoch.ai/data/eci_scores.csv",
                severity="notice",
            )
            return 1

        _, path = eci.latest(snapshot_dir)
        ranked = eci.ranked(path, snapshot_dir)
        table = panel.models(auto_path, snapshot_dir)
        effective_held = held
        if effective_held is None and env is not None:
            effective_held = lambda provider: bool(env.get(keys.KEY_FOR.get(provider, "")))
        pre_check = panel.validate_ensemble_keys(
            ranked, table, k, path.name, rule=rule, half_life=half_life, held=effective_held, env=env,
        )
        added, skipped = [], []
        if pre_check["unrunnable_with_key"] or fetch_res.get("changed") or autoreg_fn is not None:
            try:
                if autoreg_fn is not None:
                    added, skipped = autoreg_fn(k=k, snapshot_dir=snapshot_dir, path=auto_path, rule=rule)
                else:
                    added, skipped = autoreg.resolve(k=k, snapshot_dir=snapshot_dir, path=auto_path, rule=rule)
            except Exception as exc:
                print(f"WARN: fri_forecaster.autoreg failed ({type(exc).__name__}: {exc})", file=sys.stderr)
                added, skipped = [], []

        for m in added:
            route = m.get("model") or m.get("litellm_id")
            print(f"added {m['epoch_name']} as {route} (family {m.get('family')}, color {m.get('color')})")
        for name, why in skipped:
            print(f"skipped {name}: {why}", file=sys.stderr)

        _, path = eci.latest(snapshot_dir)
        ranked = eci.ranked(path, snapshot_dir)
        table = panel.models(auto_path, snapshot_dir)
        problems, omitted = panel.unseated(ranked, table, k, path.name, held=effective_held, rule=rule)
        for note in omitted:
            print(f"NOTE: {note}", file=sys.stderr)
        if omitted:
            check = panel.validate_ensemble_keys(
                ranked, table, k, path.name, rule=rule, half_life=half_life, held=held, env=env,
            )
            if check["missing_keys"]:
                body = panel.format_missing_keys(check["missing_keys"], path.name)
                send_alert(alert_deployment, "missing API key for ensemble", body, severity="page")

        if problems:
            print("FATAL: the ensemble cannot be seated, and no other model stands in: "
                  + "\n".join(problems))
            return 1

        curr_labels, curr_summary = _snapshot_panel(
            k, snapshot_dir, auto_path, rule=rule, half_life=half_life, held=held, env=env,
        )
        panel_text = ", ".join(curr_labels or ())
        print(f"panel: {panel_text}")

        if prev_labels and curr_labels and set(curr_labels) != set(prev_labels):
            was_text = prev_summary or ", ".join(prev_labels)
            now_text = curr_summary or panel_text
            send_alert(
                alert_deployment,
                "ensemble changed",
                f"Was: {was_text}\nNow: {now_text}",
                severity="notice",
            )

        return 0


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="python -m fri_forecaster.panel_refresh",
        description="Refresh the shared Epoch ECI snapshot, auto-register new Rule B models, and emit change notices.",
    )
    ap.add_argument("--dir", dest="snapshot_dir", help="ECI snapshot directory (default: $FORECASTER_ECI_DIR)")
    ap.add_argument("--lock", dest="lock_path", help="Panel lock path (default: $FORECASTER_PANEL_LOCK)")
    ap.add_argument("--deployment", default=DEFAULT_DEPLOYMENT,
                    help=f"Alert deployment tag (default: {DEFAULT_DEPLOYMENT!r})")
    ap.add_argument("--rule", choices=(panel.RULE_LAB, panel.RULE_FAMILY), default=panel.DEFAULT_RULE,
                    help="Panel selection rule (default: one_per_lab / Rule B)")
    ap.add_argument("--half-life", type=float, default=panel.ECI_WEIGHT_HALF_LIFE,
                    help="ECI-gap weight half-life H (default: 5.0)")
    ap.add_argument("--if-stale", dest="max_age_sec", type=float, default=0.0,
                    help="Skip remote check if snapshot was verified within this many seconds (default: 0 = always check)")
    ap.add_argument("k", nargs="?", type=int, default=panel.PANEL_K, help="Panel size (default: 4)")
    args = ap.parse_args(argv)
    return refresh(
        snapshot_dir=args.snapshot_dir,
        lock_path=args.lock_path,
        k=args.k,
        rule=args.rule,
        half_life=args.half_life,
        alert_deployment=args.deployment,
        max_age_sec=max(0.0, args.max_age_sec),
    )


if __name__ == "__main__":
    sys.exit(main())
