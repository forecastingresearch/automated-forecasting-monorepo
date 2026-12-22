"""Shared fri_forecaster.panel_refresh tests (symmetric across AIRO, RSI, EEAI, ForecastBench)."""
import csv
from datetime import date
import json
import threading
import time

from fri_forecaster import eci, panel, panel_refresh


def _write_snapshot(directory, day, rows):
    path = directory / f"epoch_capabilities_index_{day.isoformat()}.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Model", "Display name", "eci", "eci_ci_low", "eci_ci_high", "date",
                    "Organization", "Country (of organization)", "Model accessibility",
                    "Accessibility group", "model_versions"])
        for row in rows:
            name, score, org = row[0], row[1], row[2]
            acc = row[3] if len(row) > 3 else "API access"
            grp = row[4] if len(row) > 4 else "Closed weights"
            w.writerow([name, name, score, score - 3, score + 4, "2026-11-01", org,
                        "United States of America", acc, grp, ""])
    return path


ALL_KEYS = {
    "ANTHROPIC_API_KEY": "sk-ant",
    "OPENAI_API_KEY": "sk-oai",
    "GEMINI_API_KEY": "sk-gem",
    "XAI_API_KEY": "sk-xai",
}

SNAP_DAY1 = [
    ("Claude Opus 5.5", 170.0, "Anthropic"),
    ("GPT-6 Astra", 168.0, "OpenAI"),
    ("Gemini 3.1 Pro", 166.0, "Google DeepMind"),
    ("Grok 4.20", 164.0, "xAI"),
]

SNAP_DAY2_SWAPPED = [
    ("Claude Opus 5.5", 170.0, "Anthropic"),
    ("Gemini 3.1 Pro", 168.5, "Google DeepMind"),
    ("GPT-6 Astra", 167.0, "OpenAI"),
    ("Grok 4.20", 164.0, "xAI"),
]

SNAP_DAY2_WEIGHT_DRIFT_ONLY = [
    ("Claude Opus 5.5", 170.5, "Anthropic"),
    ("GPT-6 Astra", 167.8, "OpenAI"),
    ("Gemini 3.1 Pro", 166.2, "Google DeepMind"),
    ("Grok 4.20", 163.9, "xAI"),
]

SNAP_DAY2_MEMBER_REPLACED = [
    ("Claude Fable 5.1", 171.0, "Anthropic"),
    ("GPT-6 Astra", 168.0, "OpenAI"),
    ("Gemini 3.1 Pro", 166.0, "Google DeepMind"),
    ("Grok 4.20", 164.0, "xAI"),
]

SNAP_DAY2_MEMBER_LEFT = [
    ("Claude Opus 5.5", 170.0, "Anthropic"),
    ("GPT-6 Astra", 168.0, "OpenAI"),
    ("Gemini 3.1 Pro", 166.0, "Google DeepMind"),
    ("Muse Wonder", 165.0, "Meta"),
    ("Grok 4.20", 164.0, "xAI"),
]


def test_unchanged_panel_emits_no_alert(tmp_path, capsys):
    _write_snapshot(tmp_path, date(2026, 12, 10), SNAP_DAY1)
    sent = []
    rc = panel_refresh.refresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 11), SNAP_DAY1),
        autoreg_fn=lambda **kw: ([], []),
        notify_fn=lambda *a, **kw: sent.append((a, kw)) or 1,
    )
    assert rc == 0
    assert sent == []
    assert "panel: Opus 5.5, GPT-6 Astra, Gemini 3.1 Pro, Grok 4.20" in capsys.readouterr().out


