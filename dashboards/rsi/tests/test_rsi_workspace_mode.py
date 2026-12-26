"""Tests for RSI Forecast-in-Environment workspace mode (`rsi_dashboard.workspace_mode` + `run.py`)."""
from __future__ import annotations

from datetime import datetime, timezone
import errno
import hashlib
import json
from pathlib import Path
from statistics import median
import sys

import pytest

from fri_forecaster import harness, prior_history, workspace as ws_mod
from fri_forecaster.service import validate_job_spec

from rsi_dashboard import prior, results, run, summarize, workspace_mode
from rsi_dashboard.instrument import fields, parse, synthetic


def _seed_legacy_rsi_run(
    folder: Path,
    *,
    day: str,
    survey: str,
    sections: list[dict],
    members: list[dict],
    overrides: dict[str, dict],
):
    folder.mkdir(parents=True, exist_ok=True)
    prompt = prior.build_prompt(day, survey, has_prior=False)
    digest = hashlib.sha256(prompt.encode()).hexdigest()
    plan = {
        "condition": "baseline",
        "search": "exa",
        "web_access": "full-web",
        "blocked_domains": [],
        "date": day,
        "survey": survey,
        "prompt": prompt,
        "prompt_sha256": digest,
        "aggregation": "median",
        "members": members,
    }
    run.save(folder / "plan.json", plan)

    responses = []
    for member in members:
        resp = synthetic(sections)
        ov = overrides.get(member["key"], {})
        for qid, vals in ov.get("answers", {}).items():
            resp["answers"][qid].update(vals)
        for sid, text in ov.get("rationales", {}).items():
            resp["rationales"][sid] = text
        run.save(
            folder / f"{member['key']}.json",
            {
                "search": "exa",
                "web_access": "full-web",
                "blocked_domains": [],
                "model": member["model"],
                "prompt_sha256": digest,
                "response": resp,
                "usage": {},
                "evidence": [],
            },
        )
        responses.append(resp)

    ens = {
        q["id"]: {f: median(r["answers"][q["id"]][f] for r in responses) for f in fields(q)}
        for s in sections
        for q in s["questions"]
    }
    run.save(
        folder / "ensemble.json",
        {
            "condition": "baseline",
            "search": "exa",
            "web_access": "full-web",
            "blocked_domains": [],
            "date": day,
            "prompt_sha256": digest,
            "models": [m["model"] for m in members],
            "answers": ens,
        },
    )


