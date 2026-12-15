"""Unit and synthetic end-to-end tests for ForecastBench workspace mode (zero live spend)."""
from __future__ import annotations

import ast
import csv
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile

import pytest

import forecastbench as fb
from forecastbench import validate_workspace as V
from forecastbench import workspace_adapter as WA
from fri_forecaster import workspace as fri_ws


# ── Helpers ──────────────────────────────────────────────────────────────────

def _make_synthetic_qset(n_per_market_src: int = 20, n_per_dataset_src: int = 20) -> dict:
    """Build a realistic multi-source ForecastBench question set (including serpapi)."""
    qs: list[dict] = []
    market_sources = ("kalshi", "polymarket", "metaculus")
    dataset_sources = ("acled", "fred", "serpapi", "yfinance")
    horizons = ["2026-12-27", "2027-01-19", "2027-03-20", "2027-06-18", "2027-12-20"]

    for src in market_sources:
        for i in range(n_per_market_src):
            qs.append({
                "id": f"{src}-{i:03d}",
                "source": src,
                "question": f"Will {src} event #{i} occur before next quarter?",
                "resolution_dates": "N/A",
                "background": "N/A" if i % 2 == 0 else f"Context for {src} #{i}.",
                "resolution_criteria": f"Resolves Yes if official {src} feed reports event #{i}.",
                "market_info_close_datetime": "2027-01-15T23:59:59+00:00",
                "freeze_datetime": "2026-12-19T00:00:00+00:00",
                "freeze_datetime_value": 0 if i == 0 else round(0.15 + 0.03 * (i % 20), 2),
                "freeze_datetime_value_explanation": "Market implied probability at freeze.",
                "url": f"https://example.test/{src}/{i:03d}",
            })

    for src in dataset_sources:
        for i in range(n_per_dataset_src):
            qs.append({
                "id": f"{src}-{i:03d}",
                "source": src,
                "question": f"Will {src} series #{i} be higher on {{resolution_date}} than on {{forecast_due_date}}?",
                "resolution_dates": list(horizons),
                "source_intro": f"Official {src} dataset series.",
                "resolution_criteria": f"Resolves Yes if {src} index #{i} rises.",
                "freeze_datetime": "2026-12-19T00:00:00+00:00",
                "freeze_datetime_value": round(100.0 + i * 1.5, 2),
                "freeze_datetime_value_explanation": "Latest series level at freeze.",
                "url": f"https://example.test/{src}/{i:03d}",
            })

    # Include a combination question and a resolved question to ensure filtering matches Arm A.
    qs.append({"id": ["a", "b"], "source": "acled", "question": "combo", "resolution_dates": ["2026-12-27"]})
    qs.append({"id": "closed-1", "source": "kalshi", "question": "already closed", "resolution_dates": "N/A", "resolved": True})

    return {
        "forecast_due_date": "2026-12-20",
        "question_set": "2026-12-20-llm.json",
        "questions": qs,
    }


_DIVERSE_TOPICS = (
    "Federal Reserve dot-plot guidance and core PCE momentum indicate sticky services inflation through early spring.",
    "Regional ceasefire negotiations stalled after artillery exchanges along the northern corridor disrupted transit routes.",
    "Semiconductor foundry wafer bookings beat consensus while inventory drawdowns in memory point to firmer margins.",
    "Quarterly municipal bond issuance surged ahead of tax-exemption debates, tightening secondary market credit spreads.",
    "Container shipping spot rates from Shanghai to Rotterdam retreated as Red Sea rerouting capacity stabilized.",
    "Grid-scale battery installations accelerated across Texas, dampening evening peak wholesale electricity price spikes.",
    "Agricultural futures priced in drier La Nina precipitation forecasts across southern Brazil soybean belts.",
    "Biotech phase-three readout schedules slipped by six weeks following an FDA request for additional safety subgroup tables.",
    "European parliamentary coalition talks remain deadlocked over fiscal rules, raising odds of a caretaker budget.",
    "Commercial aviation load factors held near record highs despite higher jet fuel crack spreads and delayed deliveries.",
    "Sovereign yield curves steepened as Japanese institutional investors trimmed hedged Treasury purchases.",
    "Cloud hyperscaler capital expenditure guidance moved up twenty percent on custom accelerator rack deployments.",
)