def test_changed_membership_emits_once_under_panel_deployment_with_weights(tmp_path, capsys):
    _write_snapshot(tmp_path, date(2026, 12, 10), SNAP_DAY1)
    sent = []

    def notify(deployment, title, message, severity="page", **kw):
        sent.append((deployment, title, message, severity))
        return 1

    # First caller (e.g. RSI at Fri 02:00 UTC) fetches a membership change (Opus 5.5 -> Fable 5.1)
    # and emits ONE `panel` notice with % weights.
    rc = panel_refresh.refresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 11), SNAP_DAY2_MEMBER_REPLACED),
        autoreg_fn=lambda **kw: ([], []),
        notify_fn=notify,
    )
    assert rc == 0
    assert "panel: Fable 5.1, GPT-6 Astra, Gemini 3.1 Pro, Grok 4.20" in capsys.readouterr().out
    assert len(sent) == 1
    dep, title, msg, severity = sent[0]
    assert dep == "panel"
    assert title == "ensemble changed"
    assert severity == "notice"
    was_line, now_line = msg.splitlines()
    assert was_line.startswith("Was: Opus 5.5 (") and "%)" in was_line
    assert "GPT-6 Astra (" in was_line and "Gemini 3.1 Pro (" in was_line and "Grok 4.20 (" in was_line
    assert now_line.startswith("Now: Fable 5.1 (") and "%)" in now_line
    assert "Opus 5.5" not in now_line
    assert "GPT-6 Astra (" in now_line and "Gemini 3.1 Pro (" in now_line and "Grok 4.20 (" in now_line

    # Second caller (e.g. AIRO at Fri 12:00 UTC) sees the already-updated snapshot and emits NOTHING.
    sent.clear()
    rc2 = panel_refresh.refresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 11), SNAP_DAY2_MEMBER_REPLACED),
        autoreg_fn=lambda **kw: ([], []),
        notify_fn=notify,
    )
    assert rc2 == 0
    assert sent == []


def test_member_leaving_emits_ensemble_changed_with_weights(tmp_path):
    """When an unkeyed lab pushes a keyed model out of top-k, the seated set shrinks and warns."""
    _write_snapshot(tmp_path, date(2026, 12, 10), SNAP_DAY1)
    sent = []

    def notify(deployment, title, message, severity="page", **kw):
        sent.append((deployment, title, message, severity))
        return 1

    rc = panel_refresh.refresh(
        snapshot_dir=tmp_path,
        env=ALL_KEYS,  # no META_API_KEY, so Muse Wonder is omitted and Grok 4.20 leaves the seated panel
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 11), SNAP_DAY2_MEMBER_LEFT),
        autoreg_fn=lambda **kw: ([], []),
        notify_fn=notify,
    )
    assert rc == 0
    ens = [item for item in sent if item[1] == "ensemble changed"]
    assert len(ens) == 1
    dep, title, msg, severity = ens[0]
    assert dep == "panel" and severity == "notice"
    was_line, now_line = msg.splitlines()
    assert "Grok 4.20 (" in was_line and "%)" in was_line
    assert "Grok 4.20" not in now_line and "%)" in now_line


def test_rank_swap_among_same_models_updates_panel_without_warning(tmp_path, capsys):
    _write_snapshot(tmp_path, date(2026, 12, 10), SNAP_DAY1)
    before_members, _ = panel.panel(snapshot_dir=tmp_path, env=ALL_KEYS, warn=False, require_keys=True)
    before_weights = {m["label"]: m["weight"] for m in before_members}

    sent = []
    rc = panel_refresh.refresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 11), SNAP_DAY2_SWAPPED),
        autoreg_fn=lambda **kw: ([], []),
        notify_fn=lambda *a, **kw: sent.append((a, kw)) or 1,
    )
    assert rc == 0
    assert sent == []
    assert "panel: Opus 5.5, Gemini 3.1 Pro, GPT-6 Astra, Grok 4.20" in capsys.readouterr().out

    # Updated snapshot, rank order, and ECI weights are still persisted and applied normally.
    after_members, prov = panel.panel(snapshot_dir=tmp_path, env=ALL_KEYS, warn=False, require_keys=True)
    assert prov["snapshot"] == "2026-12-11"
    assert [m["label"] for m in after_members] == ["Opus 5.5", "Gemini 3.1 Pro", "GPT-6 Astra", "Grok 4.20"]
    after_weights = {m["label"]: m["weight"] for m in after_members}
    assert after_weights["Gemini 3.1 Pro"] > after_weights["GPT-6 Astra"]
    assert after_weights["Gemini 3.1 Pro"] > before_weights["Gemini 3.1 Pro"]
    assert after_weights["GPT-6 Astra"] < before_weights["GPT-6 Astra"]


