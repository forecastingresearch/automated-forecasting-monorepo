"""Unit tests for packages/ops/stats_builder.py, publish_r2 publish-stats, and production hooks."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import pytest

OPS_DIR = Path(__file__).resolve().parents[1]
if str(OPS_DIR) not in sys.path:
    sys.path.insert(0, str(OPS_DIR))

import production as p  # noqa: E402
import publish_r2  # noqa: E402
import stats_builder  # noqa: E402


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_eeai_stats_parses_legacy_and_folder_runs_and_skips_synthetic(tmp_path):
    root = tmp_path / "eeai"
    results = root / "state/results"
    # Legacy single-file run
    _write_jsonl(results / "2026-11-11T2335Z.jsonl", [
        {
            "run_id": "2026-11-11T2335Z",
            "run_date": "2026-11-11",
            "instrument": "eeai-survey-v2",
            "label": "Opus 5.5",
            "model": "anthropic/claude-opus-5-5",
            "question_id": "gdp",
            "rationale": "SECRET_RATIONALE_DO_NOT_LEAK",
            "call": {
                "search": "exa",
                "prompt": "SECRET_PROMPT_DO_NOT_LEAK",
                "cost_usd": 5.25,
                "usage": [{"turns": 10, "input_tokens": 1000, "output_tokens": 2000, "cached_tokens": 50000,
                           "cost_usd": 5.25, "seconds": 400, "api_error": None}],
                "evidence": [{"tool": "web_search", "result": {"cost_usd": 0.014}},
                             {"tool": "read_page", "result": {"error": "timeout", "cost_usd": 0.004}}],
            },
        },
        {
            "run_id": "2026-11-11T2335Z",
            "run_date": "2026-11-11",
            "instrument": "eeai-survey-v2",
            "label": "Opus 5.5",
            "model": "anthropic/claude-opus-5-5",
            "question_id": "unemployment",
            "call": None,
        },
    ])
    # Folder-format run
    _write_jsonl(results / "2026-12-17T1600Z-direct/answers.jsonl", [
        {
            "run_id": "2026-12-17T1600Z-direct",
            "run_date": "2026-12-17",
            "instrument": "eeai-survey-v3",
            "label": "GPT-6.3 Astra",
            "model": "openai/responses/gpt-6.3-astra",
            "question_id": "gdp",
            "call": {
                "search": "perplexity-fast",
                "cost_usd": 1.50,
                "usage": [{"turns": 8, "input_tokens": 500, "output_tokens": 1200, "cached_tokens": 10000,
                           "cost_usd": 1.50, "seconds": 210, "unpriced_turns": 1}],
                "evidence": [{"tool": "web_search", "result": {"cost_usd": 0.001}}],
            },
        },
    ])
    # Synthetic run must be excluded
    _write_jsonl(results / "2026-12-18T0000Z-direct/answers.jsonl", [
        {"run_id": "2026-12-18T0000Z-direct", "run_date": "2026-12-18", "synthetic": True,
         "label": "Fake", "question_id": "gdp", "call": {"cost_usd": 999.0}},
    ])
    # Receipts including a failed run and a succeeded weekly forecast run
    _write_json(root / "runs/eeai-weekly-20261217.json", {
        "key": "eeai-weekly-20261217", "job": "eeai-weekly", "status": "succeeded",
        "started": "2026-12-17T16:00:02+00:00", "finished": "2026-12-17T16:12:02+00:00",
    })
    _write_json(root / "runs/eeai-economic-data-20261216.json", {
        "key": "eeai-economic-data-20261216", "job": "eeai-economic-data", "kind": "refresh",
        "status": "failed", "stage": "upstream", "error": "CalledProcessError",
        "started": "2026-12-16T15:15:02+00:00", "finished": "2026-12-16T15:15:12+00:00",
    })
    (root / "jobs-enabled").write_text("")
    _write_json(root / "current/code/packages/ops/jobs.json", [
        {"id": "eeai-economic-data", "dashboard": "eeai", "kind": "refresh", "daily_utc": "15:15"},
        {"id": "eeai-weekly", "dashboard": "eeai", "kind": "forecast", "weekly_utc": "Thu 16:00"},
        {"id": "rsi-weekly", "dashboard": "rsi", "kind": "forecast", "weekly_utc": "Fri 02:00"},
    ])
    _write_json(root / "current/site/release.json", {
        "release": "20261218T164213-0b46c98399fb", "commit": "a" * 40, "frontend_commit": "b" * 40,
    })

    now = datetime(2026, 12, 18, 18, 0, tzinfo=timezone.utc)
    stats = stats_builder.build_stats("eeai", root, now=now)
    dumped = json.dumps(stats)
    assert "SECRET_PROMPT_DO_NOT_LEAK" not in dumped
    assert "SECRET_RATIONALE_DO_NOT_LEAK" not in dumped

    assert stats["dashboard"] == "eeai"
    assert stats["summary"]["total_forecast_runs"] == 2
    assert stats["summary"]["total_llm_cost_usd"] == pytest.approx(6.75)
    assert stats["summary"]["total_search_cost_usd"] == pytest.approx(0.019)
    assert stats["summary"]["total_cost_usd"] == pytest.approx(6.769)
    assert stats["summary"]["mtd_cost_usd"] == pytest.approx(1.501)
    assert stats["summary"]["recent_failures_30d"] == 1
    assert len(stats["schedule"]["jobs"]) == 2
    assert stats["forecast_runs"][0]["run_id"] == "2026-12-17T1600Z-direct"
    assert stats["forecast_runs"][0]["duration_seconds"] == 720.0
    assert stats["forecast_runs"][0]["unpriced_turns"] == 1
    assert stats["forecast_runs"][1]["questions"] == 2
    assert stats["job_runs"][1]["status"] == "failed"
    assert stats["job_runs"][1]["stage"] == "upstream"


def test_rsi_stats_parses_paired_and_flat_runs_and_summary(tmp_path):
    root = tmp_path / "rsi"
    # Legacy paired run
    r1 = root / "state/results/20261120T020001.000000Z"
    _write_json(r1 / "plan.json", {
        "date": "2026-11-20", "search": "tavily", "conditions": ["fri-blocked", "full-web"],
        "members": [{"key": "m1", "label": "Model One", "model": "lab/m1"}],
    })
    for cond in ("fri-blocked", "full-web"):
        _write_json(r1 / cond / "m1.json", {
            "model": "lab/m1",
            "usage": {"cost_usd": 2.0, "input_tokens": 100, "output_tokens": 50, "cached_tokens": 1000, "turns": 5, "seconds": 120},
            "evidence": [{"tool": "web_search", "result": {"cost_usd": 0.005}}],
            "response": {"answers": {"q1": {}, "q2": {}}},
        })
    # Flat run + weekly summary
    r2 = root / "state/results/20261218T020003.000000Z"
    _write_json(r2 / "plan.json", {
        "date": "2026-12-18", "search": "exa", "web_access": "sees-last-forecast",
        "members": [{"key": "m2", "label": "Model Two", "model": "lab/m2"}],
    })
    _write_json(r2 / "m2.json", {
        "model": "lab/m2",
        "usage": {"cost_usd": 3.5, "input_tokens": 200, "output_tokens": 80, "cached_tokens": 2000, "turns": 7, "seconds": 250},
        "evidence": [{"tool": "web_search", "result": {"costDollars": {"total": 0.007}}}],
        "response": {"answers": {"q1": {}, "q2": {}, "q3": {}}},
    })
    _write_json(r2 / "weekly_summary.json", {
        "model": "anthropic/claude-opus-5-5",
        "usage": {"cost_usd": 0.25, "input_tokens": 500, "output_tokens": 300},
    })

    stats = stats_builder.build_stats("rsi", root, now=datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc))
    assert stats["summary"]["total_forecast_runs"] == 2
    assert stats["summary"]["total_llm_cost_usd"] == pytest.approx(7.75)
    assert stats["summary"]["total_search_cost_usd"] == pytest.approx(0.017)
    assert stats["forecast_runs"][0]["questions"] == 3
    assert stats["summary"]["active_panel"] == ["Model Two"]


def test_airo_stats_dedupes_call_ids_and_reads_integrity(tmp_path):
    root = tmp_path / "airo"
    _write_jsonl(root / "state/results/runs/2026-12-18T1200Z.jsonl", [
        {
            "date": "2026-12-18", "call_id": "c1", "label": "Muse Wonder", "condition": "independent",
            "question_id": "cat:ai",
            "usage": {"cost_usd": 1.25, "input_tokens": 1000, "output_tokens": 200, "cached_tokens": 5000,
                      "turns": 6, "harness": {"pi_model": "meta/muse-wonder-1.0", "seconds": 144}},
            "evidence": [{"tool": "web_search", "result": {"cost_usd": 0.007}}],
        },
        # Duplicate call_id row must not be double-counted
        {
            "date": "2026-12-18", "call_id": "c1", "label": "Muse Wonder", "condition": "independent",
            "question_id": "cat:bio",
            "usage": {"cost_usd": 1.25, "input_tokens": 1000, "output_tokens": 200, "cached_tokens": 5000, "turns": 6},
        },
    ])
    _write_json(root / "state/results/validation/latest-integrity.json", {
        "date": "2026-12-18", "passed_integrity_checks": True, "errors": [],
        "coherence_warnings": [{"check": "x"}], "debrief_warnings": [], "recorded_cost_usd": 1.25,
    })

    stats = stats_builder.build_stats("airo", root, now=datetime(2026, 12, 18, 14, 0, tzinfo=timezone.utc))
    assert stats["summary"]["total_forecast_runs"] == 1
    assert stats["summary"]["total_llm_cost_usd"] == pytest.approx(1.25)
    assert stats["summary"]["total_search_cost_usd"] == pytest.approx(0.007)
    assert stats["forecast_runs"][0]["questions"] == 2
    assert stats["forecast_runs"][0]["duration_seconds"] == 144
    assert stats["integrity"]["passed"] is True
    assert stats["integrity"]["coherence_warnings"] == 1


class _FakeR2:
    def __init__(self, bucket: str):
        self.bucket = bucket
        self.objects: dict[str, bytes] = {}

    def put_object(self, key: str, data: bytes, content_type: str = "") -> None:
        self.objects[key] = data

    def get_object(self, key: str) -> bytes | None:
        return self.objects.get(key)

    def list_objects(self, prefix: str):
        return [(k, None) for k in sorted(self.objects) if k.startswith(prefix)]

    def delete_object(self, key: str) -> None:
        self.objects.pop(key, None)


def test_publish_r2_publish_stats_and_gc_ignores_stats_key(tmp_path):
    client = _FakeR2("fri-sites-private")
    stats_file = tmp_path / "stats.json"
    stats_file.write_text(json.dumps({"dashboard": "eeai", "summary": {"total_cost_usd": 12.34}}), encoding="utf-8")

    res = publish_r2.publish_stats(client, "eeai", stats_file)
    assert res["ok"] is True
    assert res["key"] == "eeai/stats.json"
    assert "eeai/stats.json" in client.objects

    # Mismatched dashboard fails closed
    with pytest.raises(ValueError, match="does not match"):
        publish_r2.publish_stats(client, "airo", stats_file)

    # Blob GC must never touch eeai/stats.json
    sha = "a" * 64
    client.put_object("eeai/current.json", json.dumps({
        "dashboard": "eeai",
        "files": {"index.html": {"sha256": sha, "size": 1}},
    }).encode())
    client.put_object(f"blobs/{sha}", b"x")
    gc_res = publish_r2.collect_garbage(client, delete=True)
    assert gc_res["ok"] is True
    assert "eeai/stats.json" in client.objects


def test_production_failed_job_still_publishes_stats_non_fatally(tmp_path, monkeypatch):
    env_file = tmp_path / "r2-private.env"
    env_file.write_text("R2_ACCOUNT_ID=a\nR2_ACCESS_KEY_ID=k\nR2_SECRET_ACCESS_KEY=s\n")
    rt = p.Runtime({
        "dashboard": "eeai", "root": str(tmp_path / "eeai"), "path": "/usr/bin", "socket": str(tmp_path / "eeai.sock"),
        "min_free_bytes": 0,
        "r2_publish": {"env_file": str(env_file), "verify_url": "https://eeai.forecastingresearch.org"},
    })
    rel = rt.root / "releases/20261218T000000-aaaaaaaaaaaa"
    (rel / "code").mkdir(parents=True)
    (rel / "site").mkdir(parents=True)
    p.write_json(rel / "site/release.json", {"dashboard": "eeai", "release": rel.name, "commit": "a" * 40})
    p.link(rel, rt.current)

    stats_calls = []

    def fake_run(argv, **kw):
        if len(argv) > 2 and Path(argv[1]).name == "publish_r2.py" and argv[2] == "publish-stats":
            stats_calls.append(json.loads(Path(argv[-1]).read_text()))
            return
        raise RuntimeError("simulated forecast failure")

    monkeypatch.setattr(p, "run", fake_run)
    monkeypatch.setattr(rt, "alert", lambda *a, **kw: None)
    with pytest.raises(RuntimeError, match="simulated forecast failure"):
        rt.execute_job("eeai-weekly-20261218", {"id": "eeai-weekly", "kind": "forecast"})

    # Stats were uploaded AFTER receipt was recorded with status=failed
    assert len(stats_calls) == 1
    assert stats_calls[0]["dashboard"] == "eeai"
    assert stats_calls[0]["job_runs"][0]["key"] == "eeai-weekly-20261218"
    assert stats_calls[0]["job_runs"][0]["status"] == "failed"