def _write_valid_outputs(ws_dir: Path, *, p_market: float = 0.42, p_dataset: float = 0.58) -> None:
    q_payload = json.loads((ws_dir / "questions.json").read_text(encoding="utf-8"))
    out_dir = ws_dir / "output"
    out_dir.mkdir(parents=True, exist_ok=True)

    with (out_dir / "forecasts.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["source", "id", "resolution_date", "probability"])
        for q in q_payload["questions"]:
            p = p_market if q["kind"] == "market" else p_dataset
            for d in q["wanted_dates"]:
                w.writerow([q["source"], str(q["id"]), d, f"{p:.4f}"])

    rationales: dict[str, dict] = {}
    for idx, q in enumerate(q_payload["questions"]):
        topic = _DIVERSE_TOPICS[idx % len(_DIVERSE_TOPICS)]
        # Make each rationale genuinely distinct in vocabulary and structure.
        extra = f"Specific driver variant #{idx} ({chr(65 + (idx % 26))}{chr(97 + ((idx * 7) % 26))}) weighs historical base rates against fresh disclosures."
        rationales[q["rationale_key"]] = {
            "rationale": f"{topic} {extra}",
            "key_sources": [q.get("url") or "https://example.test/ref"],
        }
    (out_dir / "rationales.json").write_text(json.dumps(rationales, indent=2) + "\n", encoding="utf-8")


# ── 1. AST stdlib-only check on validate_workspace.py ────────────────────────

def test_validate_workspace_imports_stdlib_only():
    src_path = Path(V.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    stdlib = set(sys.stdlib_module_names) | {"__future__"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"relative import forbidden in standalone validator: {ast.dump(node)}"
            assert node.module is not None
            imported.add(node.module.split(".", 1)[0])

    non_stdlib = imported - stdlib
    assert not non_stdlib, f"validate_workspace.py must import stdlib only, found: {sorted(non_stdlib)}"
    assert "forecastbench" not in imported
    assert "fri_forecaster" not in imported


# ── 2. Validator unit tests (completeness, numeric bounds, anti-boilerplate) ─

class TestValidateWorkspace:
    def _seed_small_ws(self, tmp_path: Path, n_q: int = 6) -> Path:
        qset = _make_synthetic_qset(n_per_market_src=2, n_per_dataset_src=2)
        qs = fb.questions_of(qset)[:n_q]
        chunk = WA.plan_chunks(qs, chunk_size="all")[0]
        ws_dir = tmp_path / "ws"
        fri_ws.prepare_workspace(
            ws_dir,
            files=WA.build_workspace_files(chunk, qset),
            readonly=WA.WORKSPACE_READONLY,
            ensure_dirs=WA.WORKSPACE_ENSURE_DIRS,
        )
        return ws_dir

    def test_valid_workspace_passes_and_allows_extreme_or_constant_probs(self, tmp_path):
        ws = self._seed_small_ws(tmp_path)
        # Constant 0.5 / 0.0 / 1.0 probabilities must pass when rationales are valid (strict invariant: no prob heuristics).
        _write_valid_outputs(ws, p_market=0.5, p_dataset=1.0)
        rep = V.validate_workspace(ws)
        assert rep["ok"] is True, rep["problems"]
        assert rep["stats"]["cells_valid"] == rep["stats"]["cells_expected"]
        assert rep["stats"]["rationales_present"] == rep["stats"]["rationales_expected"]

    def test_missing_or_bad_csv_fails(self, tmp_path):
        ws = self._seed_small_ws(tmp_path)
        rep0 = V.validate_workspace(ws)
        assert rep0["ok"] is False
        assert any("missing output/forecasts.csv" in p for p in rep0["problems"])

        _write_valid_outputs(ws)
        csv_path = ws / "output" / "forecasts.csv"
        lines = csv_path.read_text(encoding="utf-8").splitlines()
        # Drop last row -> missing cell
        csv_path.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
        rep_miss = V.validate_workspace(ws)
        assert rep_miss["ok"] is False
        assert any("missing cell" in p for p in rep_miss["problems"])

        # Duplicate row + out-of-range probability
        bad_row = lines[1].rsplit(",", 1)[0] + ",1.25"
        csv_path.write_text("\n".join([lines[0], bad_row, lines[1], *lines[2:]]) + "\n", encoding="utf-8")
        rep_bad = V.validate_workspace(ws)
        assert rep_bad["ok"] is False
        assert any("duplicate cell" in p for p in rep_bad["problems"])
        assert any("[0.0, 1.0]" in p for p in rep_bad["problems"])

    def test_anti_boilerplate_blocks_short_placeholders_duplicates_and_for_loop_templates(self, tmp_path):
        ws = self._seed_small_ws(tmp_path, n_q=6)
        _write_valid_outputs(ws)
        q_payload = json.loads((ws / "questions.json").read_text(encoding="utf-8"))
        rat_path = ws / "output" / "rationales.json"

        # A) Too short + placeholder
        short_rat = {
            q["rationale_key"]: {"rationale": "TODO p=0.5", "key_sources": []}
            for q in q_payload["questions"]
        }
        rat_path.write_text(json.dumps(short_rat), encoding="utf-8")
        rep_short = V.validate_workspace(ws)
        assert rep_short["ok"] is False
        assert any("too short" in p for p in rep_short["problems"])
        assert any("placeholder" in p for p in rep_short["problems"])

        # B) Classic Python for-loop f-string template interpolating source, id, question, and numbers
        loop_rat = {
            q["rationale_key"]: {
                "rationale": (
                    f"For {q['source']} question {q['id']} ({q['question']}), based on the freeze value "
                    f"on 2026-12-19 and historical base rates of {0.4 + 0.01 * idx:.2f}, I assign a calibrated estimate."
                ),
                "key_sources": [q.get("url") or "https://example.test"],
            }
            for idx, q in enumerate(q_payload["questions"])
        }
        rat_path.write_text(json.dumps(loop_rat), encoding="utf-8")
        rep_loop = V.validate_workspace(ws)
        assert rep_loop["ok"] is False
        assert any("templated/for-loop" in p or "Jaccard" in p for p in rep_loop["problems"])

    def test_english_word_tickers_do_not_corrupt_unrelated_rationales(self, tmp_path):
        tickers = ("ALL", "ARE", "NOW", "HAS", "LOW", "KEY", "WELL", "FAST", "DAY", "PAY", "AAPL")
        qs = [
            {
                "id": t,
                "source": "yfinance",
                "question": f"Will {t} close higher on {{resolution_date}} than on {{forecast_due_date}}?",
                "resolution_dates": ["2026-12-27"],
                "freeze_datetime": "2026-12-19T00:00:00+00:00",
                "freeze_datetime_value": 100.0 + idx,
                "url": f"https://example.test/yfinance/{t}",
            }
            for idx, t in enumerate(tickers)
        ]
        qset = {"forecast_due_date": "2026-12-20", "question_set": "2026-12-20-llm.json", "questions": qs}
        chunk = WA.plan_chunks(qs, chunk_size="all")[0]
        ws = tmp_path / "ws_tickers"
        fri_ws.prepare_workspace(
            ws,
            files=WA.build_workspace_files(chunk, qset),
            readonly=WA.WORKSPACE_READONLY,
            ensure_dirs=WA.WORKSPACE_ENSURE_DIRS,
        )

        # Direct check: common English words matching OTHER questions' tickers remain intact in AAPL's skeleton.
        sample_text = (
            "Margins are improving now as all losses are low and key drivers stay fast well before pay day."
        )
        toks = V._skeleton_tokens(
            sample_text,
            question_text="Will AAPL close higher on {resolution_date} than on {forecast_due_date}?",
            question_id="AAPL",
            source="yfinance",
        )
        assert "<id>" not in toks
        for word in ("are", "now", "all", "low", "key", "fast", "well", "pay", "day"):
            assert word in toks, f"common word {word!r} was corrupted in tokens: {toks}"

        # Substantive distinct rationales using those common English words pass cleanly.
        _write_valid_outputs(ws)
        q_payload = json.loads((ws / "questions.json").read_text(encoding="utf-8"))
        rat_path = ws / "output" / "rationales.json"
        rich_rat = {}
        custom_lines = [
            "Property catastrophe reserves are stabilizing now as reinsurance attachment points stay low and underwriting discipline holds.",
            "Life science lab leasing faces near-term oversupply, yet long-duration tenant rosters are well diversified across Boston and San Diego.",
            "Enterprise workflow subscription renewals are accelerating now while federal procurement cycles remain a key backlog catalyst.",
            "Toy and tabletop licensing revenue has seasonal holiday sensitivity, though digital tabletop margins are lifting operating leverage.",
            "Home improvement ticket sizes are low amid high mortgage rates, with pro-contractor volume offsetting sluggish DIY demand.",
            "Regional net interest margins are bottoming now as deposit betas plateau and commercial credit losses stay remarkably low.",
            "Senior housing occupancy is recovering fast after multi-year construction pauses tightened supply across suburban sunbelt markets.",
            "Industrial fastener daily sales are improving now as manufacturing PMI readings stabilize and onsite vending penetration grows.",
            "Payroll software seat growth is resilient today, though slower hiring velocity tempers float income on client tax balances.",
            "Payment processor enterprise volume is expanding fast while cross-border settlement take rates remain a key profitability pillar.",
            "Hardware replacement cycles are improving now as all inventory losses are low and key silicon upgrades stay fast well before pay day.",
        ]
        for q, line in zip(q_payload["questions"], custom_lines):
            rich_rat[q["rationale_key"]] = {"rationale": line, "key_sources": [q["url"]]}
        rat_path.write_text(json.dumps(rich_rat, indent=2), encoding="utf-8")
        rep_ok = V.validate_workspace(ws)
        assert rep_ok["ok"] is True, rep_ok["problems"]

        # Templated for-loop rationales across those same English-word tickers are still rejected.
        loop_rat = {
            q["rationale_key"]: {
                "rationale": (
                    f"For {q['source']} ticker {q['id']} ({q['question']}), based on freeze price "
                    f"on 2026-12-19 and trend estimate {0.45 + 0.01 * idx:.2f}, I assign a calibrated probability."
                ),
                "key_sources": [q["url"]],
            }
            for idx, q in enumerate(q_payload["questions"])
        }
        rat_path.write_text(json.dumps(loop_rat, indent=2), encoding="utf-8")
        rep_loop = V.validate_workspace(ws)
        assert rep_loop["ok"] is False
        assert any("templated/for-loop" in p or "Jaccard" in p for p in rep_loop["problems"])

    def test_validate_cli_json_exit_codes(self, tmp_path, capsys):
        ws = self._seed_small_ws(tmp_path)
        assert V.main([str(ws), "--json"]) == 1
        out_fail = json.loads(capsys.readouterr().out)
        assert out_fail["ok"] is False and out_fail["problems"]

        _write_valid_outputs(ws)
        assert V.main([str(ws), "--json"]) == 0
        out_ok = json.loads(capsys.readouterr().out)
        assert out_ok["ok"] is True and out_ok["problems"] == []


# ── 3. Sampling, chunking, seeding, and prompt parity ────────────────────────

def test_stratified_pilot_sampling_deterministic_and_proportional():
    qset = _make_synthetic_qset(n_per_market_src=30, n_per_dataset_src=30)
    qs = fb.questions_of(qset)
    s1 = WA.sample_stratified(qs, n_market=50, n_dataset=50, seed=42)
    s2 = WA.sample_stratified(qs, n_market=50, n_dataset=50, seed=42)
    s3 = WA.sample_stratified(qs, n_market=50, n_dataset=50, seed=99)

    assert len(s1) == 100
    assert sum(1 for q in s1 if fb.is_market(q)) == 50
    assert sum(1 for q in s1 if not fb.is_market(q)) == 50
    assert [(q["source"], q["id"]) for q in s1] == [(q["source"], q["id"]) for q in s2]
    assert [(q["source"], q["id"]) for q in s1] != [(q["source"], q["id"]) for q in s3]

    # All 7 sources (including serpapi) proportionally represented
    by_src = {}
    for q in s1:
        by_src[q["source"]] = by_src.get(q["source"], 0) + 1
    assert set(by_src) == {"kalshi", "polymarket", "metaculus", "acled", "fred", "serpapi", "yfinance"}
    assert sum(by_src[s] for s in ("kalshi", "polymarket", "metaculus")) == 50
    assert sum(by_src[s] for s in ("acled", "fred", "serpapi", "yfinance")) == 50


def test_chunk_planning_arm_b1_and_arm_b2():
    qset = _make_synthetic_qset(n_per_market_src=30, n_per_dataset_src=30)
    pilot = WA.sample_stratified(fb.questions_of(qset), n_market=50, n_dataset=50, seed=42)

    # Pilot Arm B1: 2x50 (market vs dataset)
    chunks_kind = WA.plan_chunks(pilot, chunk_size=50, group_by="kind")
    assert len(chunks_kind) == 2
    assert [len(c.questions) for c in chunks_kind] == [50, 50]
    assert [c.group for c in chunks_kind] == ["market", "dataset"]

    # Full-round style Arm B1: source-grouped with chunk cap
    full_qs = fb.questions_of(qset)  # 90 market (30 each) + 120 dataset (30 each) = 210
    chunks_src = WA.plan_chunks(full_qs, chunk_size=20, group_by="source")
    assert all(len(c.questions) <= 20 for c in chunks_src)
    assert sum(len(c.questions) for c in chunks_src) == len(full_qs)
    # Each chunk contains only a single source
    for c in chunks_src:
        assert len({q["source"] for q in c.questions}) == 1

    # Arm B2: monolithic 1x100
    chunks_mono = WA.plan_chunks(pilot, chunk_size="all", group_by="source")
    assert len(chunks_mono) == 1
    assert len(chunks_mono[0].questions) == 100
    assert chunks_mono[0].chunk_id == "chunk-01-all"


def test_workspace_seeding_preserves_exact_build_prompt_fields_and_baseline_parity():
    qset = _make_synthetic_qset(n_per_market_src=2, n_per_dataset_src=2)
    qs = fb.questions_of(qset)
    chunk = WA.plan_chunks(qs, chunk_size="all")[0]
    files = WA.build_workspace_files(chunk, qset)

    assert set(files) == {"README.md", "questions.json", "validate.py"}
    q_doc = json.loads(files["questions.json"])
    assert q_doc["forecast_due_date"] == "2026-12-20"
    assert q_doc["n_questions"] == len(qs)

    by_key = {(q["source"], str(q["id"])): q for q in q_doc["questions"]}
    for orig in qs:
        seeded = by_key[(orig["source"], str(orig["id"]))]
        assert seeded["prompt_text"] == fb.build_prompt(orig, "2026-12-20")
        if orig["id"].endswith("-000") and orig["source"] in fb.MARKET:
            # Zero freeze_datetime_value must be preserved verbatim (not dropped as falsy)
            assert seeded["freeze_datetime_value"] == 0
        if orig.get("background") == "N/A":
            assert "background" not in seeded

    # Neutral Baseline parity: no superforecasting pep-talk or required research floor
    readme_lower = files["README.md"].lower()
    assert "superforecaster" not in readme_lower
    assert "must call web_search" not in readme_lower
    assert "validate.py" in files["README.md"]

    # Valid fri-forecastd ForecastJobSpec v1
    spec = WA.build_service_job_spec(chunk, qset, model="google/gemini-4-neon", max_turns=250)
    assert spec["mode"] == "workspace"
    assert spec["execution"]["per_call_timeout_sec"] is None
    assert spec["execution"]["max_turns"] == 250
    assert spec["workspace"]["validate_script"] == "validate.py"
    assert spec["workspace"]["validate_args"] == ["--json"]
    assert set(WA.WORKSPACE_READONLY) <= set(spec["workspace"]["readonly"])


# ── 4. Synthetic end-to-end: dry-run, local (with real sandbox validation), service ──

def test_dry_run_exports_sampled_question_set_and_zero_spend_plan(tmp_path):
    qset = _make_synthetic_qset(n_per_market_src=10, n_per_dataset_src=10)
    qpath = tmp_path / "2026-12-20-llm.json"
    qpath.write_text(json.dumps(qset), encoding="utf-8")
    exported_qpath = tmp_path / "pilot_20.json"

    summary = WA.run_workspace_round(
        root=tmp_path / "arm-b1",
        question_set=qpath,
        model="google/gemini-4-neon",
        chunk_size="10",
        group_by="kind",
        sample_market=10,
        sample_dataset=10,
        sample_seed=42,
        export_question_set=exported_qpath,
        dry_run=True,
    )
    assert summary["dry_run"] is True
    assert summary["n_questions"] == 20
    assert summary["n_market"] == 10
    assert summary["n_dataset"] == 10
    assert summary["n_chunks"] == 2
    assert exported_qpath.is_file()
    exp = json.loads(exported_qpath.read_text(encoding="utf-8"))
    assert len(exp["questions"]) == 20
    for c in summary["chunks"]:
        assert Path(c["spec_path"]).is_file()
        assert (Path(c["workspace_dir"]) / "validate.py").is_file()


def test_local_end_to_end_with_sandbox_validation_resume_and_build(tmp_path):
    qset = _make_synthetic_qset(n_per_market_src=2, n_per_dataset_src=2)
    qpath = tmp_path / "pilot.json"
    pilot_qs = WA.sample_stratified(fb.questions_of(qset), n_market=4, n_dataset=4, seed=42)
    pilot_qset = WA.build_sampled_question_set(qset, pilot_qs, seed=42, n_market=4, n_dataset=4)
    qpath.write_text(json.dumps(pilot_qset), encoding="utf-8")

    calls: list[str] = []

    def fake_workspace_runner(model, prompt, **kwargs):
        ws_dir = Path(kwargs["workspace_dir"])
        calls.append(ws_dir.parent.name)
        sv = kwargs["submit_validator"]
        assert sv is not None

        # Verify submit_validator fails BEFORE output files exist (inside real sandbox if available)
        if fri_ws.detect_sandbox_backend() is not None:
            pre = fri_ws.validate_workspace_script({}, **sv["kwargs"])
            assert pre and any("missing output/forecasts.csv" in p for p in pre)

        _write_valid_outputs(ws_dir, p_market=0.35, p_dataset=0.65)

        if fri_ws.detect_sandbox_backend() is not None:
            post = fri_ws.validate_workspace_script({}, **sv["kwargs"])
            assert post == [], f"sandbox validation unexpectedly failed: {post}"

        trace = Path(kwargs["workdir"]) / "events.jsonl"
        events = [
            {"type": "tool_execution_start", "toolName": "web_search", "args": {"query": "macro"}},
            {"type": "tool_execution_start", "toolName": "read_page", "args": {"url": "https://example.test"}},
            {"type": "tool_execution_start", "toolName": "run_python", "args": {"script": "validate.py"}},
            {"type": "tool_execution_start", "toolName": "submit_forecast", "args": {}},
            {"type": "message_end", "message": {"role": "assistant", "usage": {"input": 4000, "output": 900, "reasoning": 600}}},
        ]
        trace.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
        return {
            "rc": 0,
            "workspace_dir": str(ws_dir),
            "trace": str(trace),
            "evidence": [
                {"tool": "web_search", "args": {"query": "macro"}, "result": {"cost_usd": 0.01}, "error": None},
                {"tool": "read_page", "args": {"url": "https://example.test"}, "result": {"cost_usd": 0.005}, "error": None},
            ],
            "usage": {
                "turns": 8,
                "input_tokens": 4000,
                "cached_tokens": 2000,
                "output_tokens": 900,
                "cost_usd": 0.12,
                "research_ok": 2,
                "research_failed": 0,
                "compactions": 0,
                "compaction_failures": 0,
                "refusals": 0,
            },
            "answer": {"rationale": "Done", "key_sources": []},
        }

    root = tmp_path / "arm-b1"
    res = WA.run_workspace_round(
        root=root,
        question_set=qpath,
        model="google/gemini-4-neon",
        chunk_size=4,
        group_by="kind",
        backend="local",
        workers=2,
        workspace_runner=fake_workspace_runner,
    )
    assert res["ready"] is True
    assert res["complete_questions"] == 8
    assert sorted(calls) == ["chunk-01-market", "chunk-02-dataset"]

    tel = res["telemetry"]
    assert tel["n_chunks"] == 2
    assert tel["exa_calls"] == 4
    assert tel["web_search_calls"] == 2
    assert tel["read_page_calls"] == 2
    assert tel["run_python_calls"] == 2
    assert tel["reasoning_tokens"] == 1200
    assert tel["chunks_validated_ok"] == 2
    assert tel["validate_first_try_ok"] == 2
    assert tel["total_cost_usd"] == pytest.approx(0.27, abs=1e-5)

    # Verify results.jsonl works directly with `forecastbench build`
    rc = fb.main([
        "build", "--root", str(root),
        "--member", "google/gemini-4-neon",
        "--name", "ws-pilot", "--model-org", "FRI", "--org", "Example Team", "--set-number", "1",
    ])
    assert rc == 0
    sub_path = root / "2026-12-20.example-team.1.json"
    fs = json.loads(sub_path.read_text(encoding="utf-8"))
    assert fb.validate(fs, pilot_qset) == []
    assert len(fs["forecasts"]) == 4 + 4 * 5  # 4 market + 4*5 dataset cells

    # Resumability: second invocation skips already-completed chunks (zero new calls)
    calls.clear()
    res2 = WA.run_workspace_round(
        root=root,
        question_set=qpath,
        model="google/gemini-4-neon",
        chunk_size=4,
        group_by="kind",
        backend="local",
        workers=2,
        workspace_runner=fake_workspace_runner,
    )
    assert calls == []
    assert res2["ready"] is True


def test_service_backend_end_to_end_with_tarball_extraction(tmp_path):
    qset = _make_synthetic_qset(n_per_market_src=2, n_per_dataset_src=2)
    pilot_qs = WA.sample_stratified(fb.questions_of(qset), n_market=3, n_dataset=3, seed=7)
    pilot_qset = WA.build_sampled_question_set(qset, pilot_qs, seed=7, n_market=3, n_dataset=3)
    qpath = tmp_path / "pilot6.json"
    qpath.write_text(json.dumps(pilot_qset), encoding="utf-8")

    class FakeServiceClient:
        def __init__(self):
            self.specs: dict[str, dict] = {}
            self.counter = 0

        def submit(self, spec: dict) -> dict:
            self.counter += 1
            jid = f"job-{self.counter}"
            self.specs[jid] = spec
            return {"job_id": jid, "status": "queued", "estimated_cost_usd": 8.3}

        def wait_for_job(self, job_id: str, **_kw) -> dict:
            return {"job_id": job_id, "status": "succeeded", "artifacts": ["workspace.tar.gz"]}

        def result(self, job_id: str) -> dict:
            # Matches real fri_forecaster.service.schema.aggregate_job_results():
            # no "evidence" inside models[0]; evidence.json is packaged in workspace.tar.gz.
            return {
                "job_id": job_id,
                "mode": "workspace",
                "status": "succeeded",
                "artifacts": ["workspace.tar.gz", "evidence.json"],
                "models": [{
                    "model_key": "gemini-4-neon",
                    "status": "succeeded",
                    "cost_usd": 0.45,
                    "research_cost_usd": 0.03,
                    "usage": {
                        "turns": 14,
                        "input_tokens": 18000,
                        "cached_tokens": 10000,
                        "output_tokens": 2400,
                        "compactions": 1,
                        "compaction_failures": 0,
                        "refusals": 0,
                    },
                }],
            }

        def download_artifact_to(self, job_id: str, name: str, dest: str | Path) -> int:
            assert name == "workspace.tar.gz"
            spec = self.specs[job_id]
            with tempfile.TemporaryDirectory() as td:
                tdp = Path(td)
                ws = tdp / "ws"
                ws.mkdir()
                (ws / "questions.json").write_text(spec["workspace"]["files"]["questions.json"], encoding="utf-8")
                _write_valid_outputs(ws, p_market=0.41, p_dataset=0.59)
                events = tdp / "events.jsonl"
                events.write_text(
                    json.dumps({"type": "tool_execution_start", "toolName": "web_search"}) + "\n"
                    + json.dumps({"type": "tool_execution_start", "toolName": "read_page"}) + "\n"
                    + json.dumps({"type": "tool_execution_start", "toolName": "read_page"}) + "\n"
                    + json.dumps({"type": "tool_execution_start", "toolName": "submit_forecast"}) + "\n"
                    + json.dumps({"type": "message_end", "message": {"role": "assistant", "usage": {"thinkingTokens": 1100}}}) + "\n",
                    encoding="utf-8",
                )
                evidence_file = tdp / "evidence.json"
                evidence_file.write_text(
                    json.dumps({
                        "evidence": [
                            {"model_key": "gemini-4-neon", "tool": "web_search", "result": {"cost_usd": 0.02}, "error": None},
                            {"model_key": "gemini-4-neon", "tool": "read_page", "result": {"cost_usd": 0.01}, "error": None},
                            {"model_key": "gemini-4-neon", "tool": "read_page", "result": None, "error": "timeout"},
                        ],
                    }),
                    encoding="utf-8",
                )
                with tarfile.open(dest, "w:gz") as tf:
                    tf.add(ws / "output" / "forecasts.csv", arcname="./workspaces/gemini-4-neon/output/forecasts.csv")
                    tf.add(ws / "output" / "rationales.json", arcname="./workspaces/gemini-4-neon/output/rationales.json")
                    tf.add(events, arcname="./events.jsonl")
                    tf.add(evidence_file, arcname="./evidence.json")
            return Path(dest).stat().st_size

    client = FakeServiceClient()
    root = tmp_path / "arm-b2"
    res = WA.run_workspace_round(
        root=root,
        question_set=qpath,
        model="google/gemini-4-neon",
        chunk_size="all",
        backend="service",
        client=client,
    )
    assert res["ready"] is True
    assert res["complete_questions"] == 6
    assert res["telemetry"]["n_chunks"] == 1
    assert res["telemetry"]["reasoning_tokens"] == 1100
    assert res["telemetry"]["exa_calls"] == 3
    assert res["telemetry"]["research_ok"] == 2
    assert res["telemetry"]["research_failed"] == 1
    assert res["telemetry"]["compactions"] == 1
    assert res["telemetry"]["chunks_validated_ok"] == 1
    assert res["telemetry"]["chunks"][0]["job_id"] == "job-1"
    assert (Path(res["member_dir"]) / "chunks" / "chunk-01-all" / "evidence.json").is_file()

    # Build submission from service-exported results
    rc = fb.main([
        "build", "--root", str(root),
        "--member", "google/gemini-4-neon",
        "--name", "ws-svc", "--model-org", "FRI", "--org", "Example Team", "--set-number", "1",
    ])
    assert rc == 0


def test_failed_validation_blocks_export_ready_and_preserves_workspace_for_resume(tmp_path, monkeypatch):
    qset = _make_synthetic_qset(n_per_market_src=2, n_per_dataset_src=2)
    pilot_qs = WA.sample_stratified(fb.questions_of(qset), n_market=4, n_dataset=4, seed=42)
    pilot_qset = WA.build_sampled_question_set(qset, pilot_qs, seed=42, n_market=4, n_dataset=4)
    qpath = tmp_path / "pilot_fail.json"
    qpath.write_text(json.dumps(pilot_qset), encoding="utf-8")

    def bad_rationales_runner(model, prompt, **kwargs):
        ws_dir = Path(kwargs["workspace_dir"])
        # Write 100% complete forecasts.csv, but templated for-loop rationales that fail validate.py.
        _write_valid_outputs(ws_dir, p_market=0.45, p_dataset=0.55)
        q_payload = json.loads((ws_dir / "questions.json").read_text(encoding="utf-8"))
        bad_rat = {
            q["rationale_key"]: {
                "rationale": (
                    f"For {q['source']} question {q['id']} ({q['question']}), based on freeze value "
                    f"on 2026-12-19 and base rate {0.4 + 0.01 * idx:.2f}, I assign a calibrated estimate."
                ),
                "key_sources": [],
            }
            for idx, q in enumerate(q_payload["questions"])
        }
        (ws_dir / "output" / "rationales.json").write_text(json.dumps(bad_rat), encoding="utf-8")
        return {
            "rc": 0,
            "workspace_dir": str(ws_dir),
            "usage": {"turns": 12, "input_tokens": 2000, "output_tokens": 400, "cost_usd": 0.05},
            "evidence": [],
            "answer": {},
        }

    root = tmp_path / "arm-fail"
    res = WA.run_workspace_round(
        root=root,
        question_set=qpath,
        model="google/gemini-4-neon",
        chunk_size=4,
        group_by="kind",
        backend="local",
        workers=1,
        workspace_runner=bad_rationales_runner,
    )
    assert res["ready"] is False
    assert res["complete_questions"] == 0
    assert res["telemetry"]["chunks_validated_ok"] == 0
    results_path = Path(res["results_jsonl"])
    assert not results_path.exists() or results_path.read_text(encoding="utf-8").strip() == ""
    # Workspace files remain intact under chunks/<id>/workspace/ so preserve_existing=True resume works.
    mdir = Path(res["member_dir"])
    assert (mdir / "chunks" / "chunk-01-market" / "workspace" / "output" / "forecasts.csv").is_file()

    # Verify CLI main() returns non-zero exit code when ready is False.
    monkeypatch.setattr(WA, "run_workspace_round", lambda **_kw: res)
    rc = WA.main([
        "--root", str(root),
        "--question-set", str(qpath),
        "--model", "google/gemini-4-neon",
        "--backend", "local",
    ])
    assert rc == 1


def test_partial_chunk_failure_blocks_ready_and_resumes_only_failed_chunk(tmp_path):
    qset = _make_synthetic_qset(n_per_market_src=2, n_per_dataset_src=2)
    pilot_qs = WA.sample_stratified(fb.questions_of(qset), n_market=4, n_dataset=4, seed=42)
    pilot_qset = WA.build_sampled_question_set(qset, pilot_qs, seed=42, n_market=4, n_dataset=4)
    qpath = tmp_path / "pilot_partial.json"
    qpath.write_text(json.dumps(pilot_qset), encoding="utf-8")

    calls: list[str] = []

    def partial_runner(model, prompt, **kwargs):
        ws_dir = Path(kwargs["workspace_dir"])
        cid = ws_dir.parent.name
        calls.append(cid)
        _write_valid_outputs(ws_dir, p_market=0.4, p_dataset=0.6)
        if cid == "chunk-02-dataset":
            # Drop rationales.json on chunk 2 so validation fails despite complete forecasts.csv.
            (ws_dir / "output" / "rationales.json").unlink()
        return {
            "rc": 0,
            "workspace_dir": str(ws_dir),
            "usage": {"turns": 5, "input_tokens": 1000, "output_tokens": 300, "cost_usd": 0.02},
            "evidence": [],
            "answer": {},
        }

    root = tmp_path / "arm-partial"
    res1 = WA.run_workspace_round(
        root=root,
        question_set=qpath,
        model="google/gemini-4-neon",
        chunk_size=4,
        group_by="kind",
        backend="local",
        workers=1,
        workspace_runner=partial_runner,
    )
    assert res1["ready"] is False
    assert res1["complete_questions"] == 4
    assert res1["telemetry"]["chunks_validated_ok"] == 1
    exported = fb.read_results(res1["results_jsonl"])
    assert len(exported) == 4
    assert all(src in fb.MARKET for src, _ in exported)

    # Resume with a fixed runner: chunk 1 is skipped, only chunk 2 reruns, and round becomes ready.
    calls.clear()

    def fixed_runner(model, prompt, **kwargs):
        ws_dir = Path(kwargs["workspace_dir"])
        calls.append(ws_dir.parent.name)
        assert (ws_dir / "output" / "forecasts.csv").is_file()  # preserved from failed attempt
        _write_valid_outputs(ws_dir, p_market=0.4, p_dataset=0.6)
        return {
            "rc": 0,
            "workspace_dir": str(ws_dir),
            "usage": {"turns": 4, "input_tokens": 900, "output_tokens": 250, "cost_usd": 0.02},
            "evidence": [],
            "answer": {},
        }

    res2 = WA.run_workspace_round(
        root=root,
        question_set=qpath,
        model="google/gemini-4-neon",
        chunk_size=4,
        group_by="kind",
        backend="local",
        workers=1,
        workspace_runner=fixed_runner,
    )
    assert calls == ["chunk-02-dataset"]
    assert res2["ready"] is True
    assert res2["complete_questions"] == 8
    assert res2["telemetry"]["chunks_validated_ok"] == 2


def test_service_backend_evidence_artifact_fallback_when_absent_from_tarball(tmp_path):
    qset = _make_synthetic_qset(n_per_market_src=2, n_per_dataset_src=2)
    pilot_qs = WA.sample_stratified(fb.questions_of(qset), n_market=2, n_dataset=2, seed=9)
    pilot_qset = WA.build_sampled_question_set(qset, pilot_qs, seed=9, n_market=2, n_dataset=2)
    qpath = tmp_path / "pilot4.json"
    qpath.write_text(json.dumps(pilot_qset), encoding="utf-8")

    class ArtifactFallbackClient:
        def __init__(self):
            self.specs: dict[str, dict] = {}
            self.artifact_calls: list[tuple[str, str]] = []

        def submit(self, spec: dict) -> dict:
            self.specs["job-fb"] = spec
            return {"job_id": "job-fb", "status": "queued"}

        def wait_for_job(self, job_id: str, **_kw) -> dict:
            return {"job_id": job_id, "status": "succeeded", "artifacts": ["workspace.tar.gz", "evidence.json"]}

        def result(self, job_id: str) -> dict:
            return {
                "job_id": job_id,
                "status": "succeeded",
                "artifacts": ["workspace.tar.gz", "evidence.json"],
                "models": [{"model_key": "gemini-4-neon", "status": "succeeded", "usage": {"turns": 5}}],
            }

        def download_artifact_to(self, job_id: str, name: str, dest: str | Path) -> int:
            spec = self.specs[job_id]
            with tempfile.TemporaryDirectory() as td:
                ws = Path(td) / "ws"
                ws.mkdir()
                (ws / "questions.json").write_text(spec["workspace"]["files"]["questions.json"], encoding="utf-8")
                _write_valid_outputs(ws)
                with tarfile.open(dest, "w:gz") as tf:
                    tf.add(ws / "output" / "forecasts.csv", arcname="workspaces/gemini-4-neon/output/forecasts.csv")
                    tf.add(ws / "output" / "rationales.json", arcname="workspaces/gemini-4-neon/output/rationales.json")
            return Path(dest).stat().st_size

        def artifact(self, job_id: str, name: str) -> bytes:
            self.artifact_calls.append((job_id, name))
            return json.dumps({
                "evidence": [
                    {"model_key": "gemini-4-neon", "tool": "web_search", "result": {"cost_usd": 0.015}, "error": None},
                    {"model_key": "gemini-4-neon", "tool": "read_page", "result": None, "error": "http 500"},
                ]
            }).encode("utf-8")

    client = ArtifactFallbackClient()
    res = WA.run_workspace_round(
        root=tmp_path / "arm-fb",
        question_set=qpath,
        model="google/gemini-4-neon",
        chunk_size="all",
        backend="service",
        client=client,
    )
    assert client.artifact_calls == [("job-fb", "evidence.json")]
    assert res["ready"] is True
    assert res["telemetry"]["research_ok"] == 1
    assert res["telemetry"]["research_failed"] == 1
    assert res["telemetry"]["research_cost_usd"] == pytest.approx(0.015)


def test_cli_dry_run_and_estimate_preflight(tmp_path, capsys):
    qset = _make_synthetic_qset(n_per_market_src=5, n_per_dataset_src=5)
    qpath = tmp_path / "qs.json"
    qpath.write_text(json.dumps(qset), encoding="utf-8")

    rc = WA.main([
        "--root", str(tmp_path / "dry"),
        "--question-set", str(qpath),
        "--model", "google/gemini-4-neon",
        "--chunk-size", "5",
        "--group-by", "kind",
        "--sample-market", "5",
        "--sample-dataset", "5",
        "--sample-seed", "42",
        "--dry-run",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["n_questions"] == 10
    assert out["n_chunks"] == 2
    assert out["estimated_total_cost_usd"] > 0

    class FakeEstimateClient:
        def __init__(self):
            self.calls = 0

        def estimate(self, spec: dict) -> dict:
            self.calls += 1
            assert spec["mode"] == "workspace"
            return {"ok": True, "estimated_cost_usd": 4.25}

    fake_client = FakeEstimateClient()
    est_summary = WA.run_workspace_round(
        root=tmp_path / "est",
        question_set=qpath,
        model="google/gemini-4-neon",
        chunk_size="5",
        group_by="kind",
        sample_market=5,
        sample_dataset=5,
        sample_seed=42,
        estimate_only=True,
        client=fake_client,
    )
    assert fake_client.calls == 2
    assert est_summary["estimated_total_cost_usd"] == pytest.approx(8.50)


def test_eci_weighted_resolves_newer_models_by_normalized_name(tmp_path):
    snap = tmp_path / "epoch_capabilities_index_2026-12-14.csv"
    snap.write_text(
        "Model,eci,eci_ci_low,eci_ci_high,date,Country (of organization),Organization\n"
        "Claude Fable 5.2,172.9,171,174,2026-11-15,United States of America,Anthropic\n"
        "Gemini 4 Neon,171.6,170,173,2026-11-20,United States of America,Google DeepMind\n"
        "GPT-6.2 Astra,171.4,170,173,2026-11-18,United States of America,OpenAI\n",
        encoding="utf-8",
    )
    manifests = [
        ("fable", {"model": "anthropic/claude-fable-5-2"}),
        ("neon", {"model": "google/gemini-4-neon"}),
        ("astra", {"model": "openai/gpt-6.2-astra"}),
    ]
    weights, ecis = fb.resolve_member_eci_weights(manifests, eci_snapshot=str(snap))
    assert ecis == {"fable": 172.9, "neon": 171.6, "astra": 171.4}
    assert weights["fable"] > weights["neon"] > weights["astra"]
    assert sum(weights.values()) == pytest.approx(1.0)


def test_eci_weighted_discovers_auto_models_beside_eci_snapshot(tmp_path):
    snap = tmp_path / "epoch_capabilities_index_2026-12-14.csv"
    snap.write_text(
        "Model,eci,eci_ci_low,eci_ci_high,date,Country (of organization),Organization\n"
        "Frontier Custom Release,174.0,173,175,2026-12-01,United States of America,ExampleLab\n",
        encoding="utf-8",
    )
    # Place auto_models.json next to snap without passing eci_dir.
    (tmp_path / "auto_models.json").write_text(
        json.dumps([
            {
                "key": "custom-alias",
                "model": "examplelab/internal-codename-v9",
                "epoch_name": "Frontier Custom Release",
                "lab": "ExampleLab",
            }
        ]),
        encoding="utf-8",
    )
    weights, ecis = fb.resolve_member_eci_weights(
        [("m1", {"model": "examplelab/internal-codename-v9"})],
        eci_snapshot=str(snap),
    )
    assert ecis == {"m1": 174.0}
    assert weights == {"m1": pytest.approx(1.0)}


def test_workspace_adapter_opt_in_block_prediction_markets_cli_and_default_empty(tmp_path):
    from fri_forecaster import tools as fri_tools

    qset = _make_synthetic_qset(n_per_market_src=2, n_per_dataset_src=2)
    qpath = tmp_path / "2026-12-20-llm.json"
    qpath.write_text(json.dumps(qset), encoding="utf-8")

    # Default ForecastBench run keeps block_domains empty.
    rc_default = WA.main([
        "--root", str(tmp_path / "default"),
        "--question-set", str(qpath),
        "--model", "google/gemini-4-neon",
        "--chunk-size", "all",
        "--dry-run",
    ])
    assert rc_default == 0
    default_spec = json.loads(
        next((tmp_path / "default").glob("members/*/chunks/*/job_spec.json")).read_text(encoding="utf-8")
    )
    assert default_spec["research"]["block_domains"] == []

    # Opt-in --block-prediction-markets + --block-domain populates research.block_domains cleanly.
    rc_blocked = WA.main([
        "--root", str(tmp_path / "blocked"),
        "--question-set", str(qpath),
        "--model", "google/gemini-4-neon",
        "--chunk-size", "all",
        "--block-prediction-markets",
        "--block-domain", "forecastbench.org",
        "--dry-run",
    ])
    assert rc_blocked == 0
    blocked_spec = json.loads(
        next((tmp_path / "blocked").glob("members/*/chunks/*/job_spec.json")).read_text(encoding="utf-8")
    )
    domains = blocked_spec["research"]["block_domains"]
    assert "oraclemarkets.io" in domains
    assert "forecast.agenticlearning.ai" in domains
    assert "terminal.vectorialdata.com" in domains
    assert "forecastbench.org" in domains
    assert set(fri_tools.BLOCKED_DOMAINS) <= set(domains)
    assert len(domains) == len(set(domains))

    # Local backend passes FORECASTER_BLOCK_DOMAINS in env only when configured.
    seen_envs: list[dict[str, str]] = []

    def fake_runner(model, prompt, **kwargs):
        seen_envs.append(dict(kwargs.get("env") or {}))
        _write_valid_outputs(Path(kwargs["workspace_dir"]), p_market=0.4, p_dataset=0.6)
        return {"rc": 0, "usage": {}, "evidence": []}

    WA.run_workspace_round(
        root=tmp_path / "local-blocked",
        question_set=qpath,
        model="google/gemini-4-neon",
        chunk_size="all",
        backend="local",
        workspace_runner=fake_runner,
        block_domains=fri_tools.BLOCKED_DOMAINS,
    )
    assert len(seen_envs) == 1
    env_domains = seen_envs[0][fri_tools.BLOCK_DOMAINS_ENV].split()
    assert env_domains == list(fri_tools.BLOCKED_DOMAINS)
    manifest = json.loads(
        next((tmp_path / "local-blocked").glob("members/*/manifest.json")).read_text(encoding="utf-8")
    )
    assert manifest["block_domains"] == list(fri_tools.BLOCKED_DOMAINS)