def test_weight_drift_without_membership_change_updates_weights_and_emits_nothing(tmp_path):
    _write_snapshot(tmp_path, date(2026, 12, 10), SNAP_DAY1)
    before_members, _ = panel.panel(snapshot_dir=tmp_path, env=ALL_KEYS, warn=False, require_keys=True)
    before_weights = {m["label"]: m["weight"] for m in before_members}

    sent = []
    rc = panel_refresh.refresh(
        snapshot_dir=tmp_path,
        env=ALL_KEYS,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 11), SNAP_DAY2_WEIGHT_DRIFT_ONLY),
        autoreg_fn=lambda **kw: ([], []),
        notify_fn=lambda *a, **kw: sent.append((a, kw)) or 1,
    )
    assert rc == 0
    assert sent == []

    after_members, prov = panel.panel(snapshot_dir=tmp_path, env=ALL_KEYS, warn=False, require_keys=True)
    assert prov["snapshot"] == "2026-12-11"
    after_weights = {m["label"]: m["weight"] for m in after_members}
    assert after_weights["Opus 5.5"] > before_weights["Opus 5.5"]


def test_fetch_failure_sends_notice_and_exits_nonzero(tmp_path, capsys):
    _write_snapshot(tmp_path, date(2026, 12, 10), SNAP_DAY1)
    sent = []

    def boom(snapshot_dir):
        raise OSError("network timeout")

    rc = panel_refresh.refresh(
        snapshot_dir=tmp_path,
        env=ALL_KEYS,
        fetch_fn=boom,
        autoreg_fn=lambda **kw: ([], []),
        notify_fn=lambda dep, title, msg, severity="page": sent.append((dep, title, severity)) or 1,
    )
    assert rc == 1
    assert "panel:" not in capsys.readouterr().out
    assert sent == [("panel", "ECI fetch failed", "notice")]


def test_unrunnable_keyed_top_model_fails_hard(tmp_path, capsys):
    _write_snapshot(tmp_path, date(2026, 12, 10), SNAP_DAY1)
    with_unknown = [
        ("Claude Opus 5.5", 170.0, "Anthropic"),
        ("GPT-6 Astra", 168.0, "OpenAI"),
        ("Gemini 9 Unregistered", 167.0, "Google DeepMind"),
        ("Grok 4.20", 164.0, "xAI"),
    ]
    sent = []
    rc = panel_refresh.refresh(
        snapshot_dir=tmp_path,
        env=ALL_KEYS,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 11), with_unknown),
        autoreg_fn=lambda **kw: ([], [("Gemini 9 Unregistered", "no match")]),
        notify_fn=lambda dep, title, msg, severity="page": sent.append((dep, title, severity)) or 1,
    )
    assert rc == 1
    out = capsys.readouterr().out
    assert "FATAL: the ensemble cannot be seated" in out
    assert "Gemini 9 Unregistered" in out
    assert "panel:" not in out
    assert sent == []


def test_unrunnable_keyed_model_with_missing_key_never_emits_ensemble_changed(tmp_path, capsys):
    _write_snapshot(tmp_path, date(2026, 12, 10), SNAP_DAY1)
    three_keys = {k: v for k, v in ALL_KEYS.items() if k != "XAI_API_KEY"}
    with_unknown = [
        ("Claude Opus 5.5", 170.0, "Anthropic"),
        ("GPT-6 Astra", 168.0, "OpenAI"),
        ("Gemini 9 Unregistered", 167.0, "Google DeepMind"),
        ("Grok 4.20", 164.0, "xAI"),
    ]
    sent = []
    rc = panel_refresh.refresh(
        snapshot_dir=tmp_path,
        env=three_keys,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 11), with_unknown),
        autoreg_fn=lambda **kw: ([], [("Gemini 9 Unregistered", "no match")]),
        notify_fn=lambda dep, title, msg, severity="page": sent.append((dep, title, severity)) or 1,
    )
    assert rc == 1
    assert not any(title == "ensemble changed" for _, title, _ in sent)
    assert any(dep == "panel" and title == "missing API key for ensemble" and sev == "page"
               for dep, title, sev in sent)


