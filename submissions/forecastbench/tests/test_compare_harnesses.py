"""Unit and synthetic end-to-end tests for ForecastBench harness comparison & rolling scoring."""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from forecastbench import compare_harnesses as CH


# ── Synthetic fixture builders ───────────────────────────────────────────────

def _build_synthetic_experiment(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    """Create synthetic question_set, Arm A (one-at-a-time), Arm B1 (chunked), Arm B2 (monolithic), and resolution set."""
    due = "2026-12-20"
    horizons = ["2026-12-27", "2027-01-19", "2027-03-20"]  # Day+7, Day+30, Day+90

    questions: list[dict] = []
    market_ids = [(f"m{i:02d}", "kalshi" if i % 2 == 0 else "polymarket") for i in range(20)]
    dataset_ids = [(f"d{i:02d}", ("fred", "yfinance", "acled", "serpapi")[i % 4]) for i in range(20)]

    for qid, src in market_ids:
        questions.append({
            "id": qid,
            "source": src,
            "question": f"Will {src} {qid} happen?",
            "resolution_dates": "N/A",
        })
    for qid, src in dataset_ids:
        questions.append({
            "id": qid,
            "source": src,
            "question": f"Will {src} {qid} rise on {{resolution_date}} vs {{forecast_due_date}}?",
            "resolution_dates": list(horizons),
        })

    qset = {"forecast_due_date": due, "question_set": f"{due}-llm.json", "questions": questions}
    qset_path = tmp_path / "question_set.json"
    qset_path.write_text(json.dumps(qset, indent=2), encoding="utf-8")

    # Ground-truth outcomes and synthetic probabilities:
    # - Arm A: moderately accurate
    # - Arm B1: nearly identical to Arm A (slightly better on dataset)
    # - Arm B2: intentionally worse (hedged toward 0.50 + noisy) to test regression detection
    resolutions_list: list[dict] = []
    arm_a_dir = tmp_path / "arm-a" / "members" / "google_gemini-4-neon--high--airo-none--exa"
    arm_b1_dir = tmp_path / "arm-b1" / "members" / "google_gemini-4-neon--high--airo-none--exa"
    arm_b2_dir = tmp_path / "arm-b2" / "members" / "google_gemini-4-neon--high--airo-none--exa"
    for d in (arm_a_dir, arm_b1_dir, arm_b2_dir):
        d.mkdir(parents=True, exist_ok=True)
        (d.parent.parent / "question_set.json").write_text(json.dumps(qset), encoding="utf-8")
        (d / "manifest.json").write_text(
            json.dumps({"model": "google/gemini-4-neon", "question_set": f"{due}-llm.json"}),
            encoding="utf-8",
        )

    a_lines: list[str] = []
    b1_lines: list[str] = []
    b2_lines: list[str] = []

    for idx, (qid, src) in enumerate(market_ids):
        y = 1.0 if idx % 2 == 0 else 0.0
        # Spread market resolution dates: none in Day+7, 10 in Day+30, 10 in Day+90
        res_day = "2027-01-10" if idx < 10 else "2027-02-25"
        resolutions_list.append({
            "id": qid,
            "source": src,
            "resolution_date": None,
            "resolved": True,
            "resolved_to": y,
            "resolved_at": f"{res_day}T12:00:00+00:00",
        })
        pa = (0.76 + 0.005 * (idx % 5)) if y == 1.0 else (0.24 - 0.005 * (idx % 5))
        pb1 = (0.75 + 0.005 * (idx % 5)) if y == 1.0 else (0.25 - 0.005 * (idx % 5))
        # Make one big tail disagreement on m00 for testing tail table ordering
        if idx == 0:
            pb1 = 0.45
        pb2 = 0.52 if y == 1.0 else 0.48  # heavily hedged toward 0.50 -> worse Brier

        attempt_rel = f"calls/{src}__{qid}/attempt-1"
        ev_dir = arm_a_dir / attempt_rel
        ev_dir.mkdir(parents=True, exist_ok=True)
        # First 2 questions have 0 searches to test share_zero_search
        evs = []
        if idx >= 2:
            evs.append({"type": "tool_execution_start", "toolName": "web_search"})
            evs.append({"type": "tool_execution_end", "toolName": "web_search", "result": {"details": {"cost_usd": 0.015}}})
            evs.append({"type": "tool_execution_start", "toolName": "read_page"})
            evs.append({"type": "tool_execution_end", "toolName": "read_page", "result": {"details": {"cost_usd": 0.005}}})
        evs.append({"type": "message_end", "message": {"role": "assistant", "usage": {"reasoning": 1000}}})
        (ev_dir / "events.jsonl").write_text("\n".join(json.dumps(e) for e in evs) + "\n", encoding="utf-8")

        a_lines.append(json.dumps({
            "id": qid, "source": src, "wanted": ["final"], "probabilities": {"final": pa},
            "rc": 0, "n_evidence": 0 if idx < 2 else 2, "attempt": attempt_rel,
            "completed_at": f"2026-12-20T00:{idx // 2:02d}:30+00:00",
            "usage": {
                "turns": 4, "input_tokens": 10000, "cached_tokens": 4000, "output_tokens": 1500,
                "cost_usd": 0.15, "research_ok": 0 if idx < 2 else 2, "research_failed": 0, "seconds": 30,
            },
        }))
        b1_lines.append(json.dumps({
            "id": qid, "source": src, "wanted": ["final"], "probabilities": {"final": pb1},
            "rc": 0, "chunk_id": "chunk-01-market",
        }))
        b2_lines.append(json.dumps({
            "id": qid, "source": src, "wanted": ["final"], "probabilities": {"final": pb2},
            "rc": 0, "chunk_id": "chunk-01-all",
        }))

    for idx, (qid, src) in enumerate(dataset_ids):
        y = 1.0 if idx % 3 != 0 else 0.0
        probs_a, probs_b1, probs_b2 = {}, {}, {}
        for h_idx, h in enumerate(horizons):
            resolutions_list.append({
                "id": qid,
                "source": src,
                "resolution_date": h,
                "resolved": True,
                "resolved_to": y,
            })
            probs_a[h] = 0.72 if y == 1.0 else 0.28
            probs_b1[h] = 0.80 if y == 1.0 else 0.20  # B1 beats A on dataset questions
            probs_b2[h] = 0.50  # B2 collapses to 0.50 -> clearly worse

        a_lines.append(json.dumps({
            "id": qid, "source": src, "wanted": horizons, "probabilities": probs_a,
            "rc": 0, "n_evidence": 3, "attempt": "",
            "completed_at": f"2026-12-20T00:{15 + idx // 2:02d}:30+00:00",
            "usage": {
                "turns": 5, "input_tokens": 12000, "cached_tokens": 5000, "output_tokens": 2000,
                "reasoning_tokens": 1200, "cost_usd": 0.20, "research_cost_usd": 0.03,
                "research_ok": 3, "research_failed": 0, "seconds": 40,
            },
        }))
        b1_lines.append(json.dumps({
            "id": qid, "source": src, "wanted": horizons, "probabilities": probs_b1,
            "rc": 0, "chunk_id": "chunk-02-dataset",
        }))
        b2_lines.append(json.dumps({
            "id": qid, "source": src, "wanted": horizons, "probabilities": probs_b2,
            "rc": 0, "chunk_id": "chunk-01-all",
        }))

    (arm_a_dir / "results.jsonl").write_text("\n".join(a_lines) + "\n", encoding="utf-8")
    (arm_b1_dir / "results.jsonl").write_text("\n".join(b1_lines) + "\n", encoding="utf-8")
    (arm_b2_dir / "results.jsonl").write_text("\n".join(b2_lines) + "\n", encoding="utf-8")

    # Arm B1 has workspace_telemetry.json
    (arm_b1_dir / "workspace_telemetry.json").write_text(json.dumps({
        "harness_mode": "workspace",
        "n_chunks": 2,
        "n_questions": 40,
        "wall_clock_sec": 420.0,
        "sum_chunk_wall_clock_sec": 780.0,
        "turns": 90,
        "input_tokens": 180000,
        "cached_tokens": 120000,
        "output_tokens": 44000,
        "reasoning_tokens": 28000,
        "cost_usd": 2.40,
        "research_cost_usd": 0.40,
        "total_cost_usd": 2.80,
        "exa_calls": 60,
        "web_search_calls": 40,
        "read_page_calls": 20,
        "research_ok": 58,
        "research_failed": 2,
        "run_python_calls": 14,
        "file_tool_calls": 22,
        "compactions": 1,
        "compaction_failures": 0,
        "refusals": 0,
        "chunks_validated_ok": 2,
        "validate_first_try_ok": 2,
        "validate_first_try_known": 2,
        "chunks": [{"chunk_id": "chunk-01-market"}, {"chunk_id": "chunk-02-dataset"}],
    }, indent=2), encoding="utf-8")

    # Arm B2 tests fallback loading from chunks/*/telemetry.json (no top-level workspace_telemetry.json)
    b2_chunk_dir = arm_b2_dir / "chunks" / "chunk-01-all"
    b2_chunk_dir.mkdir(parents=True, exist_ok=True)
    (b2_chunk_dir / "telemetry.json").write_text(json.dumps({
        "chunk_id": "chunk-01-all",
        "n_questions": 40,
        "started_at": "2026-12-20T00:00:00+00:00",
        "completed_at": "2026-12-20T00:05:00+00:00",
        "wall_clock_sec": 300.0,
        "turns": 35,
        "input_tokens": 90000,
        "cached_tokens": 60000,
        "output_tokens": 16000,
        "reasoning_tokens": 8000,
        "cost_usd": 1.10,
        "research_cost_usd": 0.10,
        "exa_calls": 10,
        "web_search_calls": 8,
        "read_page_calls": 2,
        "research_ok": 10,
        "research_failed": 0,
        "run_python_calls": 4,
        "file_tool_calls": 10,
        "compactions": 2,
        "compaction_failures": 0,
        "refusals": 0,
        "validation_ok": True,
        "validate_first_try_ok": False,
    }, indent=2), encoding="utf-8")

    res_path = tmp_path / "2026-12-20_resolution_set.json"
    res_path.write_text(json.dumps({
        "forecast_due_date": due,
        "resolutions": resolutions_list,
    }, indent=2), encoding="utf-8")

    return qset_path, arm_a_dir, arm_b1_dir, arm_b2_dir, res_path


# ── Tests ────────────────────────────────────────────────────────────────────

def test_day0_agreement_metrics_and_tail_disagreements(tmp_path):
    _, arm_a_dir, arm_b1_dir, arm_b2_dir, _ = _build_synthetic_experiment(tmp_path)
    arm_a = CH.load_arm(arm_a_dir, label="arm-a")
    arm_b1 = CH.load_arm(arm_b1_dir, label="arm-b1")
    arm_b2 = CH.load_arm(arm_b2_dir, label="arm-b2")

    d0 = CH.compute_day0_agreement(arm_a, arm_b1, top_tail=5)
    assert d0["overall"]["n_cells"] == 20 + 20 * 3
    assert d0["overall"]["n_questions"] == 40
    assert d0["market"]["n_cells"] == 20
    assert d0["dataset"]["n_cells"] == 60
    assert set(d0["by_source"]) == {"kalshi", "polymarket", "fred", "yfinance", "acled", "serpapi"}
    assert d0["overall"]["pearson_r"] > 0.90
    assert d0["overall"]["spearman_r"] > 0.60
    assert d0["market"]["spearman_r"] > 0.85
    # Largest tail disagreement must be kalshi/m00 (|0.45 - 0.76| = 0.31)
    assert d0["tail_disagreements"][0]["source"] == "kalshi"
    assert d0["tail_disagreements"][0]["id"] == "m00"
    assert d0["tail_disagreements"][0]["abs_delta_p"] == pytest.approx(0.31, abs=1e-6)

    # Arm B2 is heavily hedged toward 0.50 -> extremeness p*(1-p) is higher than Arm A
    d0_b2 = CH.compute_day0_agreement(arm_a, arm_b2)
    assert d0_b2["overall"]["extremeness_b"] > d0_b2["overall"]["extremeness_a"]
    assert d0_b2["overall"]["extremeness_delta"] > 0.04


def test_effort_scaling_and_cost_ops_tables(tmp_path):
    _, arm_a_dir, arm_b1_dir, arm_b2_dir, _ = _build_synthetic_experiment(tmp_path)
    arm_a = CH.load_arm(arm_a_dir, label="arm-a")
    arm_b1 = CH.load_arm(arm_b1_dir, label="arm-b1")
    arm_b2 = CH.load_arm(arm_b2_dir, label="arm-b2")

    ec1 = CH.compute_effort_and_cost(arm_a, arm_b1)
    # Arm A: 18*2 (market events) + 20*3 (dataset n_evidence) = 96 Exa calls across 40q -> 2.40/q
    assert ec1["arm_a"]["effort"]["exa_calls"] == 96
    assert ec1["arm_a"]["effort"]["exa_calls_per_q"] == pytest.approx(2.4, abs=1e-4)
    assert ec1["arm_a"]["effort"]["share_zero_search"] == pytest.approx(2 / 40, abs=1e-4)
    # Arm A reasoning tokens: 20*1000 (from events.jsonl) + 20*1200 (from usage) = 44,000 -> 1100/q
    assert ec1["arm_a"]["effort"]["reasoning_tokens"] == 44000
    assert ec1["arm_a"]["effort"]["reasoning_tokens_per_q"] == pytest.approx(1100.0)
    # Arm A cost: LLM (20*0.15 + 20*0.20 = $7.00) + research (18*0.02 + 20*0.03 = $0.96) = $7.96
    assert ec1["arm_a"]["cost"]["total_cost_usd"] == pytest.approx(7.96, abs=1e-4)

    # Arm B1 cost: $2.80 -> cost ratio A/B = 7.96 / 2.80 ≈ 2.84x
    assert ec1["arm_b"]["effort"]["exa_calls_per_q"] == pytest.approx(1.5, abs=1e-4)
    assert ec1["arm_b"]["effort"]["reasoning_tokens_per_q"] == pytest.approx(700.0)
    assert ec1["cost_ratio_a_over_b"] == pytest.approx(7.96 / 2.80, rel=1e-3)
    assert ec1["cost_savings_pct"] > 60.0
    assert ec1["arm_b"]["ops"]["validate_ok_rate"] == 1.0
    assert ec1["arm_b"]["ops"]["validate_first_try_rate"] == 1.0
    assert ec1["arm_a"]["coverage"]["meets_95_rule"] is True
    assert ec1["arm_b"]["coverage"]["meets_95_rule"] is True

    # Arm B2 loaded from chunks/*/telemetry.json fallback shows severe effort drop (0.25 Exa calls/q)
    ec2 = CH.compute_effort_and_cost(arm_a, arm_b2)
    assert ec2["arm_b"]["effort"]["exa_calls_per_q"] == pytest.approx(0.25)
    assert ec2["ratios_b_over_a"]["exa_calls_per_q"] == pytest.approx(0.25 / 2.4, rel=1e-2)
    assert ec2["arm_b"]["ops"]["validate_first_try_rate"] == 0.0


def test_rolling_day7_day30_day90_paired_cluster_bootstrap_brier(tmp_path):
    _, arm_a_dir, arm_b1_dir, arm_b2_dir, res_path = _build_synthetic_experiment(tmp_path)
    arm_a = CH.load_arm(arm_a_dir, label="arm-a")
    arm_b1 = CH.load_arm(arm_b1_dir, label="arm-b1")
    arm_b2 = CH.load_arm(arm_b2_dir, label="arm-b2")
    resolutions, due = CH.load_resolutions([res_path])
    assert due == "2026-12-20"

    rb1 = CH.score_rolling_windows(arm_a, arm_b1, resolutions, forecast_due_date=due, n_boot=1000, seed=42)
    # Day+7: 0 market resolved, 20 dataset clusters (20 cells: 7d horizon only)
    d7 = rb1["windows"]["day+7"]
    assert d7["market"]["n_clusters"] == 0
    assert d7["dataset"]["n_clusters"] == 20
    assert d7["dataset"]["n_cells"] == 20
    assert "delta" not in d7["overall"]  # needs both market & dataset for 50/50
    # On dataset, B1 (p=0.80/0.20, Brier=0.04) beats A (p=0.72/0.28, Brier=0.0784) by -0.0384
    assert d7["dataset"]["delta"] == pytest.approx(0.04 - 0.0784, abs=1e-6)
    assert d7["dataset"]["non_inferior"] is True

    # Day+30: 10 market resolved + 20 dataset clusters (40 dataset cells: 7d + 30d)
    d30 = rb1["windows"]["day+30"]
    assert d30["market"]["n_clusters"] == 10
    assert d30["dataset"]["n_clusters"] == 20
    assert d30["dataset"]["n_cells"] == 40
    assert d30["overall"]["n_clusters"] == 30
    assert d30["overall"]["n_cells"] == 50
    # Verify exact 50/50 weighting
    assert d30["overall"]["delta"] == pytest.approx(
        0.5 * (d30["market"]["delta"] + d30["dataset"]["delta"]), abs=1e-6
    )

    # Day+90: all 20 market + 20 dataset clusters (60 dataset cells: 7d + 30d + 90d)
    d90 = rb1["windows"]["day+90"]
    assert d90["market"]["n_clusters"] == 20
    assert d90["dataset"]["n_clusters"] == 20
    assert d90["dataset"]["n_cells"] == 60
    assert d90["overall"]["non_inferior"] is True

    # Determinism check with identical seed
    rb1_repeat = CH.score_rolling_windows(arm_a, arm_b1, resolutions, forecast_due_date=due, n_boot=1000, seed=42)
    assert rb1_repeat["windows"]["day+90"]["overall"] == rb1["windows"]["day+90"]["overall"]

    # Arm B2 (hedged to ~0.50) must be detected as significantly WORSE (positive delta, non_inferior=False)
    rb2 = CH.score_rolling_windows(arm_a, arm_b2, resolutions, forecast_due_date=due, n_boot=1000, seed=42)
    ov2 = rb2["windows"]["day+90"]["overall"]
    assert ov2["delta"] > 0.10
    assert ov2["non_inferior"] is False
    assert ov2["boot_p"] < 0.01


def test_cli_multi_arm_report_markdown_and_json(tmp_path, capsys):
    qset_path, arm_a_dir, arm_b1_dir, arm_b2_dir, res_path = _build_synthetic_experiment(tmp_path)
    out_json = tmp_path / "report.json"
    out_md = tmp_path / "report.md"

    rc = CH.main([
        "--arm-a", f"Arm-A={arm_a_dir}",
        "--arm-b", f"Arm-B1-Chunked={arm_b1_dir}",
        "--arm-b", f"Arm-B2-Monolithic={arm_b2_dir}",
        "--question-set", str(qset_path),
        "--resolutions", str(res_path),
        "--resolution-snapshot", f"final={res_path}",
        "--n-boot", "500",
        "--seed", "42",
        "--out-json", str(out_json),
        "--out-md", str(out_md),
    ])
    assert rc == 0
    stdout = capsys.readouterr().out
    assert "Arm-B1-Chunked" in stdout
    assert "Arm-B2-Monolithic" in stdout
    assert "Day-0 Forecast Agreement" in stdout
    assert "Rolling Stratified Paired Cluster-Bootstrap Brier Scores" in stdout
    assert "Snapshot Stratified Paired Cluster-Bootstrap Brier Scores" in stdout
    assert "| `final` | overall |" in stdout
    assert out_json.is_file() and out_md.is_file()
    md_text = out_md.read_text(encoding="utf-8")
    assert "Snapshot Stratified Paired Cluster-Bootstrap Brier Scores" in md_text
    assert "| `final` | overall |" in md_text

    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert len(data["comparisons"]) == 2
    assert "final" in data["comparisons"][0]["snapshot_brier"]


def test_spearman_handles_ties_and_constant_series():
    assert CH._spearman_r([1.0, 1.0, 2.0, 3.0], [10.0, 10.0, 20.0, 30.0]) == pytest.approx(1.0)
    assert CH._spearman_r([0.1, 0.2, 0.3, 0.4], [0.9, 0.7, 0.5, 0.2]) == pytest.approx(-1.0)
    assert CH._spearman_r([0.5, 0.5, 0.5], [0.1, 0.5, 0.9]) is None
    assert CH._pearson_r([0.5, 0.5, 0.5], [0.1, 0.5, 0.9]) is None


def test_load_arm_from_submission_json(tmp_path):
    sub_a = tmp_path / "2026-12-20.team.1.json"
    sub_b = tmp_path / "2026-12-20.team.2.json"
    sub_a.write_text(json.dumps({
        "organization": "Team", "model": "arm-a", "model_organization": "Team",
        "question_set": "2026-12-20-llm.json",
        "forecasts": [
            {"id": "m1", "source": "kalshi", "resolution_date": None, "forecast": 0.70, "reasoning": None},
            {"id": "d1", "source": "serpapi", "resolution_date": "2026-12-27", "forecast": 0.40, "reasoning": None},
        ],
    }), encoding="utf-8")
    sub_b.write_text(json.dumps({
        "organization": "Team", "model": "arm-b", "model_organization": "Team",
        "question_set": "2026-12-20-llm.json",
        "forecasts": [
            {"id": "m1", "source": "kalshi", "resolution_date": None, "forecast": 0.65, "reasoning": None},
            {"id": "d1", "source": "serpapi", "resolution_date": "2026-12-27", "forecast": 0.45, "reasoning": None},
        ],
    }), encoding="utf-8")
    a = CH.load_arm(sub_a, label="sub-a")
    b = CH.load_arm(sub_b, label="sub-b")
    assert a.forecast_due_date == "2026-12-20"
    d0 = CH.compute_day0_agreement(a, b)
    assert d0["overall"]["n_cells"] == 2
    assert d0["overall"]["mean_abs_diff"] == pytest.approx(0.05, abs=1e-6)
    assert d0["overall"]["signed_bias"] == pytest.approx(0.0, abs=1e-6)


# ── Regression tests for PR #179 review findings ─────────────────────────────

def test_retried_failed_attempts_preserved_in_cost_effort_and_errors(tmp_path):
    """Bug 1a: retried/failed attempts in results.jsonl must be counted in cost, effort, and api_errors."""
    member_dir = tmp_path / "arm-a"
    member_dir.mkdir()

    # Attempt 1 fails with an API error after spending $0.50 LLM + 1 Exa search ($0.015)
    att1 = "calls/kalshi__m01/attempt-1"
    (member_dir / att1).mkdir(parents=True)
    (member_dir / att1 / "events.jsonl").write_text(
        "\n".join([
            json.dumps({"type": "tool_execution_start", "toolName": "web_search"}),
            json.dumps({"type": "tool_execution_end", "toolName": "web_search", "result": {"details": {"cost_usd": 0.015}}}),
            json.dumps({"type": "message_end", "message": {"role": "assistant", "usage": {"reasoning": 400}}}),
        ]) + "\n",
        encoding="utf-8",
    )

    # Attempt 2 succeeds after spending $0.20 LLM + 2 Exa calls ($0.020)
    att2 = "calls/kalshi__m01/attempt-2"
    (member_dir / att2).mkdir(parents=True)
    (member_dir / att2 / "events.jsonl").write_text(
        "\n".join([
            json.dumps({"type": "tool_execution_start", "toolName": "web_search"}),
            json.dumps({"type": "tool_execution_end", "toolName": "web_search", "result": {"details": {"cost_usd": 0.015}}}),
            json.dumps({"type": "tool_execution_start", "toolName": "read_page"}),
            json.dumps({"type": "tool_execution_end", "toolName": "read_page", "result": {"details": {"cost_usd": 0.005}}}),
            json.dumps({"type": "message_end", "message": {"role": "assistant", "usage": {"reasoning": 600}}}),
        ]) + "\n",
        encoding="utf-8",
    )

    rows = [
        {
            "id": "m01", "source": "kalshi", "wanted": ["final"], "probabilities": {},
            "rc": 1, "attempt": att1,
            "started_at": "2026-12-20T00:00:00+00:00",
            "completed_at": "2026-12-20T00:00:25+00:00",
            "usage": {
                "turns": 3, "input_tokens": 5000, "cached_tokens": 1000, "output_tokens": 500,
                "cost_usd": 0.50, "api_error": "timeout", "seconds": 25.0,
            },
        },
        {
            "id": "m01", "source": "kalshi", "wanted": ["final"], "probabilities": {"final": 0.65},
            "rc": 0, "attempt": att2,
            "started_at": "2026-12-20T00:00:30+00:00",
            "completed_at": "2026-12-20T00:00:50+00:00",
            "usage": {
                "turns": 2, "input_tokens": 3000, "cached_tokens": 500, "output_tokens": 400,
                "cost_usd": 0.20, "seconds": 20.0,
            },
        },
        # Second question with 0 searches on attempt 1 (failed) and 2 searches on attempt 2 (succeeded)
        {
            "id": "d01", "source": "fred", "wanted": ["2026-12-27"], "probabilities": {},
            "rc": 1, "n_evidence": 0, "attempt": "",
            "usage": {
                "turns": 1, "input_tokens": 1000, "cached_tokens": 0, "output_tokens": 100,
                "cost_usd": 0.10, "research_cost_usd": 0.0, "seconds": 5.0,
            },
        },
        {
            "id": "d01", "source": "fred", "wanted": ["2026-12-27"], "probabilities": {"2026-12-27": 0.42},
            "rc": 0, "n_evidence": 2, "attempt": "",
            "usage": {
                "turns": 4, "input_tokens": 4000, "cached_tokens": 1000, "output_tokens": 600,
                "cost_usd": 0.15, "research_cost_usd": 0.02, "research_ok": 2, "seconds": 15.0,
            },
        },
    ]
    (member_dir / "results.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    arm = CH.load_arm(member_dir, label="arm-a-retried")
    # Latest complete attempt used for forecasts and coverage
    assert arm.forecasts[("kalshi", "m01", "final")] == pytest.approx(0.65)
    assert arm.forecasts[("fred", "d01", "2026-12-27")] == pytest.approx(0.42)
    assert arm.coverage["market_complete"] == 1
    assert arm.coverage["dataset_complete"] == 1

    # Costs, tokens, turns, Exa calls, and errors accumulate across ALL attempts
    assert arm.cost["llm_cost_usd"] == pytest.approx(0.50 + 0.20 + 0.10 + 0.15, abs=1e-6)
    assert arm.cost["research_cost_usd"] == pytest.approx(0.015 + 0.020 + 0.020, abs=1e-6)
    assert arm.cost["total_cost_usd"] == pytest.approx(0.95 + 0.055, abs=1e-6)
    assert arm.effort["input_tokens"] == 13000
    assert arm.effort["output_tokens"] == 1600
    assert arm.effort["reasoning_tokens"] == 1000
    assert arm.effort["turns"] == 10
    assert arm.effort["exa_calls"] == 5  # 1 + 2 (events) + 0 + 2 (n_evidence)
    assert arm.effort["web_search_calls"] == 2
    assert arm.effort["read_page_calls"] == 1
    assert arm.effort["share_zero_search"] == 0.0  # both questions had searches across attempts
    assert arm.ops["api_errors"] == 2


def test_standalone_workspace_results_fractional_counts_and_chunk_dedup(tmp_path):
    """Bug 1b: standalone workspace results.jsonl must not truncate <0.5 floats or multiply chunk compactions."""
    res_file = tmp_path / "results.jsonl"
    rows = []
    # Chunk 1 (5q): exa=1 (0.2/q), web=0.16/q (0.8), read=0.04/q (0.2), turns=0.7/q (3.5), compactions=2, refusals=1
    # Chunk 2 (5q): exa=2 (0.4/q), web=0.24/q (1.2), read=0.16/q (0.8), turns=0.9/q (4.5), compactions=1, refusals=0
    # Combined totals: exa=3, web=2, read=1, turns=8, compactions=3, refusals=1
    for i in range(5):
        rows.append({
            "id": f"m{i}", "source": "kalshi", "wanted": ["final"], "probabilities": {"final": 0.6},
            "rc": 0, "chunk_id": "chunk-01-kalshi", "n_evidence": 0.2,
            "usage": {
                "turns": 0.7, "input_tokens": 1200.4, "cached_tokens": 600.2, "output_tokens": 300.2,
                "reasoning_tokens": 100.4, "cost_usd": 0.04, "research_cost_usd": 0.004,
                "research_ok": 0.2, "research_failed": 0.0, "seconds": 10.0,
                "compactions": 2, "compaction_failures": 1, "refusals": 1,
            },
            "telemetry": {
                "allocated_web_search_calls": 0.16,
                "allocated_read_page_calls": 0.04,
            },
        })
    for i in range(5):
        rows.append({
            "id": f"d{i}", "source": "fred", "wanted": ["2026-12-27"], "probabilities": {"2026-12-27": 0.4},
            "rc": 0, "chunk_id": "chunk-02-fred", "n_evidence": 0.4,
            "usage": {
                "turns": 0.9, "input_tokens": 1000.0, "cached_tokens": 400.0, "output_tokens": 200.0,
                "reasoning_tokens": 50.0, "cost_usd": 0.05, "research_cost_usd": 0.008,
                "research_ok": 0.4, "research_failed": 0.0, "seconds": 12.0,
                "compactions": 1, "compaction_failures": 0, "refusals": 0,
            },
            "telemetry": {
                "allocated_web_search_calls": 0.24,
                "allocated_read_page_calls": 0.16,
            },
        })
    res_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    arm = CH.load_arm(res_file, label="ws-standalone")
    assert arm.effort["harness_mode"] == "workspace"
    assert arm.effort["n_chunks"] == 2
    assert arm.effort["exa_calls"] == 3
    assert arm.effort["web_search_calls"] == 2
    assert arm.effort["read_page_calls"] == 1
    assert arm.effort["turns"] == 8
    assert arm.effort["input_tokens"] == 11002
    assert arm.effort["cached_tokens"] == 5001
    assert arm.effort["output_tokens"] == 2501
    assert arm.effort["reasoning_tokens"] == 752
    assert arm.effort["research_ok"] == 3
    assert arm.effort["share_zero_search"] is None
    # Chunk-level compactions/refusals must be deduplicated per chunk, not multiplied by 5
    assert arm.ops["compactions"] == 3
    assert arm.ops["compaction_failures"] == 1
    assert arm.ops["refusals"] == 1
    assert arm.ops["n_chunks"] == 2


def test_cli_snapshot_only_renders_markdown_brier_table(tmp_path, capsys):
    """Bug 2: --resolution-snapshot without --resolutions must still render a Markdown Brier table."""
    qset_path, arm_a_dir, arm_b1_dir, _, res_path = _build_synthetic_experiment(tmp_path)
    out_md = tmp_path / "snap_only.md"

    rc = CH.main([
        "--arm-a", f"Arm-A={arm_a_dir}",
        "--arm-b", f"Arm-B1={arm_b1_dir}",
        "--question-set", str(qset_path),
        "--resolution-snapshot", f"day90_snap={res_path}",
        "--n-boot", "200",
        "--seed", "42",
        "--out-md", str(out_md),
    ])
    assert rc == 0
    stdout = capsys.readouterr().out
    assert "Rolling Stratified Paired Cluster-Bootstrap Brier Scores" not in stdout
    assert "## 3. Snapshot Stratified Paired Cluster-Bootstrap Brier Scores" in stdout
    assert "| `day90_snap` | overall |" in stdout
    assert "| `day90_snap` | market |" in stdout
    assert "| `day90_snap` | dataset |" in stdout
    assert out_md.read_text(encoding="utf-8") == stdout


def test_coverage_submission_partial_horizons_unknown_sources_and_resolved_status(tmp_path):
    """Bug 3A & 3B: partial dataset submission completeness, unknown market sources, status=='resolved', cell filtering."""
    horizons = ["2026-12-27", "2027-01-19", "2027-03-20"]
    qset = {
        "forecast_due_date": "2026-12-20",
        "questions": [
            # Unknown market sources with None and [] resolution_dates
            {"id": "u1", "source": "custom_mkt_a", "resolution_dates": None},
            {"id": "u2", "source": "custom_mkt_b", "resolution_dates": []},
            # Dataset question expecting 3 horizons
            {"id": "d1", "source": "fred", "resolution_dates": horizons},
            # Unknown dataset source expecting 2 horizons
            {"id": "ud1", "source": "custom_ds", "resolution_dates": horizons[:2]},
            # Resolved questions that must be excluded (matching fri_forecaster.eligibility.is_resolved)
            {"id": "r1", "source": "kalshi", "resolution_dates": "N/A", "status": "resolved"},
            {"id": "r2", "source": "kalshi", "resolution_dates": "N/A", "resolved": True},
        ],
    }

    sub_path = tmp_path / "submission.json"
    sub_path.write_text(json.dumps({
        "organization": "Team",
        "model": "test",
        "model_organization": "Team",
        "question_set": "2026-12-20-llm.json",
        "forecasts": [
            {"id": "u1", "source": "custom_mkt_a", "resolution_date": None, "forecast": 0.60},
            {"id": "u2", "source": "custom_mkt_b", "resolution_date": None, "forecast": 0.40},
            # Partial dataset answer: only 1 of 3 expected horizons!
            {"id": "d1", "source": "fred", "resolution_date": "2026-12-27", "forecast": 0.55},
            # Complete unknown dataset answer: both expected horizons
            {"id": "ud1", "source": "custom_ds", "resolution_date": "2026-12-27", "forecast": 0.30},
            {"id": "ud1", "source": "custom_ds", "resolution_date": "2027-01-19", "forecast": 0.35},
            # Extra forecasts for resolved & out-of-qset questions (must NOT inflate cells_answered)
            {"id": "r1", "source": "kalshi", "resolution_date": None, "forecast": 0.90},
            {"id": "r2", "source": "kalshi", "resolution_date": None, "forecast": 0.10},
            {"id": "extra", "source": "polymarket", "resolution_date": None, "forecast": 0.50},
        ],
    }), encoding="utf-8")

    arm = CH.load_arm(sub_path, label="sub", question_set=qset)
    # Partial dataset question must NOT be marked complete
    assert arm.questions[("fred", "d1")]["complete"] is False
    assert arm.questions[("custom_ds", "ud1")]["complete"] is True
    assert arm.questions[("custom_mkt_a", "u1")]["kind"] == "market"
    assert arm.questions[("custom_mkt_b", "u2")]["kind"] == "market"

    cov = arm.coverage
    assert cov["market_total"] == 2
    assert cov["market_complete"] == 2
    assert cov["dataset_total"] == 2
    assert cov["dataset_complete"] == 1  # only ud1 is complete; d1 answered 1/3
    assert cov["cells_expected"] == 2 + 3 + 2  # 7 open cells
    assert cov["cells_answered"] == 2 + 1 + 2  # 5 open cells (r1, r2, extra excluded)
    assert cov["meets_95_rule"] is False


def test_multifile_load_resolutions_preserves_earliest_resolved_date(tmp_path):
    """Bug 4A: later resolution snapshots must not overwrite an earlier market resolved_date."""
    res_dir = tmp_path / "resolutions"
    res_dir.mkdir()
    early = res_dir / "2026-12-27_resolution_set.json"
    late = res_dir / "2027-03-20_resolution_set.json"
    missing_date = res_dir / "2027-04-01_resolution_set.json"

    early.write_text(json.dumps({
        "forecast_due_date": "2026-12-20",
        "resolutions": [
            {"id": "m1", "source": "kalshi", "resolution_date": "2026-12-27", "resolved": True, "resolved_to": 1.0},
        ],
    }), encoding="utf-8")
    late.write_text(json.dumps({
        "forecast_due_date": "2026-12-20",
        "resolutions": [
            {"id": "m1", "source": "kalshi", "resolution_date": "2027-03-20", "resolved": True, "resolved_to": 1.0},
        ],
    }), encoding="utf-8")
    missing_date.write_text(json.dumps({
        "forecast_due_date": "2026-12-20",
        "resolutions": [
            {"id": "m1", "source": "kalshi", "resolution_date": None, "resolved": True, "resolved_to": 1.0},
        ],
    }), encoding="utf-8")

    # Directory order, chronological list, and reverse list must all preserve "2026-12-27"
    for arg in ([res_dir], [early, late, missing_date], [late, missing_date, early]):
        recs, due = CH.load_resolutions(arg)
        assert due == "2026-12-20"
        assert recs[("kalshi", "m1", "final")].resolved_date == "2026-12-27"

    # Confirm m1 stays in Day+7 rolling window
    arm_a = CH.ArmData("a", "a", {("kalshi", "m1", "final"): 0.8}, {}, {}, {}, {}, {}, {}, "2026-12-20")
    arm_b = CH.ArmData("b", "b", {("kalshi", "m1", "final"): 0.9}, {}, {}, {}, {}, {}, {}, "2026-12-20")
    recs, due = CH.load_resolutions([res_dir])
    rb = CH.score_rolling_windows(arm_a, arm_b, recs, forecast_due_date=due, n_boot=100, seed=42)
    assert rb["windows"]["day+7"]["market"]["n_clusters"] == 1


def test_n_boot_validation_rejects_zero_and_negative(tmp_path):
    """Bug 4B: n_boot <= 0 must raise a clear validation error instead of ZeroDivisionError."""
    arm_a = CH.ArmData("a", "a", {("kalshi", "m1", "final"): 0.7}, {}, {}, {}, {}, {}, {}, "2026-12-20")
    arm_b = CH.ArmData("b", "b", {("kalshi", "m1", "final"): 0.8}, {}, {}, {}, {}, {}, {}, "2026-12-20")
    recs = {("kalshi", "m1", "final"): CH.ResolutionRecord("kalshi", "m1", "final", 1.0, "market", "2026-12-27")}

    for bad_n in (0, -1, -100):
        with pytest.raises(ValueError, match="n_boot"):
            CH.score_paired_bootstrap(arm_a, arm_b, recs, n_boot=bad_n)
        with pytest.raises(ValueError, match="n_boot"):
            CH.score_rolling_windows(arm_a, arm_b, recs, forecast_due_date="2026-12-20", n_boot=bad_n)
        with pytest.raises(ValueError, match="n_boot"):
            CH.compare_arms(arm_a, arm_b, resolutions=recs, n_boot=bad_n)

    with pytest.raises(ValueError, match="boot_deltas"):
        CH._bootstrap_stratum_stats([0.1], [0.2], 1, boot_deltas=[], ni_margin=0.008)

    # CLI must exit cleanly with SystemExit(2) rather than ZeroDivisionError
    _, arm_a_dir, arm_b1_dir, _, res_path = _build_synthetic_experiment(tmp_path)
    for bad_str in ("0", "-5"):
        with pytest.raises(SystemExit) as excinfo:
            CH.main([
                "--arm-a", str(arm_a_dir),
                "--arm-b", str(arm_b1_dir),
                "--resolutions", str(res_path),
                "--n-boot", bad_str,
            ])
        assert excinfo.value.code == 2


def test_results_jsonl_invalid_probabilities_not_marked_complete_and_pure_stdlib(tmp_path):
    """Item 5: non-numeric / non-finite probs must not count as complete, and compare_harnesses stays pure stdlib."""
    import ast
    import sys

    res_file = tmp_path / "results.jsonl"
    rows = [
        {"id": "m_none", "source": "kalshi", "wanted": ["final"], "probabilities": {"final": None}, "rc": 0},
        {"id": "m_bool", "source": "kalshi", "wanted": ["final"], "probabilities": {"final": True}, "rc": 0},
        {"id": "m_str", "source": "kalshi", "wanted": ["final"], "probabilities": {"final": "0.5"}, "rc": 0},
        {
            "id": "d_partial", "source": "fred",
            "wanted": ["2026-12-27", "2027-01-19"],
            "probabilities": {"2026-12-27": 0.4, "2027-01-19": None},
            "rc": 0,
        },
        {"id": "m_ok", "source": "kalshi", "wanted": ["final"], "probabilities": {"final": 0.75}, "rc": 0},
    ]
    res_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    arm = CH.load_arm(res_file, label="bad-probs")
    assert arm.questions[("kalshi", "m_none")]["complete"] is False
    assert arm.questions[("kalshi", "m_none")]["n_answered"] == 0
    assert arm.questions[("kalshi", "m_bool")]["complete"] is False
    assert arm.questions[("kalshi", "m_str")]["complete"] is False
    assert arm.questions[("fred", "d_partial")]["complete"] is False
    assert arm.questions[("fred", "d_partial")]["n_answered"] == 1
    assert arm.questions[("kalshi", "m_ok")]["complete"] is True
    assert set(arm.forecasts) == {("fred", "d_partial", "2026-12-27"), ("kalshi", "m_ok", "final")}

    # Verify compare_harnesses.py uses only stdlib imports and does not import unused `os`
    src_path = Path(CH.__file__)
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "os" not in imported
    assert imported <= sys.stdlib_module_names
