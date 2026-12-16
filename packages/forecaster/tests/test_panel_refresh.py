"""Shared fri_forecaster.panel_refresh tests (symmetric across AIRO, RSI, EEAI, ForecastBench)."""
import csv
from datetime import date
import json

from fri_forecaster import panel, panel_refresh


def _write_snapshot(directory, day, rows):
    path = directory / f"epoch_capabilities_index_{day.isoformat()}.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Model", "Display name", "eci", "eci_ci_low", "eci_ci_high", "date",
                    "Organization", "Country (of organization)", "Model accessibility",
                    "Accessibility group", "model_versions"])
        for name, score, org in rows:
            w.writerow([name, name, score, score - 3, score + 4, "2026-11-01", org,
                        "United States of America", "API access", "Closed weights", ""])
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