def test_missing_lab_key_emits_page_and_continues_on_keyed_subset(tmp_path, capsys):
    _write_snapshot(tmp_path, date(2026, 12, 10), SNAP_DAY1)
    three_keys = {k: v for k, v in ALL_KEYS.items() if k != "XAI_API_KEY"}
    sent = []
    rc = panel_refresh.refresh(
        snapshot_dir=tmp_path,
        env=three_keys,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 11), SNAP_DAY1),
        autoreg_fn=lambda **kw: ([], []),
        notify_fn=lambda dep, title, msg, severity="page": sent.append((dep, title, msg, severity)) or 1,
    )
    assert rc == 0
    assert any(dep == "panel" and title == "missing API key for ensemble" and sev == "page"
               for dep, title, _, sev in sent)
    assert "NOTE:" in capsys.readouterr().err


def test_panel_refresh_writes_alerts_file_channel_end_to_end(tmp_path, monkeypatch):
    """End-to-end check with fri_forecaster.alert file channel and production.parse_ensemble_change."""
    alerts_log = tmp_path / "alerts.jsonl"
    alerts_cfg = tmp_path / "alerts.json"
    alerts_cfg.write_text(json.dumps({"channels": [{"kind": "file", "path": str(alerts_log)}]}), encoding="utf-8")
    monkeypatch.setenv("FRI_ALERTS_FILE", str(alerts_cfg))
    _write_snapshot(tmp_path, date(2026, 12, 10), SNAP_DAY1)
    rc = panel_refresh.refresh(
        snapshot_dir=tmp_path,
        env=ALL_KEYS,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 11), SNAP_DAY2_MEMBER_REPLACED),
        autoreg_fn=lambda **kw: ([], []),
    )
    assert rc == 0
    entries = [json.loads(line) for line in alerts_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(entries) == 1
    assert entries[0]["deployment"] == "panel"
    assert entries[0]["severity"] == "notice"
    assert entries[0]["title"] == "ensemble changed"
    assert entries[0]["message"].startswith("Was: Opus 5.5 (")
    assert "\nNow: Fable 5.1 (" in entries[0]["message"]
    assert "%)" in entries[0]["message"]


def test_ensure_fresh_cache_hit_and_ttl_expiry(tmp_path):
    """Fresh cache hit does zero network calls or autoreg probes; stale TTL triggers conditional refresh."""
    today = date(2026, 12, 16)
    snap = _write_snapshot(tmp_path, today, SNAP_DAY1)
    eci.save_freshness(
        {
            "checked_at": 1000.0,
            "etag": '"e1"',
            "sha256": eci._sha256_file(snap),
            "snapshot_date": today.isoformat(),
            "snapshot_file": snap.name,
            "url": eci.SCORES_URL,
            "not_modified": False,
        },
        snapshot_dir=tmp_path,
    )

    fetches = []
    autoregs = []

    def fake_fetch(snapshot_dir):
        fetches.append(snapshot_dir)
        return {
            "path": snap,
            "day": today,
            "changed": False,
            "not_modified": True,
            "etag": '"e1"',
            "sha256": eci._sha256_file(snap),
            "checked_at": 1400.0,
        }

    # Within 300s TTL: zero fetch, zero autoreg.
    res_hit = panel_refresh.ensure_fresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        max_age_sec=300.0,
        today=today,
        now_fn=lambda: 1200.0,
        fetch_fn=fake_fetch,
        autoreg_fn=lambda **kw: autoregs.append(kw) or ([], []),
    )
    assert res_hit["status"] == "fresh"
    assert res_hit["refreshed"] is False
    assert fetches == []
    assert autoregs == []

    # Past 300s TTL with unchanged 304: 1 conditional fetch, ZERO autoreg probes.
    res_304 = panel_refresh.ensure_fresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        max_age_sec=300.0,
        today=today,
        now_fn=lambda: 1400.0,
        fetch_fn=fake_fetch,
        autoreg_fn=lambda **kw: autoregs.append(kw) or ([], []),
    )
    assert res_304["status"] == "not_modified"
    assert res_304["refreshed"] is True
    assert res_304["changed"] is False
    assert len(fetches) == 1
    assert autoregs == []


