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
        for row in rows:
            name, score, org = row[0], row[1], row[2]
            acc = row[3] if len(row) > 3 else "API access"
            grp = row[4] if len(row) > 4 else "Closed weights"
            w.writerow([name, name, score, score - 3, score + 4, "2026-11-01", org,
                        "United States of America", acc, grp, ""])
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


def test_autoreg_skips_gated_unavailable_and_discovers_next_eci_model(tmp_path):
    index = [
        ("GPT-Ada", 177.39, "OpenAI", "Limited access", "Other"),
        ("GPT-6.4 Astra", 175.00, "OpenAI", "API access", "Closed weights"),
        ("Claude Opus 5.5", 172.00, "Anthropic", "API access", "Closed weights"),
        ("Gemini 3.1 Pro", 168.00, "Google DeepMind", "API access", "Closed weights"),
        ("Grok 4.20", 164.00, "xAI", "API access", "Closed weights"),
    ]
    snap = _write_snapshot(tmp_path, date(2026, 12, 22), index)
    out = tmp_path / "auto_models.json"
    probed = []

    added, skipped = autoreg.resolve(
        snapshot=snap,
        snapshot_dir=tmp_path,
        path=out,
        lister=lambda p: ["gpt-6.4-astra", "gpt-6.3-astra"],
        prober=lambda i: probed.append(i) or {"ok": True, "effort": "xhigh"},
    )
    assert [m["epoch_name"] for m in added] == ["GPT-6.4 Astra"]
    assert probed == ["openai/responses/gpt-6.4-astra"]
    assert len(skipped) == 1
    assert skipped[0][0] == "GPT-Ada"
    assert skipped[0][1].code == "no_match"
    assert "gated: Limited access" in skipped[0][1]

    # End-to-end check() reports ok=True and seats GPT-6.4 Astra.
    report, _, problems = autoreg.check(
        today=date(2026, 12, 22),
        snapshot_dir=tmp_path,
        fetch=lambda today, snapshot_dir: _write_snapshot(snapshot_dir, today, index)[1],
        lister=lambda p: ["gpt-6.4-astra"],
        prober=lambda i: {"ok": True, "effort": "xhigh"},
        held=lambda prov: True,
    )
    assert report["ok"] is True
    assert report["errors"] == []
    assert report["panel"] == ["GPT-6.4 Astra", "Claude Opus 5.5", "Gemini 3.1 Pro", "Grok 4.20"]
    assert problems == []


def test_autoreg_promotes_gated_model_when_available_on_key(tmp_path):
    index = [
        ("GPT-Ada", 177.39, "OpenAI", "Limited access", "Other"),
        ("GPT-6.4 Astra", 175.00, "OpenAI", "API access", "Closed weights"),
        ("Claude Opus 5.5", 172.00, "Anthropic", "API access", "Closed weights"),
        ("Gemini 3.1 Pro", 168.00, "Google DeepMind", "API access", "Closed weights"),
        ("Grok 4.20", 164.00, "xAI", "API access", "Closed weights"),
    ]
    snap = _write_snapshot(tmp_path, date(2026, 12, 22), index)
    out = tmp_path / "auto_models.json"
    probed = []

    added, skipped = autoreg.resolve(
        snapshot=snap,
        snapshot_dir=tmp_path,
        path=out,
        lister=lambda p: ["gpt-ada", "gpt-6.4-astra"],
        prober=lambda i: probed.append(i) or {"ok": True, "effort": "xhigh"},
    )
    assert [m["epoch_name"] for m in added] == ["GPT-Ada"]
    assert probed == ["openai/responses/gpt-ada"]
    assert skipped == []


def test_autoreg_does_not_fall_through_broken_ga_model(tmp_path):
    index = [
        ("GPT-Ada", 177.39, "OpenAI", "Limited access", "Other"),
        ("GPT-6.4 Astra", 175.00, "OpenAI", "API access", "Closed weights"),
        ("GPT-6 Astra", 170.00, "OpenAI", "API access", "Closed weights"),
        ("Claude Opus 5.5", 172.00, "Anthropic", "API access", "Closed weights"),
        ("Gemini 3.1 Pro", 168.00, "Google DeepMind", "API access", "Closed weights"),
        ("Grok 4.20", 164.00, "xAI", "API access", "Closed weights"),
    ]
    report, skipped, problems = autoreg.check(
        today=date(2026, 12, 22),
        snapshot_dir=tmp_path,
        fetch=lambda today, snapshot_dir: _write_snapshot(snapshot_dir, today, index)[1],
        lister=lambda p: [],
        prober=lambda i: {"ok": True, "effort": "xhigh"},
        held=lambda prov: True,
    )
    assert report["ok"] is False
    assert report["errors"] == [{"model": "GPT-6.4 Astra", "reason": "no_match"}]
    assert len(problems) == 1 and "GPT-6.4 Astra" in problems[0]
    assert "GPT-6 Astra" not in report["panel"]