def _all_text(root: Path) -> str:
    parts = []
    for p in sorted(root.rglob("*")):
        if p.is_file():
            parts.append(p.relative_to(root).as_posix())
            parts.append(p.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


def _fake_summary_answer():
    return {
        "headline": "Workspace panel raised 2030 fast-year odds after reviewing prior rationales.",
        "overview": "Models consulted prior rounds in workspace and cited fresh coding-agent evidence.",
        "developments": [
            {
                "title": "Workspace prior-history update",
                "summary": "Models explained updates on Q3.2 and Q5.1 relative to prior ensemble rounds.",
                "questions": ["Q3.2", "Q5.1"],
            }
        ],
    }


def _assert_prompt_is_pointer_only(prompt: str, *, expect_prior_dir: bool):
    """Verify NEITHER the survey body NOR prior forecast data is dumped into the prompt."""
    assert len(prompt) < 1200, f"Prompt too long ({len(prompt)} chars); should be a short pointer"
    assert "survey.md" in prompt
    assert "survey.json" in prompt
    assert "forecast.json" in prompt
    assert "validate.py" in prompt
    # Survey content & resolution criteria must NEVER be inlined in the prompt.
    for forbidden_survey_text in (
        "What share of AI R&D work at the leading AI company",
        "CRUX 2",
        "AL5 share",
        "Resolution:",
        "### Q1.1",
        "### Q3.2",
        "file:///forecasts/prior-ensemble.json",
    ):
        assert forbidden_survey_text not in prompt, f"Survey/legacy text leaked into prompt: {forbidden_survey_text!r}"
    # Prior sentinel data must NEVER be inlined in the prompt.
    assert "SENTINEL_" not in prompt
    if expect_prior_dir:
        assert "prior_history/README.md" in prompt
        assert "prior_history/index.json" in prompt
    else:
        assert "prior_history" not in prompt


class TestRSIWorkspaceValidatorAndBwrap:
    def test_validate_script_and_bwrap_readonly_enforcement(self, tmp_path):
        if ws_mod.detect_sandbox_backend("bwrap") != "bwrap":
            pytest.skip("bwrap unavailable in test environment")

        survey = run.SOURCE.read_text(encoding="utf-8")
        sections = parse(survey)
        prior_rounds = [
            prior_history.make_round(
                run_id="20261201T000000Z",
                date="2026-12-01",
                ensemble={"answers": {"Q5.1": {"probability": 42}}},
                models=[
                    prior_history.make_model_record(
                        model="anthropic/m1",
                        label="M1",
                        answers={"Q5.1": {"probability": 42}},
                        rationales={"5": "SENTINEL_PRIOR_RATIONALE_M1"},
                    )
                ],
            )
        ]
        ph_bundle = prior_history.build_workspace_files(prior_rounds, scope="ensemble", append_prompt=False)
        base_files = workspace_mode.build_workspace_files("2026-12-14", survey, sections, history_scope="ensemble")
        ro = workspace_mode.workspace_readonly(history_scope="ensemble")

        ws = ws_mod.prepare_workspace(
            tmp_path / "ws",
            files={**base_files, **ph_bundle.files},
            readonly=ro,
        )

        # 1) Initial forecast.json skeleton fails validate.py & submit_validator cleanly.
        problems = ws_mod.validate_workspace_script(
            {},
            workspace_dir=ws,
            script="validate.py",
            args=["--json"],
            readonly=ro,
            sandbox_backend="bwrap",
        )
        assert len(problems) > 0
        assert any("Q1.1" in p or "rationale" in p for p in problems)

        # 2) Workspace tools block tampering with survey, validator, README, and prior_history.
        for ro_target in (
            "README.md",
            "survey.md",
            "survey.json",
            "validate.py",
            "prior_history/index.json",
            "prior_history/injected.txt",
        ):
            with pytest.raises(PermissionError, match="read-only"):
                ws_mod.tool_write({"path": ro_target, "content": "tampered"}, workspace_dir=ws, readonly=ro)

        # 3) Invalid forecast values (out-of-range probability, non-monotonic quantiles, bool) are rejected.
        bad_resp = synthetic(sections)
        bad_resp["answers"]["Q5.1"]["probability"] = 105
        bad_resp["answers"]["Q1.1"] = {"p10": 30, "p50": 20, "p90": 10}
        bad_resp["answers"]["Q1.3"] = {"p10": 0.5, "p50": 3.0, "p90": 7.0}
        bad_resp["rationales"]["1"] = "   "
        ws_mod.tool_write({"path": "forecast.json", "content": json.dumps(bad_resp)}, workspace_dir=ws, readonly=ro)
        bad_probs = ws_mod.validate_workspace_script(
            {},
            workspace_dir=ws,
            script="validate.py",
            args=["--json"],
            readonly=ro,
            sandbox_backend="bwrap",
        )
        assert any("Q5.1" in p and "maximum" in p for p in bad_probs)
        assert any("Q1.1" in p and "non-decreasing" in p for p in bad_probs)
        assert any("Q1.3" in p for p in bad_probs)
        assert any("section '1'" in p for p in bad_probs)

        # 4) Valid forecast.json passes validate.py inside bwrap AND host-side load_workspace_forecast.
        good_resp = synthetic(sections)
        ws_mod.tool_write(
            {"path": "forecast.json", "content": json.dumps(good_resp, indent=2) + "\n"},
            workspace_dir=ws,
            readonly=ro,
        )
        ok_probs = ws_mod.validate_workspace_script(
            {},
            workspace_dir=ws,
            script="validate.py",
            args=["--json"],
            readonly=ro,
            sandbox_backend="bwrap",
        )
        assert ok_probs == []
        loaded = workspace_mode.load_workspace_forecast(ws, sections)
        assert loaded == good_resp

        # 5) Real bwrap sandbox enforces kernel EROFS on survey.md, validate.py, and prior_history/.
        probe = """
import errno, json, os, pathlib
outcomes = {}
for name, target in [
    ("survey_md", "survey.md"),
    ("survey_json", "survey.json"),
    ("validate_py", "validate.py"),
    ("prior_index", "prior_history/index.json"),
    ("prior_create", "prior_history/evil.txt"),
]:
    try:
        pathlib.Path(target).write_text("pwn", encoding="utf-8")
        outcomes[name] = "ALLOWED"
    except OSError as e:
        outcomes[name] = e.errno
try:
    os.chmod("prior_history/index.json", 0o644)
    outcomes["prior_chmod"] = "ALLOWED"
except OSError as e:
    outcomes["prior_chmod"] = e.errno
# Reading survey and prior_history works inside sandbox.
assert "AL5 share" in pathlib.Path("survey.md").read_text(encoding="utf-8")
idx = json.loads(pathlib.Path("prior_history/index.json").read_text(encoding="utf-8"))
assert idx["round_count"] == 1
print(json.dumps(outcomes))
"""
        py_res = ws_mod.run_sandboxed_python(ws, code=probe, readonly=ro, sandbox_backend="bwrap")
        assert py_res["ok"] is True, py_res["stderr"]
        outcomes = json.loads(py_res["stdout"].strip())
        for k, err_code in outcomes.items():
            assert err_code in (errno.EROFS, errno.EACCES, errno.EPERM), f"{k} was not blocked: {outcomes}"


class TestRSIWorkspaceRunnerEndToEnd:
    def _make_panel(self, day: str):
        members = [
            {"key": "m1", "model": "anthropic/m1", "label": "M1", "eci": 170.0, "weight": 0.666667},
            {"key": "m2", "model": "openai/m2", "label": "M2", "eci": 165.0, "weight": 0.333333},
        ]
        provenance = {
            "set": "eci_top4_1perlab",
            "rule": "one_per_lab",
            "k": 2,
            "snapshot": day,
            "weighting": {"method": "eci_gap_exp", "half_life": 5.0},
            "members": [
                {"label": m["label"], "model": m["model"], "eci": m["eci"], "weight": m["weight"]}
                for m in members
            ],
        }
        return members, provenance

    def test_workspace_sees_last_forecast_defaults_to_ensemble_all_rounds_and_roundtrips(self, tmp_path, monkeypatch):
        if ws_mod.detect_sandbox_backend("bwrap") != "bwrap":
            pytest.skip("bwrap unavailable in test environment")

        survey = run.SOURCE.read_text(encoding="utf-8")
        sections = parse(survey)
        day = datetime.now(timezone.utc).date().isoformat()
        members, provenance = self._make_panel(day)

        # Seed TWO historical completed runs to verify ALL prior rounds are exposed by default.
        state_results = tmp_path / "state-results"
        _seed_legacy_rsi_run(
            state_results / "20261201T120000.000000Z",
            day="2026-12-01",
            survey=survey,
            sections=sections,
            members=members,
            overrides={
                "m1": {"answers": {"Q3.2": {"probability": 40}}, "rationales": {"3": "SENTINEL_M1_DEC01"}},
                "m2": {"answers": {"Q3.2": {"probability": 20}}, "rationales": {"3": "SENTINEL_M2_DEC01"}},
            },
        )
        _seed_legacy_rsi_run(
            state_results / "20261208T120000.000000Z",
            day="2026-12-08",
            survey=survey,
            sections=sections,
            members=members,
            overrides={
                "m1": {"answers": {"Q3.2": {"probability": 50}}, "rationales": {"3": "SENTINEL_M1_DEC08"}},
                "m2": {"answers": {"Q3.2": {"probability": 30}}, "rationales": {"3": "SENTINEL_M2_DEC08"}},
            },
        )

        attempts_dir = tmp_path / "attempts-job"
        attempts_dir.mkdir()
        monkeypatch.setenv("RSI_RESULTS", str(state_results))
        monkeypatch.setattr(run.panel, "panel", lambda **kw: (members, provenance))
        monkeypatch.setattr(run.keys, "load_keys", lambda: ["EXA_API_KEY"])

        forecast_calls = []
        summary_calls = []

        def scripted_harness(**kw):
            if kw.get("research_tools") == ():
                summary_calls.append(kw)
                return {"answer": _fake_summary_answer(), "usage": {"cost_usd": 0.01}, "evidence": []}

            forecast_calls.append(kw)
            _assert_prompt_is_pointer_only(kw["prompt"], expect_prior_dir=True)

            # Inspect extra_tools and submit_validator wired by workspace.run.
            tools_by_name = {t["name"]: t for t in (kw.get("extra_tools") or ())}
            assert {"read", "write", "edit", "ls", "grep", "run_python"} <= set(tools_by_name)
            ws_dir = Path(tools_by_name["read"]["handler"]["kwargs"]["workspace_dir"])
            ro = tools_by_name["write"]["handler"]["kwargs"]["readonly"]
            assert "prior_history" in ro
            assert "survey.md" in ro
            assert "survey.json" in ro
            assert "validate.py" in ro

            # Both historical rounds + full rationales from BOTH models are mounted in prior_history/.
            ph_text = _all_text(ws_dir / "prior_history")
            for sentinel in (
                "SENTINEL_M1_DEC01",
                "SENTINEL_M2_DEC01",
                "SENTINEL_M1_DEC08",
                "SENTINEL_M2_DEC08",
            ):
                assert sentinel in ph_text

            # submit_validator rejects before forecast.json is filled.
            sv = kw["submit_validator"]
            assert sv["module"] == "fri_forecaster.workspace"
            assert sv["function"] == "validate_workspace_script"
            pre_probs = ws_mod.validate_workspace_script({}, **sv["kwargs"])
            assert pre_probs

            # Model writes complete forecast.json and passes submit_validator.
            ans = synthetic(sections)
            ans["answers"]["Q3.2"]["probability"] = 60 if kw["model"] == "anthropic/m1" else 42
            ans["rationales"]["3"] = f"SENTINEL_WS_RUN3_{kw['model']}: moved Q3.2 up from 40%."
            ws_mod.tool_write(
                {"path": "forecast.json", "content": json.dumps(ans, indent=2) + "\n"},
                workspace_dir=str(ws_dir),
                readonly=ro,
            )
            post_probs = ws_mod.validate_workspace_script({}, **sv["kwargs"])
            assert post_probs == []

            return {
                "cells": {},
                "answer": {"rationale": f"Summary for {kw['model']}", "key_sources": ["https://example.org/src"]},
                "usage": {"turns": 5, "cost_usd": 0.12},
                "evidence": [],
                "rc": 0,
            }

        monkeypatch.setattr(harness, "run", scripted_harness)
        monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run", "--workspace", "--out", str(attempts_dir)])
        run.main()

        new_run, = attempts_dir.iterdir()
        assert len(forecast_calls) == 2
        assert len(summary_calls) == 1
        assert "40% -> 54%" in summary_calls[0]["prompt"]  # prior median=40; new ECI weighted (60*2+42*1)/3=54

        plan = json.loads((new_run / "plan.json").read_text(encoding="utf-8"))
        assert plan["execution_mode"] == "workspace"
        assert plan["history_scope"] == "ensemble"
        assert plan["prior_history"]["rounds"] == 2
        assert plan["prior_history"]["scope"] == "ensemble"
        assert "prior_snapshot" not in plan

        # Move completed workspace run into state_results and verify backwards-compatible loading!
        dest = state_results / new_run.name
        new_run.rename(dest)
        loaded = results.load_run(dest, survey, sections)
        assert loaded["web_access"] == "sees-last-forecast"
        assert loaded["answers"]["Q3.2"]["probability"] == 54.0
        assert loaded["weekly_summary"]["prior_date"] == "2026-12-08"

        all_runs = results.load_runs(state_results, survey, sections, publication=True)
        assert len(all_runs) == 3
        assert [r["date"] for r in all_runs] == ["2026-12-01", "2026-12-08", day]

        # A subsequent run can load this workspace run into prior_history cleanly!
        next_rounds = prior.load_workspace_history(state_results, survey, sections)
        assert len(next_rounds) == 3
        assert "SENTINEL_WS_RUN3_anthropic/m1" in json.dumps(next_rounds[-1])

        # Tampering with frozen prior-history.json fails closed in load_run.
        (dest / workspace_mode.PRIOR_HISTORY_FILE).write_text("{}\n", encoding="utf-8")
        with pytest.raises(ValueError, match="hash mismatch"):
            results.load_run(dest, survey, sections)

    def test_workspace_self_scope_isolates_models_and_blind_none_omits_history(self, tmp_path, monkeypatch):
        if ws_mod.detect_sandbox_backend("bwrap") != "bwrap":
            pytest.skip("bwrap unavailable in test environment")

        survey = run.SOURCE.read_text(encoding="utf-8")
        sections = parse(survey)
        day = datetime.now(timezone.utc).date().isoformat()
        members, provenance = self._make_panel(day)

        state_results = tmp_path / "state-results"
        _seed_legacy_rsi_run(
            state_results / "20261208T120000.000000Z",
            day="2026-12-08",
            survey=survey,
            sections=sections,
            members=members,
            overrides={
                "m1": {"answers": {"Q5.1": {"probability": 77}}, "rationales": {"5": "SENTINEL_SELF_M1_ONLY"}},
                "m2": {"answers": {"Q5.1": {"probability": 23}}, "rationales": {"5": "SENTINEL_SELF_M2_ONLY"}},
            },
        )
        monkeypatch.setenv("RSI_RESULTS", str(state_results))
        monkeypatch.setattr(run.panel, "panel", lambda **kw: (members, provenance))
        monkeypatch.setattr(run.keys, "load_keys", lambda: ["EXA_API_KEY"])

        # 1) --workspace --history-scope self
        self_out = tmp_path / "self-run"
        self_out.mkdir()
        seen_ws: dict[str, Path] = {}
        seen_prompts: dict[str, str] = {}

        def self_harness(**kw):
            tools_by_name = {t["name"]: t for t in kw["extra_tools"]}
            ws_dir = Path(tools_by_name["read"]["handler"]["kwargs"]["workspace_dir"])
            ro = tools_by_name["write"]["handler"]["kwargs"]["readonly"]
            seen_ws[kw["model"]] = ws_dir
            seen_prompts[kw["model"]] = kw["prompt"]
            _assert_prompt_is_pointer_only(kw["prompt"], expect_prior_dir=True)
            ws_mod.tool_write(
                {"path": "forecast.json", "content": json.dumps(synthetic(sections))},
                workspace_dir=str(ws_dir),
                readonly=ro,
            )
            return {"cells": {}, "answer": {"rationale": "ok"}, "usage": {}, "evidence": [], "rc": 0}

        monkeypatch.setattr(harness, "run", self_harness)
        monkeypatch.setattr(
            sys,
            "argv",
            ["rsi_dashboard.run", "--workspace", "--history-scope", "self", "--out", str(self_out), "--no-summary"],
        )
        run.main()

        # Both models received the exact same short prompt (no per-model drift).
        assert seen_prompts["anthropic/m1"] == seen_prompts["openai/m2"]

        m1_dump = _all_text(seen_ws["anthropic/m1"] / "prior_history")
        m2_dump = _all_text(seen_ws["openai/m2"] / "prior_history")
        assert "SENTINEL_SELF_M1_ONLY" in m1_dump
        assert "SENTINEL_SELF_M2_ONLY" not in m1_dump
        assert "openai/m2" not in m1_dump
        assert '"ensemble"' not in m1_dump

        assert "SENTINEL_SELF_M2_ONLY" in m2_dump
        assert "SENTINEL_SELF_M1_ONLY" not in m2_dump
        assert "anthropic/m1" not in m2_dump
        assert '"ensemble"' not in m2_dump

        run_dir, = self_out.iterdir()
        loaded = results.load_run(run_dir, survey, sections)
        assert len(loaded["models"]) == 2

        # 2) Condition A blind (--workspace --condition full-web -> default history_scope='none')
        blind_out = tmp_path / "blind-run"
        blind_out.mkdir()
        blind_ws: list[Path] = []

        def blind_harness(**kw):
            tools_by_name = {t["name"]: t for t in kw["extra_tools"]}
            ws_dir = Path(tools_by_name["read"]["handler"]["kwargs"]["workspace_dir"])
            ro = tools_by_name["write"]["handler"]["kwargs"]["readonly"]
            blind_ws.append(ws_dir)
            _assert_prompt_is_pointer_only(kw["prompt"], expect_prior_dir=False)
            assert not (ws_dir / "prior_history").exists()
            ws_mod.tool_write(
                {"path": "forecast.json", "content": json.dumps(synthetic(sections))},
                workspace_dir=str(ws_dir),
                readonly=ro,
            )
            return {"cells": {}, "answer": {"rationale": "blind"}, "usage": {}, "evidence": [], "rc": 0}

        monkeypatch.setattr(harness, "run", blind_harness)
        monkeypatch.setattr(
            sys,
            "argv",
            ["rsi_dashboard.run", "--workspace", "--condition", "full-web", "--out", str(blind_out), "--no-summary"],
        )
        run.main()

        assert len(blind_ws) == 2
        blind_run_dir, = blind_out.iterdir()
        blind_plan = json.loads((blind_run_dir / "plan.json").read_text(encoding="utf-8"))
        assert blind_plan["history_scope"] == "none"
        assert "prior_history" not in blind_plan
        assert results.load_run(blind_run_dir, survey, sections)["web_access"] == "full-web"

    def test_workspace_fails_closed_without_prior_and_resumes_cleanly(self, tmp_path, monkeypatch):
        survey = run.SOURCE.read_text(encoding="utf-8")
        sections = parse(survey)
        day = datetime.now(timezone.utc).date().isoformat()
        members, provenance = self._make_panel(day)

        monkeypatch.delenv("RSI_RESULTS", raising=False)
        monkeypatch.setattr(run.panel, "panel", lambda **kw: (members, provenance))
        monkeypatch.setattr(run.keys, "load_keys", lambda: ["EXA_API_KEY"])

        # Fails closed when no prior run exists and --allow-no-prior is omitted.
        monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run", "--workspace", "--out", str(tmp_path), "--no-summary"])
        with pytest.raises(ValueError, match="requires a prior completed run"):
            run.main()
        assert list(tmp_path.iterdir()) == []

        # With --allow-no-prior, fails on m2 first, then --resume recovers ONLY m2.
        calls = []

        def flaky_harness(**kw):
            calls.append(kw["model"])
            tools_by_name = {t["name"]: t for t in kw["extra_tools"]}
            ws_dir = Path(tools_by_name["read"]["handler"]["kwargs"]["workspace_dir"])
            ro = tools_by_name["write"]["handler"]["kwargs"]["readonly"]
            if kw["model"] == "openai/m2" and calls.count("openai/m2") == 1:
                # Leave forecast.json incomplete on first attempt.
                return {"cells": {}, "answer": {"rationale": "incomplete"}, "usage": {}, "evidence": [], "rc": 0}
            ws_mod.tool_write(
                {"path": "forecast.json", "content": json.dumps(synthetic(sections))},
                workspace_dir=str(ws_dir),
                readonly=ro,
            )
            return {"cells": {}, "answer": {"rationale": "ok"}, "usage": {}, "evidence": [], "rc": 0}

        monkeypatch.setattr(harness, "run", flaky_harness)
        monkeypatch.setattr(
            sys,
            "argv",
            ["rsi_dashboard.run", "--workspace", "--out", str(tmp_path), "--allow-no-prior", "--no-summary"],
        )
        with pytest.raises(ValueError, match="m2: invalid workspace forecast"):
            run.main()

        run_dir, = tmp_path.iterdir()
        assert (run_dir / "m1.json").is_file()
        assert not (run_dir / "m2.json").exists()

        monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run", "--resume", str(run_dir), "--no-summary"])
        run.main()
        assert sorted(calls) == ["anthropic/m1", "openai/m2", "openai/m2"]
        assert (run_dir / "ensemble.json").is_file()
        assert results.load_run(run_dir, survey, sections)["web_access"] == "sees-last-forecast"

    def test_seed_budget_trimming_and_service_job_spec(self):
        survey = run.SOURCE.read_text(encoding="utf-8")
        sections = parse(survey)
        base_files = workspace_mode.build_workspace_files("2026-12-14", survey, sections, history_scope="ensemble")

        # Create 3 rounds with sizeable rationales and verify tight budget trims oldest first.
        rounds = [
            prior_history.make_round(
                run_id=f"2026-12-0{i}T0000Z",
                date=f"2026-12-0{i}",
                ensemble={"answers": {"Q5.1": {"probability": 40 + i}}},
                models=[
                    prior_history.make_model_record(
                        model="anthropic/m1",
                        label="M1",
                        answers={"Q5.1": {"probability": 40 + i}},
                        rationales={"5": f"ROUND_{i}_" + ("x" * 20_000)},
                    )
                ],
            )
            for i in (1, 2, 3)
        ]

        # Under default 6 MiB budget, all 3 rounds are kept.
        kept_all, trimmed_all = workspace_mode.fit_rounds_to_budget(rounds, base_files=base_files, scope="ensemble")
        assert len(kept_all) == 3
        assert trimmed_all == 0

        # Under a tight budget (~60 KiB above base files), oldest round(s) are trimmed while keeping latest.
        base_bytes = sum(len(v.encode("utf-8")) for v in base_files.values())
        kept_tight, trimmed_tight = workspace_mode.fit_rounds_to_budget(
            rounds,
            base_files=base_files,
            scope="ensemble",
            max_bytes=base_bytes + 55_000,
        )
        assert 1 <= len(kept_tight) < 3
        assert trimmed_tight == 3 - len(kept_tight)
        assert kept_tight[-1]["run_id"] == "2026-12-03T0000Z"

        # Canonical fri-forecastd ForecastJobSpec v1 validates cleanly with pointer-only prompt.
        spec = workspace_mode.build_service_job_spec(
            day="2026-12-14",
            survey=survey,
            sections=sections,
            prior_rounds=rounds,
            history_scope="ensemble",
            ensemble={"rule": "explicit", "models": ["anthropic/m1"]},
        )
        norm = validate_job_spec(spec)
        assert norm["mode"] == "workspace"
        assert norm["project"] == "rsi"
        assert norm["execution"]["max_turns"] is None
        assert norm["execution"]["per_call_timeout_sec"] is None
        assert norm["workspace"]["validate_script"] == "validate.py"
        assert norm["workspace"]["validate_args"] == ["--json"]
        assert "prior_history" in norm["workspace"]["readonly"]
        assert "survey.md" in norm["workspace"]["readonly"]
        assert "survey.json" in norm["workspace"]["readonly"]
        assert norm["workspace"]["prior_history"]["scope"] == "ensemble"
        assert len(norm["workspace"]["prior_history"]["rounds"]) == 3
        _assert_prompt_is_pointer_only(norm["prompt"], expect_prior_dir=True)

    def test_workspace_excluded_questions_and_max_history_rounds(self, tmp_path, monkeypatch):
        if ws_mod.detect_sandbox_backend("bwrap") != "bwrap":
            pytest.skip("bwrap unavailable in test environment")

        from dashboard import resolutions

        survey = run.SOURCE.read_text(encoding="utf-8")
        sections = parse(survey)
        day = datetime.now(timezone.utc).date().isoformat()
        members, provenance = self._make_panel(day)

        state_results = tmp_path / "state-results"
        _seed_legacy_rsi_run(
            state_results / "20261201T120000.000000Z",
            day="2026-12-01",
            survey=survey,
            sections=sections,
            members=members,
            overrides={"m1": {"rationales": {"1": "SENTINEL_OLD_DEC01"}}},
        )
        _seed_legacy_rsi_run(
            state_results / "20261208T120000.000000Z",
            day="2026-12-08",
            survey=survey,
            sections=sections,
            members=members,
            overrides={"m1": {"rationales": {"1": "SENTINEL_NEW_DEC08"}}},
        )

        # Mark Q1.1 as resolved so it is excluded from survey.md, survey.json, forecast.json, and validate.py.
        monkeypatch.setattr(resolutions, "resolved_targets", lambda *a, **kw: {resolutions.Target("Q1.1", "", 1)})
        monkeypatch.setenv("RSI_RESULTS", str(state_results))
        monkeypatch.setattr(run.panel, "panel", lambda **kw: (members, provenance))
        monkeypatch.setattr(run.keys, "load_keys", lambda: ["EXA_API_KEY"])

        out_dir = tmp_path / "ws-excluded"
        out_dir.mkdir()

        from rsi_dashboard.instrument import selected_sections as sel_sec

        open_sections = sel_sec(sections, ["Q1.1"])

        def scripted(**kw):
            tools_by_name = {t["name"]: t for t in kw["extra_tools"]}
            ws_dir = Path(tools_by_name["read"]["handler"]["kwargs"]["workspace_dir"])
            ro = tools_by_name["write"]["handler"]["kwargs"]["readonly"]
            _assert_prompt_is_pointer_only(kw["prompt"], expect_prior_dir=True)

            # survey.json and forecast.json exclude Q1.1; prior_history capped to 1 round.
            sjson = json.loads((ws_dir / "survey.json").read_text(encoding="utf-8"))
            qids = {q["id"] for s in sjson["sections"] for q in s["questions"]}
            assert "Q1.1" not in qids and "Q1.2" in qids
            fjson = json.loads((ws_dir / "forecast.json").read_text(encoding="utf-8"))
            assert "Q1.1" not in fjson["answers"] and "Q1.2" in fjson["answers"]

            ph_text = _all_text(ws_dir / "prior_history")
            assert "SENTINEL_NEW_DEC08" in ph_text
            assert "SENTINEL_OLD_DEC01" not in ph_text

            ws_mod.tool_write(
                {"path": "forecast.json", "content": json.dumps(synthetic(open_sections))},
                workspace_dir=str(ws_dir),
                readonly=ro,
            )
            assert ws_mod.validate_workspace_script({}, **kw["submit_validator"]["kwargs"]) == []
            return {"cells": {}, "answer": {"rationale": "ok"}, "usage": {}, "evidence": [], "rc": 0}

        monkeypatch.setattr(harness, "run", scripted)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "rsi_dashboard.run",
                "--workspace",
                "--max-history-rounds",
                "1",
                "--out",
                str(out_dir),
                "--no-summary",
            ],
        )
        run.main()

        run_dir, = out_dir.iterdir()
        loaded = results.load_run(run_dir, survey, sections)
        assert "Q1.1" not in loaded["answers"]
        assert "Q1.2" in loaded["answers"]

    def test_workspace_mode_always_active_and_inline_rejected(self, tmp_path, monkeypatch):
        """RSI runs workspace mode unconditionally, rejects --inline, and refuses resuming legacy inline plans."""
        survey = run.SOURCE.read_text(encoding="utf-8")
        sections = parse(survey)
        day = datetime.now(timezone.utc).date().isoformat()
        members, provenance = self._make_panel(day)

        state_results = tmp_path / "state-results"
        _seed_legacy_rsi_run(
            state_results / "20261211T020003.351510Z",
            day="2026-12-11",
            survey=survey,
            sections=sections,
            members=members,
            overrides={"m1": {"rationales": {"3": "SENTINEL_DEC11_PRIOR"}}},
        )
        monkeypatch.setenv("RSI_RESULTS", str(state_results))
        monkeypatch.delenv("DASHBOARD_SCHEDULED_FORECAST", raising=False)
        monkeypatch.setattr(run.panel, "panel", lambda **kw: (members, provenance))
        monkeypatch.setattr(run.keys, "load_keys", lambda: ["EXA_API_KEY"])

        # 1) Plain invocation without --workspace or DASHBOARD_SCHEDULED_FORECAST runs workspace mode with ensemble history.
        ws_out = tmp_path / "ws-default"
        ws_out.mkdir()
        ws_calls = []

        def ws_harness(**kw):
            ws_calls.append(kw)
            tools_by_name = {t["name"]: t for t in kw["extra_tools"]}
            ws_dir = Path(tools_by_name["read"]["handler"]["kwargs"]["workspace_dir"])
            ro = tools_by_name["write"]["handler"]["kwargs"]["readonly"]
            _assert_prompt_is_pointer_only(kw["prompt"], expect_prior_dir=True)
            assert "SENTINEL_DEC11_PRIOR" in _all_text(ws_dir / "prior_history")
            ws_mod.tool_write(
                {"path": "forecast.json", "content": json.dumps(synthetic(sections))},
                workspace_dir=str(ws_dir),
                readonly=ro,
            )
            return {"cells": {}, "answer": {"rationale": "ok"}, "usage": {}, "evidence": [], "rc": 0}

        monkeypatch.setattr(harness, "run", ws_harness)
        monkeypatch.setattr(
            sys,
            "argv",
            ["rsi_dashboard.run", "--condition", "sees-last-forecast", "--out", str(ws_out), "--no-summary"],
        )
        run.main()
        assert len(ws_calls) == 2
        run_dir, = ws_out.iterdir()
        plan = json.loads((run_dir / "plan.json").read_text(encoding="utf-8"))
        assert plan["execution_mode"] == "workspace"
        assert plan["history_scope"] == "ensemble"
        assert plan["prior_history"]["rounds"] == 1
        assert plan["prior_history"]["scope"] == "ensemble"
        assert "prior_snapshot" not in plan

        # 2) --inline is removed and rejected with exit 2.
        monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run", "--inline"])
        with pytest.raises(SystemExit) as exc:
            run.main()
        assert exc.value.code == 2

        # 3) Resuming a legacy inline plan raises a clear error.
        legacy_dir = state_results / "20261211T020003.351510Z"
        legacy_plan = json.loads((legacy_dir / "plan.json").read_text(encoding="utf-8"))
        with pytest.raises(ValueError, match="Legacy inline RSI runs are no longer supported"):
            run.execute(legacy_dir, legacy_plan)

    PANELISTS = [
        ("claude-opus-5-6", "anthropic/claude-opus-5-6", "Opus 5.6", "Claude Opus 5.6", "Anthropic", 176.0),
        ("gpt-6.3-astra", "openai/responses/gpt-6.3-astra", "GPT-6.3 Astra", "GPT-6.3 Astra", "OpenAI", 175.0),
        ("gemini-4-neon", "gemini/gemini-4-neon", "Gemini 4 Neon", "Gemini 4 Neon", "Google", 171.0),
        ("muse-wonder", "meta/muse-wonder", "Muse Wonder", "Muse Wonder", "Meta", 162.0),
    ]
    OPUS, GPT, GEMINI, MUSE = [p[1] for p in PANELISTS]

    def _four_lab_run(self, tmp_path, monkeypatch, stopped):
        """A run of a full panel. `stopped`: {model: how its call ends}, "refused",
        "recovered" (refused once, then submitted) or "api-error". Every other
        model answers, each with its own probability. -> (run(argv), calls)"""
        from fri_forecaster import panel

        sections = parse(run.SOURCE.read_text(encoding="utf-8"))
        weights = panel.eci_weights([p[5] for p in self.PANELISTS], half_life=5.0)
        members = [{"key": key, "model": model, "label": label, "epoch_name": name, "lab": lab, "eci": eci,
                    "rank": i + 1, "weight": round(w, 6)}
                   for i, ((key, model, label, name, lab, eci), w) in enumerate(zip(self.PANELISTS, weights))]
        provenance = {
            "set": "eci_top4_1perlab", "rule": "one_per_lab", "k": 4,
            "snapshot": datetime.now(timezone.utc).date().isoformat(),
            "weighting": {"method": "eci_gap_exp", "half_life": 5.0},
            "members": [{k: v for k, v in m.items() if k != "key"} for m in members],
        }
        monkeypatch.delenv("RSI_RESULTS", raising=False)
        monkeypatch.setattr(run.panel, "panel", lambda **kw: (members, provenance))
        monkeypatch.setattr(run.keys, "load_keys", lambda: ["EXA_API_KEY"])
        calls = []

        def scripted(**kw):
            model = next(p[1] for p in self.PANELISTS if p[1].split("/")[-1] == kw["model"].split("/")[-1])   # pi's id
            calls.append(model)
            how = stopped.get(model)
            usage = {"turns": 24, "cost_usd": 1.0, "refusals": 0, "refused": False}
            ended = {"cells": {}, "answer": {}, "evidence": [], "rc": 0,
                     "trace": str(Path(kw["workdir"]) / "events.jsonl")}
            refused = {"stop_reason": "refusal", "stop_details_category": "bio"}
            if how == "refused":
                reply = {"type": "message_end", "message": {"role": "assistant", "stopReason": "error",
                                                            "rawStopReason": "refusal", "errorMessage": "refused"}}
                fatal = "3 replies in a row failed or were cut off at the output limit (the last was refused by the provider)"
                attempt = Path(kw["workdir"]) / "attempt-1"
                attempt.mkdir(parents=True)
                (attempt / "events.jsonl").write_text((json.dumps(reply) + "\n") * 3)
                (attempt / "fatal.json").write_text(json.dumps({"error": fatal}))
                return {**ended, "fatal": fatal,
                        "usage": {**usage, "refusals": 3, "refused": True, "refusal_details": [refused] * 3}}
            if how == "api-error":
                return {**ended, "fatal": "3 replies in a row failed", "usage": {**usage, "api_error": "overloaded"}}
            tools_by_name = {t["name"]: t for t in kw["extra_tools"]}
            answer = synthetic(sections)
            answer["answers"]["Q5.1"] = {"probability": 20 * (1 + [p[1] for p in self.PANELISTS].index(model))}
            ws_mod.tool_write(
                {"path": "forecast.json", "content": json.dumps(answer, indent=2) + "\n"},
                workspace_dir=tools_by_name["read"]["handler"]["kwargs"]["workspace_dir"],
                readonly=tools_by_name["write"]["handler"]["kwargs"]["readonly"],
            )
            if how == "recovered":
                usage.update(refusals=1, refusal_details=[refused])
            return {**ended, "answer": {"rationale": "ok"}, "usage": usage}

        monkeypatch.setattr(harness, "run", scripted)

        def go(*argv):
            monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run", "--no-summary", *map(str, argv)])
            run.main()

        out = tmp_path / "out"
        return (lambda *argv: go(*(argv or ("--out", out, "--allow-no-prior")))), calls, lambda: next(out.iterdir())

    def _assert_settled_without_opus(self, run_dir, *, expected_reasons):
        from fri_forecaster import panel

        ensemble = json.loads((run_dir / "ensemble.json").read_text())
        expected = panel.eci_weights([175.0, 171.0, 162.0], half_life=5.0)
        assert ensemble["models"] == [self.GPT, self.GEMINI, self.MUSE]
        assert list(ensemble["weights"].values()) == pytest.approx(expected, abs=1e-6)
        assert sum(ensemble["weights"].values()) == pytest.approx(1, abs=2e-6)
        assert ensemble["answers"]["Q5.1"]["probability"] == pytest.approx(
            sum(w * p for w, p in zip(expected, (40, 60, 80))), abs=0.01)
        dropped = ensemble["dropped"]
        assert (dropped["name"], dropped["model"], dropped["refusals"]) == ("Claude Opus 5.6", self.OPUS, 3)
        assert sum(dropped["original_weights"].values()) == pytest.approx(1, abs=2e-6)
        assert list(dropped["final_weights"].values()) == pytest.approx(expected, abs=1e-6)

        survey = run.SOURCE.read_text(encoding="utf-8")
        loaded = results.load_run(run_dir, survey, parse(survey))
        assert [m["label"] for m in loaded["models"]] == ["GPT-6.3 Astra", "Gemini 4 Neon", "Muse Wonder"]
        assert loaded["refusal_warnings"] == [{
            "model": "Claude Opus 5.6",
            "refused_prompts": 1,
            "total_prompts": 1,
            "reasons": expected_reasons,
            "provider": "Anthropic",
            "refusal_count": 3,
        }]
        assert "notice" not in loaded
        return ensemble

    def test_a_refused_lab_is_dropped_and_the_other_three_reweighted(self, tmp_path, monkeypatch):
        go, calls, run_dir = self._four_lab_run(tmp_path, monkeypatch, {self.OPUS: "refused"})
        go()
        assert calls.count(self.OPUS) == 1                       # RSI's retries stay as they are: none
        ensemble = self._assert_settled_without_opus(run_dir(), expected_reasons=["bio"])
        assert ensemble["dropped"]["category"] == "bio"
        assert len(json.loads((run_dir() / "plan.json").read_text())["members"]) == 4   # the frozen plan is untouched

        # A tampered record of the drop does not load.
        ensemble["dropped"]["final_weights"]["GPT-6.3 Astra"] = 0.9
        (run_dir() / "ensemble.json").write_text(json.dumps(ensemble))
        survey = run.SOURCE.read_text(encoding="utf-8")
        with pytest.raises(ValueError, match="disagrees with the frozen plan"):
            results.load_run(run_dir(), survey, parse(survey))

    def test_a_refused_lab_with_provider_explanation_loads_and_surfaces_reasons(self, tmp_path, monkeypatch):
        from fri_forecaster import refusals

        go, _, run_dir = self._four_lab_run(tmp_path, monkeypatch, {self.OPUS: "refused"})
        go()
        d = run_dir()
        plan = json.loads((d / "plan.json").read_text())
        ensemble = json.loads((d / "ensemble.json").read_text())
        settled = refusals.drop(plan["panel"], ensemble["dropped"]["label"],
                                refusals=ensemble["dropped"]["refusals"],
                                category=ensemble["dropped"]["category"],
                                details=["Blocked by bio safety classifier"])
        ensemble["dropped"] = settled["dropped"]
        (d / "ensemble.json").write_text(json.dumps(ensemble))

        survey = run.SOURCE.read_text(encoding="utf-8")
        loaded = results.load_run(d, survey, parse(survey))
        assert loaded["refusal_warnings"] == [{
            "model": "Claude Opus 5.6",
            "refused_prompts": 1,
            "total_prompts": 1,
            "reasons": ["bio", "Blocked by bio safety classifier"],
            "provider": "Anthropic",
            "refusal_count": 3,
        }]

    def test_the_summary_neither_reads_nor_uses_a_dropped_model(self, tmp_path, monkeypatch):
        from rsi_dashboard import summarize

        go, _, run_dir = self._four_lab_run(tmp_path, monkeypatch, {self.OPUS: "refused"})
        go()
        seen = {}

        def summary_harness(**kw):
            seen.update(kw)
            raise RuntimeError("stop here")

        with pytest.raises(RuntimeError, match="stop here"):
            summarize.summarize_run(run_dir(), harness_run=summary_harness)
        assert "gpt-6.3-astra" in seen["model"]
        assert "Muse Wonder" in seen["prompt"] and "Opus" not in seen["prompt"]

    def test_a_failed_run_is_finished_from_its_saved_calls_without_asking_anyone(self, tmp_path, monkeypatch):
        from fri_forecaster import refusals

        go, calls, run_dir = self._four_lab_run(tmp_path, monkeypatch, {self.OPUS: "refused"})
        with monkeypatch.context() as before:                    # the run as it failed before this rule
            def fail(provenance, failed, answered):
                raise failed[0][1]
            before.setattr(refusals, "settle", fail)
            with pytest.raises(refusals.ProviderRefusal) as failed:
                go()
        assert str(failed.value).startswith(
            "claude-opus-5-6: provider refused 3 replies from anthropic/claude-opus-5-6 (category: bio); "
            "invalid workspace forecast (Each section requires a rationale)")
        assert not (run_dir() / "ensemble.json").exists()
        del calls[:]
        plan = json.loads((run_dir() / "plan.json").read_text())
        plan["panel"]["snapshot"] = "2026-12-01"                  # another day: only a model call needs today's panel
        (run_dir() / "plan.json").write_text(json.dumps(plan))
        monkeypatch.setattr(run.keys, "load_keys", lambda: [])
        go("--resume", run_dir(), "--saved-only")
        assert calls == []
        self._assert_settled_without_opus(run_dir(), expected_reasons=[])

    def test_a_refused_model_that_recovered_is_kept(self, tmp_path, monkeypatch):
        go, _, run_dir = self._four_lab_run(tmp_path, monkeypatch, {self.OPUS: "recovered"})
        go()
        ensemble = json.loads((run_dir() / "ensemble.json").read_text())
        assert len(ensemble["models"]) == 4 and "dropped" not in ensemble
        survey = run.SOURCE.read_text(encoding="utf-8")
        loaded = results.load_run(run_dir(), survey, parse(survey))
        assert "refusal_warnings" not in loaded and "notice" not in loaded

    @pytest.mark.parametrize("stopped, error, match", [
        ({OPUS: "api-error"}, ValueError, "invalid workspace forecast"),
        ({OPUS: "refused", GPT: "api-error"}, ValueError, "gpt-6.3-astra: invalid workspace forecast"),
        ({OPUS: "refused", GPT: "refused"}, RuntimeError, "refused 2 panel members"),
    ])
    def test_any_other_failure_still_fails_the_run(self, tmp_path, monkeypatch, stopped, error, match):
        go, _, run_dir = self._four_lab_run(tmp_path, monkeypatch, stopped)
        with pytest.raises(error, match=match):
            go()
        assert (run_dir() / "muse-wonder.json").exists()
        assert not (run_dir() / "ensemble.json").exists()