def test_ensure_fresh_single_flight_concurrent_lock(tmp_path):
    """Concurrent callers on a stale snapshot serialize and execute exactly ONE fetch."""
    today = date(2026, 12, 16)
    _write_snapshot(tmp_path, date(2026, 12, 15), SNAP_DAY1)

    fetch_count = 0
    fetch_lock = threading.Lock()
    barrier = threading.Barrier(6)
    results = []
    errors = []

    def slow_fetch(snapshot_dir):
        nonlocal fetch_count
        time.sleep(0.08)
        with fetch_lock:
            fetch_count += 1
        return _write_snapshot(snapshot_dir, today, SNAP_DAY2_MEMBER_REPLACED)

    sent = []

    def worker():
        try:
            barrier.wait(timeout=5)
            res = panel_refresh.ensure_fresh(
                snapshot_dir=tmp_path,
                lock_path=tmp_path / "panel.lock",
                env=ALL_KEYS,
                max_age_sec=300.0,
                today=today,
                now_fn=lambda: 5000.0,
                fetch_fn=slow_fetch,
                autoreg_fn=lambda **kw: ([], []),
                notify_fn=lambda dep, title, msg, severity="page": sent.append((dep, title, severity)) or 1,
            )
            results.append(res)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == []
    assert len(results) == 6
    assert fetch_count == 1
    assert sum(1 for r in results if r["refreshed"]) == 1
    assert sum(1 for r in results if r["status"] == "fresh") == 5
    # Membership change alert emitted ONCE across all 6 concurrent callers.
    assert sent == [("panel", "ensemble changed", "notice")]


def test_ensure_fresh_fail_open_on_epoch_outage_with_cooldown(tmp_path):
    """Transient Epoch outage fails open to last good snapshot and honors cooldown."""
    panel_refresh._clear_failure_cooldown()
    _write_snapshot(tmp_path, date(2026, 12, 15), SNAP_DAY1)
    attempts = []

    def boom(snapshot_dir):
        attempts.append(snapshot_dir)
        raise OSError("Epoch 503 Service Unavailable")

    res1 = panel_refresh.ensure_fresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        max_age_sec=300.0,
        failure_cooldown_sec=60.0,
        fail_open=True,
        today=date(2026, 12, 16),
        now_fn=lambda: 1000.0,
        fetch_fn=boom,
    )
    assert res1["ok"] is True
    assert res1["status"] == "fail_open"
    assert res1["snapshot"] == "2026-12-15"
    assert "failing open" in res1["warning"]
    assert len(attempts) == 1

    # Immediate retry within 60s cooldown returns fail-open without hitting upstream again.
    res2 = panel_refresh.ensure_fresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        max_age_sec=300.0,
        failure_cooldown_sec=60.0,
        fail_open=True,
        today=date(2026, 12, 16),
        now_fn=lambda: 1020.0,
        fetch_fn=boom,
    )
    assert res2["status"] == "fail_open"
    assert len(attempts) == 1

    # After cooldown expires, retries upstream and recovers cleanly.
    res3 = panel_refresh.ensure_fresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        max_age_sec=300.0,
        failure_cooldown_sec=60.0,
        fail_open=True,
        today=date(2026, 12, 16),
        now_fn=lambda: 1100.0,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 16), SNAP_DAY1),
        autoreg_fn=lambda **kw: ([], []),
    )
    assert res3["ok"] is True
    assert res3["refreshed"] is True
    assert res3["snapshot"] == "2026-12-16"


def test_ensure_fresh_preserves_pr193_membership_only_warning(tmp_path):
    """Rank swaps and weight drift update silently; only membership changes emit panel notice."""
    _write_snapshot(tmp_path, date(2026, 12, 15), SNAP_DAY1)
    sent = []

    def notify(dep, title, msg, severity="page"):
        sent.append((dep, title, msg, severity))
        return 1

    # Rank swap among same 4 models -> ZERO alerts.
    res1 = panel_refresh.ensure_fresh(
        snapshot_dir=tmp_path,
        env=ALL_KEYS,
        max_age_sec=0.0,
        today=date(2026, 12, 16),
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 16), SNAP_DAY2_SWAPPED),
        autoreg_fn=lambda **kw: ([], []),
        notify_fn=notify,
    )
    assert res1["ok"] is True
    assert res1["membership_changed"] is False
    assert sent == []

    # Membership change (Opus 5.5 -> Fable 5.1) -> ONE notice under deployment='panel'.
    res2 = panel_refresh.ensure_fresh(
        snapshot_dir=tmp_path,
        env=ALL_KEYS,
        max_age_sec=0.0,
        today=date(2026, 12, 16),
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 16), SNAP_DAY2_MEMBER_REPLACED),
        autoreg_fn=lambda **kw: ([], []),
        notify_fn=notify,
    )
    assert res2["ok"] is True
    assert res2["membership_changed"] is True
    assert len(sent) == 1
    assert sent[0][0] == "panel"
    assert sent[0][1] == "ensemble changed"
    assert sent[0][3] == "notice"


