"""Shared fri_forecaster.autoreg tests (independent of AIRO / redlines)."""
import csv
from datetime import date
import json

import pytest

from fri_forecaster import autoreg, panel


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
    return day, path


INDEX = [
    ("Claude Opus 5.5", 167.33, "Anthropic"),
    ("GPT-6 Astra", 166.45, "OpenAI"),
    ("GPT-6.1 Sol", 166.09, "OpenAI"),
    ("Gemini 4 Neon", 165.50, "Google DeepMind"),
    ("Grok 4.20", 164.10, "xAI"),
]


def test_shared_autoreg_resolve_writes_both_model_and_litellm_id(tmp_path):
    snap = _write_snapshot(tmp_path, date(2026, 12, 10), INDEX)
    out = tmp_path / "auto_models.json"
    probed = []
    added, skipped = autoreg.resolve(
        snapshot=snap,
        snapshot_dir=tmp_path,
        path=out,
        lister=lambda p: ["gemini-3.1-pro", "gemini-4-neon", "gemini-4-neon-mini"],
        prober=lambda i: probed.append(i) or {"ok": True, "effort": "high"},
    )
    assert skipped == []
    assert [m["epoch_name"] for m in added] == ["Gemini 4 Neon"]
    entry = added[0]
    assert entry["model"] == "gemini/gemini-4-neon"
    assert entry["litellm_id"] == "gemini/gemini-4-neon"
    assert entry["color"] in autoreg.SPARE_COLORS
    assert probed == ["gemini/gemini-4-neon"]
    assert json.loads(out.read_text(encoding="utf-8")) == added
    # fri_forecaster.panel.models() picks up the newly registered row automatically.
    loaded = panel.models(snapshot_dir=tmp_path)
    assert any(m["epoch_name"] == "Gemini 4 Neon" and m["model"] == "gemini/gemini-4-neon" for m in loaded)


def test_shared_autoreg_probe_runs_through_fri_forecaster_harness(tmp_path, monkeypatch):
    monkeypatch.setenv("FORECASTER_PROBE_DIR", str(tmp_path))
    seen = {}

    def fake_run(**kw):
        seen.update(kw)
        ans = {"forecasts": [{"question_id": "ping", "horizon": "0"}]} if kw["model"] != "openai/broken" else {}
        return {"rc": 0, "answer": ans, "evidence": [], "fatal": None}

    from fri_forecaster import harness
    monkeypatch.setattr(harness, "run", fake_run)

    assert autoreg.probe("openai/responses/gpt-6.1-sol") == {"ok": True, "effort": "xhigh"}
    assert seen["model"] == "openai/gpt-6.1-sol"
    assert seen["allowed_keys"] == ["ping|0"]
    assert seen["max_turns"] == 2
    assert seen["research_tools"] == ()

    bad = autoreg.probe("openai/broken")
    assert bad["ok"] is False
    assert "submit_forecast not called" in bad["error"]


def test_shared_autoreg_check_prints_json_and_leaves_dir_untouched(tmp_path, monkeypatch, capsys):
    existing = tmp_path / "auto_models.json"
    existing.write_text("[]\n", encoding="utf-8")
    before = existing.read_bytes()

    def fake_fetch(today, snapshot_dir):
        assert snapshot_dir != tmp_path
        return _write_snapshot(snapshot_dir, today, INDEX)[1]

    report, skipped, problems = autoreg.check(
        today=date(2026, 12, 10),
        snapshot_dir=tmp_path,
        fetch=fake_fetch,
        lister=lambda p: ["gemini-4-neon"],
        prober=lambda i: {"ok": True, "effort": "high"},
        held=lambda prov: True,
    )
    assert report == {
        "ok": True,
        "dry_run": False,
        "snapshot": "2026-12-10",
        "panel": ["Claude Opus 5.5", "GPT-6 Astra", "Gemini 4 Neon", "Grok 4.20"],
        "new": [{"model": "Gemini 4 Neon", "id": "gemini/gemini-4-neon"}],
        "omitted": [],
        "errors": [],
    }
    assert skipped == []
    assert problems == []
    assert existing.read_bytes() == before

    # CLI --check prints one JSON line {"probe": ...}
    monkeypatch.setattr(autoreg.keys, "load_keys", lambda: [])
    monkeypatch.setattr(autoreg, "check", lambda dry_run=False, snapshot_dir=None: (report, [], []))
    assert autoreg.main(["--dir", str(tmp_path), "--check"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1 and json.loads(lines[0]) == {"probe": report}

    # CLI --k and --rule forward cleanly to resolve().
    seen = {}
    monkeypatch.setattr(autoreg, "resolve", lambda **kw: seen.update(kw) or ([], []))
    assert autoreg.main(["--dir", str(tmp_path), "--k", "6", "--rule", "one_per_family", "--dry-run"]) == 0
    assert seen == {"dry_run": True, "snapshot_dir": str(tmp_path), "k": 6, "rule": "one_per_family"}
