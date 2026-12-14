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
    assert out_json.is_file() and out_md.is_file()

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