def test_panel_refresh_flag_bypasses_explicit_historical_snapshot(tmp_path, monkeypatch):
    """panel.panel(..., snapshot=(day, path), refresh=True) never triggers a network refresh."""
    snap = _write_snapshot(tmp_path, date(2026, 12, 10), SNAP_DAY1)
    called = []
    monkeypatch.setattr(panel_refresh, "ensure_fresh", lambda **kw: called.append(kw))
    members, prov = panel.panel(
        snapshot=(date(2026, 12, 10), snap),
        snapshot_dir=tmp_path,
        env=ALL_KEYS,
        warn=False,
        refresh=True,
    )
    assert len(members) == 4
    assert called == []
    assert "freshness" not in prov


def test_ensure_fresh_fails_open_on_readonly_snapshot_dir(tmp_path):
    """If snapshot_dir cannot be written (e.g. systemd ReadOnlyPaths), fail open cleanly."""
    panel_refresh._clear_failure_cooldown()
    _write_snapshot(tmp_path, date(2026, 12, 15), SNAP_DAY1)

    def ro_fetch(snapshot_dir):
        raise PermissionError(13, "Read-only file system", str(snapshot_dir))

    res = panel_refresh.ensure_fresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        max_age_sec=300.0,
        fail_open=True,
        today=date(2026, 12, 16),
        now_fn=lambda: 9000.0,
        fetch_fn=ro_fetch,
    )
    assert res["ok"] is True
    assert res["status"] == "fail_open"
    assert res["snapshot"] == "2026-12-15"
    assert "PermissionError" in res["warning"]


def test_panel_refresh_true_updates_snapshot_and_records_freshness_provenance(tmp_path, monkeypatch):
    """panel.panel(..., refresh=True) invokes ensure_fresh and includes freshness metadata in provenance."""
    _write_snapshot(tmp_path, date(2026, 12, 15), SNAP_DAY1)
    today = date(2026, 12, 16)
    real_ensure = panel_refresh.ensure_fresh

    def wrapped(**kw):
        return real_ensure(
            **kw,
            today=today,
            fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, today, SNAP_DAY2_MEMBER_REPLACED),
            autoreg_fn=lambda **_: ([], []),
            notify_fn=lambda *a, **k: 1,
        )

    monkeypatch.setattr(panel_refresh, "ensure_fresh", wrapped)
    members, prov = panel.panel(
        snapshot_dir=tmp_path,
        env=ALL_KEYS,
        warn=False,
        require_keys=True,
        refresh=True,
        freshness_ttl_sec=300.0,
    )
    assert prov["snapshot"] == "2026-12-16"
    assert prov["freshness"]["refreshed"] is True
    assert prov["freshness"]["changed"] is True
    assert "Fable 5.1" in [m["label"] for m in members]


