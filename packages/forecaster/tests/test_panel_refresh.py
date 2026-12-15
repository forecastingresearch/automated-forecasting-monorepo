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


def test_changed_panel_emits_once_under_panel_deployment_with_weights(tmp_path, capsys):
    _write_snapshot(tmp_path, date(2026, 12, 10), SNAP_DAY1)
    sent = []

    def notify(deployment, title, message, severity="page", **kw):
        sent.append((deployment, title, message, severity))
        return 1

    # First caller (e.g. RSI at Fri 02:00 UTC) fetches the change and emits ONE `panel` notice.
    rc = panel_refresh.refresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 11), SNAP_DAY2_SWAPPED),
        autoreg_fn=lambda **kw: ([], []),
        notify_fn=notify,
    )
    assert rc == 0
    assert "panel: Opus 5.5, Gemini 3.1 Pro, GPT-6 Astra, Grok 4.20" in capsys.readouterr().out
    assert len(sent) == 1
    dep, title, msg, severity = sent[0]
    assert dep == "panel"
    assert title == "ensemble changed"
    assert severity == "notice"
    assert "Was: Opus 5.5 (" in msg and "GPT-6 Astra (" in msg
    assert "Now: Opus 5.5 (" in msg and "Gemini 3.1 Pro (" in msg
    was_line, now_line = msg.splitlines()
    assert was_line.index("GPT-6 Astra") < was_line.index("Gemini 3.1 Pro")
    assert now_line.index("Gemini 3.1 Pro") < now_line.index("GPT-6 Astra")

    # Second caller (e.g. AIRO at Fri 12:00 UTC) sees the already-updated snapshot and emits NOTHING.
    sent.clear()
    rc2 = panel_refresh.refresh(
        snapshot_dir=tmp_path,
        lock_path=tmp_path / "panel.lock",
        env=ALL_KEYS,
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 11), SNAP_DAY2_SWAPPED),
        autoreg_fn=lambda **kw: ([], []),
        notify_fn=notify,
    )
    assert rc2 == 0
    assert sent == []


def test_weight_drift_without_roster_or_order_change_emits_nothing(tmp_path):
    _write_snapshot(tmp_path, date(2026, 12, 10), SNAP_DAY1)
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
        fetch_fn=lambda snapshot_dir: _write_snapshot(snapshot_dir, date(2026, 12, 11), SNAP_DAY2_SWAPPED),
        autoreg_fn=lambda **kw: ([], []),
    )
    assert rc == 0
    entries = [json.loads(line) for line in alerts_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(entries) == 1
    assert entries[0]["deployment"] == "panel"
    assert entries[0]["severity"] == "notice"
    assert entries[0]["title"] == "ensemble changed"
    assert entries[0]["message"].startswith("Was: ")
    assert "\nNow: " in entries[0]["message"]