def test_ensure_fresh_autoreg_cooldown_prevents_unbounded_retries(tmp_path):
    """When autoreg leaves a keyed top-k model unrunnable, cooldown prevents re-running autoreg on every request."""
    panel_refresh._clear_failure_cooldown()
    today = date(2026, 12, 16)
    with_unknown = [
        ("Claude Opus 5.5", 170.0, "Anthropic"),
        ("GPT-6 Astra", 168.0, "OpenAI"),
        ("Gemini 9 Unregistered", 167.0, "Google DeepMind"),
        ("Grok 4.20", 164.0, "xAI"),
    ]
    _write_snapshot(tmp_path, date(2026, 12, 15), SNAP_DAY1)

    autoreg_calls = []

    def failing_autoreg(**kw):
        autoreg_calls.append(kw)
        return [], [("Gemini 9 Unregistered", "no match")]

    # First call fetches new snapshot and tries autoreg once (leaves model unrunnable).
    res1 = panel_refresh.ensure_fresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        max_age_sec=300.0,
        autoreg_cooldown_sec=300.0,
        today=today,
        now_fn=lambda: 1000.0,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, today, with_unknown),
        autoreg_fn=failing_autoreg,
    )
    assert res1["ok"] is False
    assert len(autoreg_calls) == 1

    # Repeated calls within cooldown MUST NOT re-spawn autoreg or probes.
    for ts in (1005.0, 1050.0, 1250.0):
        res_repeat = panel_refresh.ensure_fresh(
            snapshot_dir=tmp_path,
            lock_path=tmp_path / "panel.lock",
            env=ALL_KEYS,
            max_age_sec=300.0,
            autoreg_cooldown_sec=300.0,
            today=today,
            now_fn=lambda t=ts: t,
            fetch_fn=lambda snapshot_dir: (_ for _ in ()).throw(AssertionError("should not refetch within TTL")),
            autoreg_fn=failing_autoreg,
        )
        assert res_repeat["status"] == "fresh"
    assert len(autoreg_calls) == 1

    # Once autoreg cooldown expires (while still within a longer TTL), autoreg retries once.
    res_retry = panel_refresh.ensure_fresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        max_age_sec=600.0,
        autoreg_cooldown_sec=300.0,
        today=today,
        now_fn=lambda: 1350.0,
        fetch_fn=lambda snapshot_dir: (_ for _ in ()).throw(AssertionError("should not refetch within TTL")),
        autoreg_fn=failing_autoreg,
    )
    assert res_retry["ok"] is False
    assert len(autoreg_calls) == 2


def test_ensure_fresh_skips_autoreg_on_changed_csv_when_all_keyed_models_registered(tmp_path):
    """A changed ECI CSV whose top-k keyed models are already registered must NOT spawn autoreg_fn."""
    panel_refresh._clear_failure_cooldown()
    today = date(2026, 12, 16)
    _write_snapshot(tmp_path, date(2026, 12, 15), SNAP_DAY1)

    autoreg_calls = []
    res = panel_refresh.ensure_fresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        max_age_sec=300.0,
        today=today,
        now_fn=lambda: 2000.0,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, today, SNAP_DAY2_WEIGHT_DRIFT_ONLY),
        autoreg_fn=lambda **kw: autoreg_calls.append(kw) or ([], []),
    )
    assert res["ok"] is True
    assert res["changed"] is True
    assert autoreg_calls == []


def test_ensure_fresh_shared_panel_notice_uses_standard_panel_k(tmp_path):
    """Shared 'panel' change notice always tracks canonical PANEL_K (k=4), regardless of caller k."""
    panel_refresh._clear_failure_cooldown()
    today = date(2026, 12, 16)
    _write_snapshot(tmp_path, date(2026, 12, 15), SNAP_DAY1)

    # Seat #4 changes from Grok 4.20 to Muse Wonder (with META_API_KEY held), while seats #1-#2 stay identical.
    all_five_keys = {**ALL_KEYS, "META_API_KEY": "sk-meta"}
    sent = []

    def notify(dep, title, msg, severity="page"):
        sent.append((dep, title, msg, severity))
        return 1

    # Caller asks for k=2, yet the shared 'panel' notice MUST still report the top-4 membership change!
    res_k2 = panel_refresh.ensure_fresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        k=2,
        env=all_five_keys,
        max_age_sec=0.0,
        today=today,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, today, SNAP_DAY2_MEMBER_LEFT),
        notify_fn=notify,
    )
    assert res_k2["ok"] is True
    assert res_k2["membership_changed"] is True
    assert len(sent) == 1
    dep, title, msg, severity = sent[0]
    assert (dep, title, severity) == ("panel", "ensemble changed", "notice")
    was_line, now_line = msg.splitlines()
    assert "Grok 4.20 (" in was_line
    assert "Muse Wonder (" in now_line and "Grok 4.20" not in now_line

    # Caller asks for k=5 when only seat #5 changes (top-4 unchanged): shared 'panel' emits NOTHING.
    sent.clear()
    snap_seat5_changed = [
        ("Claude Opus 5.5", 170.0, "Anthropic"),
        ("GPT-6 Astra", 168.0, "OpenAI"),
        ("Gemini 3.1 Pro", 166.0, "Google DeepMind"),
        ("Muse Wonder", 165.0, "Meta"),
        ("DeepSeek-V3", 164.5, "DeepSeek"),
    ]
    res_k5 = panel_refresh.ensure_fresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        k=5,
        env={**all_five_keys, "DEEPSEEK_API_KEY": "sk-ds"},
        max_age_sec=0.0,
        today=today,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, today, snap_seat5_changed),
        notify_fn=notify,
    )
    assert res_k5["ok"] is True
    assert res_k5["membership_changed"] is False
    assert sent == []


def test_panel_refresh_skips_gated_unavailable_and_auto_promotes_when_enabled(tmp_path, capsys):
    """Gated GPT-Ada skips to GPT-6.3 Astra on refresh, then auto-promotes once access appears."""
    panel_refresh._clear_failure_cooldown()
    auto_path = tmp_path / panel.AUTO_MODELS
    auto_path.write_text(json.dumps([
        {"key": "gpt-6.3-astra", "family": "gpt-astra", "label": "GPT-6.3 Astra",
         "model": "openai/responses/gpt-6.3-astra", "litellm_id": "openai/responses/gpt-6.3-astra",
         "epoch_name": "GPT-6.3 Astra"},
    ]), encoding="utf-8")
    snap_with_ada = [
        ("GPT-Ada", 177.39, "OpenAI", "Limited access", "Other"),
        ("GPT-6.3 Astra", 174.75, "OpenAI", "API access", "Closed weights"),
        ("Claude Opus 5.5", 172.00, "Anthropic", "API access", "Closed weights"),
        ("Gemini 3.1 Pro", 168.00, "Google DeepMind", "API access", "Closed weights"),
        ("Grok 4.20", 164.00, "xAI", "API access", "Closed weights"),
    ]
    _write_snapshot(tmp_path, date(2026, 12, 21), snap_with_ada[1:])

    # Run 1: GPT-Ada enters ECI #1 as Limited access, not available on OpenAI key -> skips to GPT-6.3 Astra.
    sent = []
    autoreg_runs = []

    def autoreg_no_ada(**kw):
        autoreg_runs.append("no_ada")
        return [], [("GPT-Ada", "no single openai model id spells it (gated: Limited access; skipping to next ECI model)")]

    rc1 = panel_refresh.refresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 22), snap_with_ada),
        autoreg_fn=autoreg_no_ada,
        notify_fn=lambda dep, title, msg, severity="page": sent.append((dep, title, msg, severity)) or 1,
    )
    assert rc1 == 0
    assert autoreg_runs == ["no_ada"]
    captured = capsys.readouterr()
    assert "panel: GPT-6.3 Astra, Opus 5.5, Gemini 3.1 Pro, Grok 4.20" in captured.out
    assert "NOTE: skipped gated model GPT-Ada" in captured.err
    assert "seated GPT-6.3 Astra instead" in captured.err
    assert sent == []  # membership did not change (still GPT-6.3 Astra)

    # Run 2: Voyager enables GPT-Ada on our OpenAI key -> refresh invokes autoreg, promotes GPT-Ada,
    # and emits ONE `ensemble changed` notice.
    def autoreg_promote_ada(**kw):
        autoreg_runs.append("promote_ada")
        entries = json.loads(auto_path.read_text(encoding="utf-8"))
        ada_entry = {
            "key": "gpt-ada", "family": "gpt-ada", "label": "GPT-Ada",
            "model": "openai/responses/gpt-ada", "litellm_id": "openai/responses/gpt-ada",
            "epoch_name": "GPT-Ada",
        }
        auto_path.write_text(json.dumps(entries + [ada_entry]), encoding="utf-8")
        return [ada_entry], []

    rc2 = panel_refresh.refresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 23), snap_with_ada),
        autoreg_fn=autoreg_promote_ada,
        notify_fn=lambda dep, title, msg, severity="page": sent.append((dep, title, msg, severity)) or 1,
    )
    assert rc2 == 0
    assert autoreg_runs == ["no_ada", "promote_ada"]
    captured2 = capsys.readouterr()
    assert "panel: GPT-Ada, Opus 5.5, Gemini 3.1 Pro, Grok 4.20" in captured2.out
    assert len(sent) == 1
    assert sent[0][:2] == ("panel", "ensemble changed")
    was_line, now_line = sent[0][2].splitlines()
    assert "GPT-6.3 Astra (" in was_line
    assert "GPT-Ada (" in now_line and "GPT-6.3 Astra" not in now_line
