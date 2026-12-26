"""Tests for EEAI Forecast-in-Environment workspace mode (`eeai.instruments.direct.workspace`, `eeai.instruments.direct.run`, `eeai.__main__`)."""
from __future__ import annotations

import copy
from datetime import date
import errno
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fri_forecaster import harness, panel as forecaster_panel, prior_history, tools, workspace as ws_mod
from fri_forecaster.service import validate_job_spec

from eeai import __main__ as eeai_cli, build, config, export, runs as R
from eeai.instruments.direct import questions as S, run, synthetic, workspace as workspace_mode
from eeai.outcomes import past_values

TODAY = date(2026, 12, 14)
MEMBERS = [
    {"key": "m-a", "label": "Model A", "model": "anthropic/m-a", "reasoning": "max"},
    {"key": "m-b", "label": "Model B", "model": "openai/m-b", "reasoning": "xhigh"},
    {"key": "m-c", "label": "Model C", "model": "google/m-c", "reasoning": "high"},
]
GDP_ANNUAL = [("2024-01-01", 2.8), ("2025-01-01", 2.1)]


@pytest.fixture(autouse=True)
def gdp_annual(monkeypatch):
    """A run that is not --synthetic needs gdp_growth's record, which only `eeai refresh` writes.
    These values replace any that refresh wrote, so the tests do not depend on it."""
    read = past_values.history
    monkeypatch.setattr(past_values, "history", lambda path=None: {**read(path), "gdp_annual": GDP_ANNUAL})


def run_rows(out_dir: Path) -> list[dict]:
    """The rows of the one run in out_dir."""
    (_, rows), = R.load(out_dir)
    return rows


def _assert_prompt_is_pointer_only(prompt: str, *, expect_prior_dir: bool = False):
    """Verify NEITHER the EEAI survey body NOR historical series NOR prior forecasts leak into the prompt."""
    assert len(prompt) < 1200, f"Prompt too long ({len(prompt)} chars); should be a short pointer"
    for expected in ("README.md", "survey.md", "survey.json", "history.csv", "forecast.json", "validate.py"):
        assert expected in prompt
    for forbidden in (
        "===== AI SCENARIOS =====",
        "===== ECONOMIC OUTCOMES =====",
        "--- gdp_growth (",
        "Real GDP Growth by Year",
        "2025-01-01: 2.39",
        "The most commonly selected option is the assumed scenario.",
        "submit_cells",
        "base rate",
        "superforecaster",
        "SENTINEL_",
    ):
        assert forbidden not in prompt, f"Survey/legacy/coaching text leaked into prompt: {forbidden!r}"
    if expect_prior_dir:
        assert "prior_history/README.md" in prompt
        assert "prior_history/index.json" in prompt
    else:
        assert "prior_history" not in prompt


def _all_text(root: Path) -> str:
    parts = []
    for p in sorted(root.rglob("*")):
        if p.is_file():
            parts.append(p.relative_to(root).as_posix())
            parts.append(p.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


class TestEEAIWorkspaceFilesAndValidator:
    def test_workspace_files_and_pointer_prompt(self):
        survey, history = S.load(), past_values.history()
        prompt = workspace_mode.build_workspace_prompt(survey, TODAY, history_scope="none")
        _assert_prompt_is_pointer_only(prompt, expect_prior_dir=False)

        files = workspace_mode.build_workspace_files(survey, history, TODAY, history_scope="none")
        assert set(files) == {
            "README.md",
            "survey.md",
            "survey.json",
            "history.csv",
            "validate.py",
            "forecast.json",
        }
        # Survey text and historical series live inside workspace files, not the prompt.
        assert "Real GDP Growth by Year" in files["survey.md"]
        assert "2025-01-01: 2.1" in files["survey.md"]                # GDP growth's record, a year at a time
        assert "submit_cells" not in files["survey.md"]
        assert "gdp_annual,2025-01-01,2.1" in files["history.csv"]

        spec = json.loads(files["survey.json"])
        assert spec["schema"] == "eeai-workspace-survey-v1"
        assert spec["date"] == TODAY.isoformat()
        assert spec["instrument"] == survey["instrument"]
        assert spec["scenarios"] == ["unconditional", "slow", "moderate", "rapid"]
        assert len(spec["part1"]) == 4
        assert len(spec["questions"]) == 15

        template = json.loads(files["forecast.json"])
        assert set(template) == {"part1", "questions"}
        assert set(template["part1"]) == {"scenario_probabilities", "indicator_importance", "household_robot", "reliability"}
        assert set(template["questions"]) == {q["id"] for q in survey["questions"]}
        assert set(template["questions"]["gdp_growth"]["forecasts"]["2030"]["unconditional"]) == {"p10", "p50", "p90"}
        assert set(template["questions"]["gdp_growth"]["forecasts"]["2030"]["rapid"]) == {"p10", "p50", "p90"}
        assert set(template["questions"]["labor_productivity"]["forecasts"]["2030"]["slow"]) == {"p50"}

        # Deterministic readonly hash.
        sha1 = workspace_mode.readonly_files_sha256(files)
        sha2 = workspace_mode.readonly_files_sha256(workspace_mode.build_workspace_files(survey, history, TODAY))
        assert sha1 == sha2 and len(sha1) == 64

    def test_validate_script_and_bwrap_readonly_and_sandbox_isolation(self, tmp_path, monkeypatch):
        if ws_mod.detect_sandbox_backend("bwrap") != "bwrap":
            pytest.skip("bwrap unavailable in test environment")

        survey, history = S.load(), past_values.history()
        ws_dir = tmp_path / "ws"
        files = workspace_mode.build_workspace_files(survey, history, TODAY, history_scope="none")
        ws_mod.prepare_workspace(ws_dir, files=files, readonly=workspace_mode.BASE_READONLY)

        # 1) Unfilled template fails validation via validate_workspace_script (--json).
        problems = ws_mod.validate_workspace_script(
            {},
            workspace_dir=str(ws_dir),
            script=workspace_mode.VALIDATE_SCRIPT,
            args=["--json"],
            readonly=workspace_mode.BASE_READONLY,
            sandbox_backend="bwrap",
        )
        assert problems
        assert any("part1.scenario_probabilities" in p for p in problems)

        # 2) Valid synthetic forecast.json passes cleanly inside bwrap.
        valid_payload = synthetic.forecast_payload(survey, history, TODAY, "anthropic/m-a")
        ws_mod.tool_write(
            {"path": "forecast.json", "content": json.dumps(valid_payload, indent=2) + "\n"},
            workspace_dir=str(ws_dir),
            readonly=workspace_mode.BASE_READONLY,
        )
        assert ws_mod.validate_workspace_script(
            {},
            workspace_dir=str(ws_dir),
            script=workspace_mode.VALIDATE_SCRIPT,
            args=["--json"],
            readonly=workspace_mode.BASE_READONLY,
            sandbox_backend="bwrap",
        ) == []

        # Human-readable CLI mode prints OK and exits 0.
        cli_ok = ws_mod.run_sandboxed_python(
            ws_dir,
            script="validate.py",
            readonly=workspace_mode.BASE_READONLY,
            sandbox_backend="bwrap",
        )
        assert cli_ok["ok"] is True
        assert "OK:" in cli_ok["stdout"]

        # 3) Catch malformed cases: out-of-order quantiles, out-of-bounds, bool, bad sum, empty rationale, extra key.
        bad = copy.deepcopy(valid_payload)
        bad["extra_top"] = True
        bad["part1"]["scenario_probabilities"] = {"slow": 0.3, "moderate": 0.5, "rapid": 0.2}
        bad["part1"]["reliability"] = 150
        bad["questions"]["gdp_growth"]["rationale"] = "   "
        bad["questions"]["gdp_growth"]["forecasts"]["2030"]["rapid"] = {"p10": 6.0, "p50": 4.0, "p90": 5.0}
        bad["questions"]["labor_productivity"]["forecasts"]["2030"]["slow"] = {"p50": True}
        bad["questions"]["unemployment"]["forecasts"]["2030"]["moderate"] = {"p50": 250}
        bad["questions"]["labor_productivity"]["forecasts"]["2050"]["slow"] = {"p10": 1.0, "p50": 2.0, "p90": 3.0}
        ws_mod.tool_write(
            {"path": "forecast.json", "content": json.dumps(bad, indent=2) + "\n"},
            workspace_dir=str(ws_dir),
            readonly=workspace_mode.BASE_READONLY,
        )
        bad_problems = ws_mod.validate_workspace_script(
            {},
            workspace_dir=str(ws_dir),
            script=workspace_mode.VALIDATE_SCRIPT,
            args=["--json"],
            readonly=workspace_mode.BASE_READONLY,
            sandbox_backend="bwrap",
        )
        joined = "\n".join(bad_problems)
        assert "unexpected top-level key(s)" in joined
        assert "part1.scenario_probabilities: sums to 1" in joined
        assert "part1.reliability: must be a number in [0, 100]" in joined
        assert "questions.gdp_growth: requires a non-empty string rationale" in joined
        assert "percentiles must be non-decreasing" in joined
        assert "questions.labor_productivity.2030.slow.p50: must be a finite number" in joined
        assert "outside [0, 100]" in joined
        assert "requires exact keys ['p50']" in joined

        # 4) Read-only enforcement & env-stripping inside bwrap.
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-should-never-leak")
        monkeypatch.setenv("EXA_API_KEY", "exa-secret-should-never-leak")
        probe = ws_mod.run_sandboxed_python(
            ws_dir,
            code=(
                "import json, os, errno\n"
                "res = {'leaked': [k for k in ('ANTHROPIC_API_KEY', 'EXA_API_KEY') if k in os.environ], 'ro': {}}\n"
                "for p in ('README.md', 'survey.md', 'survey.json', 'history.csv', 'validate.py'):\n"
                "    try:\n"
                "        open(p, 'a').write('tamper')\n"
                "        res['ro'][p] = 'WRITABLE'\n"
                "    except OSError as e:\n"
                "        res['ro'][p] = e.errno\n"
                "print(json.dumps(res))\n"
            ),
            readonly=workspace_mode.BASE_READONLY,
            sandbox_backend="bwrap",
        )
        assert probe["ok"] is True
        info = json.loads(probe["stdout"])
        assert info["leaked"] == []
        for name in workspace_mode.BASE_READONLY:
            assert info["ro"][name] in (errno.EROFS, errno.EACCES, errno.EPERM), (name, info["ro"][name])

        # Workspace file tools also block writes to read-only files.
        for name in workspace_mode.BASE_READONLY:
            with pytest.raises(PermissionError):
                ws_mod.tool_write(
                    {"path": name, "content": "tamper"},
                    workspace_dir=str(ws_dir),
                    readonly=workspace_mode.BASE_READONLY,
                )

    def test_service_job_spec_validates(self):
        survey, history = S.load(), past_values.history()
        spec = workspace_mode.build_service_job_spec(
            survey=survey,
            history=history,
            today=TODAY,
            history_scope="none",
        )
        validated = validate_job_spec(spec)
        assert validated["mode"] == "workspace"
        assert validated["project"] == "eeai"
        assert validated["execution"]["max_turns"] is None
        assert validated["execution"]["per_call_timeout_sec"] is None
        assert validated["workspace"]["validate_script"] == "validate.py"
        assert validated["workspace"]["prior_history"]["scope"] == "none"
        _assert_prompt_is_pointer_only(validated["prompt"], expect_prior_dir=False)


class TestEEAIWorkspaceRunnerEndToEnd:
    def test_ask_workspace_produces_canonical_rows_compatible_with_build_export_and_rule_b(self, tmp_path):
        survey, history = S.load(), past_values.history()
        ecis = [170.0, 165.0, 160.0]
        ws = forecaster_panel.eci_weights(ecis, half_life=5.0)
        prov = {
            "set": forecaster_panel.PANEL_SET_RULE_B,
            "rule": forecaster_panel.RULE_LAB,
            "k": 3,
            "snapshot": TODAY.isoformat(),
            "weighting": {"method": "eci_gap_exp", "half_life": 5.0},
            "members": [
                {"label": m["label"], "model": m["model"], "eci": e, "weight": w}
                for m, e, w in zip(MEMBERS, ecis, ws)
            ],
        }
        seen_envs = []
        seen_prompts = []
        ws_base = tmp_path / "workspaces"
        fake = synthetic.workspace_harness_run(survey, history, TODAY)

        def spy(**kw):
            seen_envs.append(kw["env"])
            seen_prompts.append(kw["prompt"])
            assert "extra_tools" in kw and {t["name"] for t in kw["extra_tools"]} >= {
                "read", "write", "edit", "ls", "grep", "run_python",
            }
            assert kw["submit_validator"]["function"] == "validate_workspace_script"
            assert kw["cells_tool"] is False
            return fake(**kw)

        rows = []
        run_id = f"{TODAY.isoformat()}T0000Z"
        for m in MEMBERS:
            rows.extend(
                run.ask(
                    m,
                    survey,
                    history,
                    TODAY,
                    run_id,
                    panel=prov,
                    harness_run=spy,
                    env={"FORECASTER_SEARCH": "exa"},
                    synthetic=False,
                    workspace_dir=ws_base,
                )
            )

        assert len(seen_prompts) == 3
        for p in seen_prompts:
            _assert_prompt_is_pointer_only(p, expect_prior_dir=False)
        for env in seen_envs:
            for pattern in config.BLOCKED_URLS:
                assert pattern in env[tools.BLOCK_ENV]

        # Canonical row structure preserved.
        assert len(rows) == len(MEMBERS) * len(survey["questions"])
        calls = [r["call"] for r in rows if r.get("call")]
        assert len(calls) == len(MEMBERS)
        for c in calls:
            assert c["execution_mode"] == "workspace"
            assert c["history_scope"] == "none"
            assert c["values"] == S.n_values(survey, TODAY)
            assert c["values_asked"] == S.n_values(survey, TODAY)
            assert c["part1_problems"] == []
            assert set(c["part1"]) == {"scenario_probabilities", "indicator_importance", "household_robot", "reliability"}
            assert c["blocked_urls"] == list(config.BLOCKED_URLS)
            assert len(c["workspace_files_sha256"]) == 64

        # Verify build --publication and export.bundle accept workspace runs cleanly.
        runs_dir = tmp_path / "runs"
        runs_dir.mkdir()
        (runs_dir / f"{run_id}.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8",
        )
        site_dir = tmp_path / "site"
        rc = build.main(SimpleNamespace(runs=str(runs_dir), out=None, json=None, site=str(site_dir), publication=True))
        assert rc == 0
        assert (site_dir / "index.html").is_file()
        assert (site_dir / export.NAME).is_file()

        # Verify Rule B weighting applied to workspace forecasts.
        loaded = R.load(runs_dir, S.instruments(survey))
        blob = build.build(survey, history, loaded)
        gdp = blob["questions"][0]
        vals = [m["forecasts"]["2030"]["unconditional"]["p50"] for m in gdp["models"]]
        expected_weighted = round(forecaster_panel.weighted_mean(vals, weights=ws), 4)
        assert gdp["ensemble"]["2030"]["unconditional"]["p50"] == pytest.approx(expected_weighted, abs=1e-4)

    def test_resolved_targets_and_part1_only_in_workspace_mode(self, tmp_path):
        from dashboard.resolutions import Target

        survey, history = S.load(), past_values.history()
        q0 = survey["questions"][0]
        first_h = q0["horizons"][0]
        closed = {
            Target(q0["id"], first_h["id"], q0["resolution"]["version"]),
            Target("ai_scenario", "2030", 1),
        }
        fake = synthetic.workspace_harness_run(survey, history, TODAY)
        with patch("dashboard.resolutions.resolved_targets", return_value=closed):
            rows = run.ask(
                MEMBERS[0],
                survey,
                history,
                TODAY,
                f"{TODAY}T0000Z",
                panel={"members": [{"label": MEMBERS[0]["label"]}]},
                harness_run=fake,
                synthetic=True,
                workspace_dir=tmp_path / "ws1",
            )
        call = rows[0]["call"]
        assert first_h["id"] not in rows[0]["forecasts"]
        assert "scenario_probabilities" not in call["part1"]
        assert call["attempts"] == 1

        # All economic questions resolved -> only Part 1 open.
        all_q_closed = {
            Target(q["id"], h["id"], q["resolution"]["version"])
            for q in survey["questions"]
            for h in q["horizons"]
        }
        with patch("dashboard.resolutions.resolved_targets", return_value=all_q_closed):
            p1_rows = run.ask(
                MEMBERS[0],
                survey,
                history,
                TODAY,
                f"{TODAY}T0000Z",
                panel={"members": [{"label": MEMBERS[0]["label"]}]},
                harness_run=fake,
                synthetic=True,
                workspace_dir=tmp_path / "ws2",
            )
            assert all(not r["forecasts"] for r in p1_rows)
            assert p1_rows[0]["call"]["part1"]
            assert p1_rows[0]["call"]["execution_mode"] == "workspace"

            # After 2050 with all questions resolved -> no open targets at all.
            empty_rows = run.ask(
                MEMBERS[0],
                survey,
                history,
                date(2051, 1, 1),
                "2051-01-01T0000Z",
                panel={"members": [{"label": MEMBERS[0]["label"]}]},
                harness_run=lambda **kw: pytest.fail("unexpected harness call"),
                synthetic=True,
                workspace_dir=tmp_path / "ws3",
            )
            assert empty_rows == []

    def test_retry_on_thin_forecast_preserves_workspace_and_empty_raises(self, tmp_path):
        survey, history = S.load(), past_values.history()
        ws_base = tmp_path / "ws-retry"
        attempts = []

        def thin_then_full(**kw):
            attempts.append(1)
            tools_by_name = {t["name"]: t for t in kw["extra_tools"]}
            ws_dir = Path(tools_by_name["write"]["handler"]["kwargs"]["workspace_dir"])
            ro = tools_by_name["write"]["handler"]["kwargs"]["readonly"]
            payload = synthetic.forecast_payload(survey, history, TODAY, kw["model"])
            if len(attempts) == 1:
                # Write sentinel scratch file + only 2 questions to trigger retry.
                ws_mod.tool_write({"path": "notes.txt", "content": "keep-across-retry"}, workspace_dir=str(ws_dir), readonly=ro)
                thin = {"part1": payload["part1"], "questions": dict(list(payload["questions"].items())[:2])}
                ws_mod.tool_write({"path": "forecast.json", "content": json.dumps(thin)}, workspace_dir=str(ws_dir), readonly=ro)
            else:
                assert (ws_dir / "notes.txt").read_text(encoding="utf-8") == "keep-across-retry"
                ws_mod.tool_write({"path": "forecast.json", "content": json.dumps(payload)}, workspace_dir=str(ws_dir), readonly=ro)
            return {"rc": 0, "cells": {}, "answer": {"rationale": "ok", "key_sources": []}, "usage": {"cost_usd": 0.1}, "evidence": []}

        rows = run.ask(
            MEMBERS[0],
            survey,
            history,
            TODAY,
            f"{TODAY}T0000Z",
            retries=1,
            harness_run=thin_then_full,
            synthetic=True,
            workspace_dir=ws_base,
        )
        assert len(attempts) == 2
        assert rows[0]["call"]["attempts"] == 2
        assert rows[0]["call"]["values"] == S.n_values(survey, TODAY)

        # Empty/unfilled forecast.json raises RuntimeError.
        def empty(**kw):
            return {"rc": 0, "cells": {}, "answer": {"rationale": "oops"}, "usage": {}, "evidence": []}

        with pytest.raises(RuntimeError, match="no forecasts"):
            run.ask(
                MEMBERS[0],
                survey,
                history,
                TODAY,
                f"{TODAY}T0000Z",
                retries=0,
                harness_run=empty,
                synthetic=True,
                workspace_dir=tmp_path / "ws-empty",
            )

    def test_single_artifact_output_and_resume_in_workspace_mode(self, tmp_path, monkeypatch):
        """Workspace `eeai run --out DIR` leaves ONLY the run's folder in DIR (production.py invariant)
        and `--resume` preserves workspace mode automatically."""
        out_dir = tmp_path / "runs"
        out_dir.mkdir()
        pi_dir = tmp_path / "pi-work"
        monkeypatch.setenv("EEAI_PI_DIR", str(pi_dir))
        monkeypatch.delenv("DASHBOARD_SCHEDULED_FORECAST", raising=False)

        rc = eeai_cli.main([
            "run", "--smoke", "--synthetic",
            "--today", TODAY.isoformat(), "--out", str(out_dir), "--workers", "1", "--retries", "0",
        ])
        assert rc == 0
        # Production single-artifact invariant: --out must contain ONLY the run's folder.
        run_id = f"{TODAY.isoformat()}T0000Z-direct"
        assert list(out_dir.iterdir()) == [out_dir / run_id]
        assert [p.name for p in (out_dir / run_id).iterdir()] == [R.ANSWERS]

        # Passing --history-scope with --resume is rejected (exit 2).
        with pytest.raises(SystemExit) as exc:
            eeai_cli.main([
                "run", "--history-scope", "ensemble", "--resume", run_id,
                "--synthetic", "--out", str(out_dir),
            ])
        assert exc.value.code == 2

        # Resuming finishes the remaining models in workspace mode.
        rc2 = eeai_cli.main([
            "run", "--resume", run_id,
            "--synthetic", "--out", str(out_dir), "--workers", "1", "--retries", "0",
        ])
        assert rc2 == 0
        runs = R.load(out_dir)
        assert len(runs) == 1
        rows = runs[0][1]
        assert len({r["key"] for r in rows}) == forecaster_panel.PANEL_K
        assert all(r["call"]["execution_mode"] == "workspace" for r in rows if r.get("call"))
        assert len({r["prompt_sha256"] for r in rows}) == 1
        assert list(out_dir.iterdir()) == [out_dir / run_id]

    def test_workspace_mode_always_active_and_inline_rejected(self, tmp_path, monkeypatch):
        """EEAI direct runs always use blind workspace mode, reject --inline, and refuse resuming legacy inline runs."""
        survey, history = S.load(), past_values.history()
        prov = {
            "set": forecaster_panel.PANEL_SET_RULE_B,
            "rule": forecaster_panel.RULE_LAB,
            "k": 2,
            "snapshot": TODAY.isoformat(),
            "members": [{"label": m["label"], "model": m["model"], "eci": 170.0} for m in MEMBERS[:2]],
        }
        monkeypatch.delenv("DASHBOARD_SCHEDULED_FORECAST", raising=False)
        monkeypatch.setenv("EEAI_PI_DIR", str(tmp_path / "pi"))
        monkeypatch.setattr(run, "select_members", lambda args: (MEMBERS[:2], prov))
        monkeypatch.setattr("fri_forecaster.keys.load_keys", lambda: ["EXA_API_KEY"])

        # 1) Plain invocation without --workspace or DASHBOARD_SCHEDULED_FORECAST runs blind workspace mode.
        ws_out = tmp_path / "ws-default"
        ws_out.mkdir()
        ws_calls = []
        ws_fake = synthetic.harness_run(survey, history, TODAY)

        def ws_spy(**kw):
            ws_calls.append(kw)
            _assert_prompt_is_pointer_only(kw["prompt"], expect_prior_dir=False)
            tools_by_name = {t["name"]: t for t in kw["extra_tools"]}
            ws_dir = Path(tools_by_name["write"]["handler"]["kwargs"]["workspace_dir"])
            assert not (ws_dir / "prior_history").exists()
            return ws_fake(**kw)

        monkeypatch.setattr(harness, "run", ws_spy)
        rc = eeai_cli.main(["run", "--today", TODAY.isoformat(), "--out", str(ws_out), "--workers", "1", "--retries", "0"])
        assert rc == 0
        assert len(ws_calls) == 2
        rows = run_rows(ws_out)
        assert all(r["call"]["execution_mode"] == "workspace" for r in rows if r.get("call"))
        assert all(r["call"]["history_scope"] == "none" for r in rows if r.get("call"))

        # 2) --inline is removed and rejected with exit 2.
        with pytest.raises(SystemExit) as exc:
            eeai_cli.main(["run", "--inline", "--out", str(tmp_path)])
        assert exc.value.code == 2

        # 3) Resuming a legacy inline run fails cleanly with a clear error message.
        legacy_dir = tmp_path / "legacy-runs"
        legacy_dir.mkdir()
        legacy_id = f"{TODAY.isoformat()}T0000Z-direct"
        legacy_rows = run.ask(
            MEMBERS[0], survey, history, TODAY, legacy_id,
            panel=prov, retries=0, harness_run=ws_fake, synthetic=True,
            workspace_dir=tmp_path / "ws-legacy-seed",
        )
        legacy_rows[0]["call"].pop("execution_mode", None)
        (legacy_dir / legacy_id).mkdir()
        (legacy_dir / legacy_id / R.ANSWERS).write_text(
            "\n".join(json.dumps(r) for r in legacy_rows) + "\n", encoding="utf-8",
        )
        with pytest.raises(SystemExit, match="legacy inline EEAI run"):
            eeai_cli.main(["run", "--resume", legacy_id, "--synthetic", "--out", str(legacy_dir)])

    def test_optional_prior_history_self_isolation(self, tmp_path, monkeypatch):
        """Opt-in `--history-scope self` mounts only the model's own prior EEAI rationales/forecasts."""
        survey, history = S.load(), past_values.history()
        prior_dir = tmp_path / "prior-runs"
        prior_dir.mkdir()
        day1 = date(2026, 12, 1)
        prior_id = f"{day1.isoformat()}T0000Z"
        hrun = synthetic.harness_run(survey, history, day1)
        all_rows = []
        for m in MEMBERS[:2]:
            m_rows = run.ask(
                m, survey, history, day1, prior_id,
                panel={"members": [{"label": x["label"]} for x in MEMBERS[:2]], "k": 2},
                harness_run=hrun, synthetic=True,
            )
            m_rows[0]["call"]["rationale"] = f"SENTINEL_CALL_{m['key'].upper()}"
            for r in m_rows:
                r["rationale"] = f"SENTINEL_Q_{m['key'].upper()}_{r['question_id']}"
            all_rows.extend(m_rows)
        (prior_dir / f"{prior_id}.jsonl").write_text(
            "\n".join(json.dumps(r) for r in all_rows) + "\n", encoding="utf-8",
        )

        out_dir = tmp_path / "new-run"
        out_dir.mkdir()
        ws_dir_root = tmp_path / "ws-self"
        monkeypatch.setattr(run, "select_members", lambda args: (MEMBERS[:2], {"members": MEMBERS[:2], "k": 2}))
        monkeypatch.setattr("fri_forecaster.keys.load_keys", lambda: ["EXA_API_KEY"])
        ws_fake = synthetic.workspace_harness_run(survey, history, TODAY)

        def check_self(**kw):
            _assert_prompt_is_pointer_only(kw["prompt"], expect_prior_dir=True)
            return ws_fake(**kw)

        monkeypatch.setattr(harness, "run", check_self)
        rc = eeai_cli.main([
            "run", "--workspace", "--history-scope", "self",
            "--prior-runs", str(prior_dir), "--workspace-dir", str(ws_dir_root),
            "--today", TODAY.isoformat(), "--out", str(out_dir), "--workers", "1", "--retries", "0",
        ])
        assert rc == 0

        text_a = _all_text(ws_dir_root / "m-a" / "prior_history")
        text_b = _all_text(ws_dir_root / "m-b" / "prior_history")
        assert "SENTINEL_CALL_M-A" in text_a and "SENTINEL_CALL_M-B" not in text_a
        assert "SENTINEL_CALL_M-B" in text_b and "SENTINEL_CALL_M-A" not in text_b

    def test_resume_workspace_with_max_history_rounds(self, tmp_path, monkeypatch):
        """Resuming a workspace run started with `--history-scope ensemble --max-history-rounds 2`
        reproduces the exact prior history and passes SHA-256 verification."""
        survey, history = S.load(), past_values.history()
        prior_dir = tmp_path / "prior-runs"
        prior_dir.mkdir()
        prior_dates = [date(2026, 12, 1), date(2026, 12, 5), date(2026, 12, 10)]
        prior_ids = [f"{d.isoformat()}T0000Z" for d in prior_dates]
        prov = {"members": [{"label": m["label"], "model": m["model"]} for m in MEMBERS[:2]], "k": 2}
        for d, pid in zip(prior_dates, prior_ids):
            hrun = synthetic.harness_run(survey, history, d)
            round_rows = []
            for m in MEMBERS[:2]:
                round_rows.extend(
                    run.ask(m, survey, history, d, pid, panel=prov, harness_run=hrun, synthetic=True)
                )
            (prior_dir / f"{pid}.jsonl").write_text(
                "\n".join(json.dumps(r) for r in round_rows) + "\n", encoding="utf-8",
            )

        out_dir = tmp_path / "new-run"
        out_dir.mkdir()
        ws_dir_root = tmp_path / "ws-resume-max-rounds"
        monkeypatch.delenv("DASHBOARD_SCHEDULED_FORECAST", raising=False)
        monkeypatch.setattr(
            run,
            "select_members",
            lambda args: (MEMBERS[:1] if args.smoke else MEMBERS[:2], prov),
        )
        monkeypatch.setattr("fri_forecaster.keys.load_keys", lambda: ["EXA_API_KEY"])
        ws_fake = synthetic.workspace_harness_run(survey, history, TODAY)
        monkeypatch.setattr(harness, "run", ws_fake)

        # 1) Initial partial run (--smoke -> m-a only) capped to latest 2 of 3 prior rounds.
        rc1 = eeai_cli.main([
            "run", "--workspace", "--smoke",
            "--history-scope", "ensemble", "--max-history-rounds", "2",
            "--prior-runs", str(prior_dir), "--workspace-dir", str(ws_dir_root),
            "--today", TODAY.isoformat(), "--out", str(out_dir), "--workers", "1", "--retries", "0",
        ])
        assert rc1 == 0
        run_folder, = out_dir.iterdir()
        run_id = run_folder.name
        rows1 = run_rows(out_dir)
        assert {r["key"] for r in rows1} == {"m-a"}
        call1 = next(r["call"] for r in rows1 if r.get("call"))
        assert call1["execution_mode"] == "workspace"
        assert call1["history_scope"] == "ensemble"
        assert call1["prior_history"]["source_runs"] == prior_ids[-2:]
        initial_ph_sha = call1["prior_history"]["sha256"]
        initial_prompt_sha = rows1[0]["prompt_sha256"]

        # Passing --max-history-rounds alongside --resume is rejected (exit 2).
        with pytest.raises(SystemExit) as exc:
            eeai_cli.main([
                "run", "--resume", run_id, "--max-history-rounds", "2",
                "--prior-runs", str(prior_dir), "--out", str(out_dir),
            ])
        assert exc.value.code == 2

        # 2) Resume without --workspace / --history-scope / --max-history-rounds finishes m-b
        #    and verifies the exact prior-history SHA-256 and round list.
        rc2 = eeai_cli.main([
            "run", "--resume", run_id,
            "--prior-runs", str(prior_dir), "--workspace-dir", str(ws_dir_root),
            "--out", str(out_dir), "--workers", "1", "--retries", "0",
        ])
        assert rc2 == 0
        rows2 = run_rows(out_dir)
        assert {r["key"] for r in rows2} == {"m-a", "m-b"}
        calls2 = [r["call"] for r in rows2 if r.get("call")]
        assert len(calls2) == 2
        for c in calls2:
            assert c["execution_mode"] == "workspace"
            assert c["history_scope"] == "ensemble"
            assert c["prior_history"]["source_runs"] == prior_ids[-2:]
            assert c["prior_history"]["sha256"] == initial_ph_sha
        assert {r["prompt_sha256"] for r in rows2} == {initial_prompt_sha}

        # Both workspaces received only the capped 2 prior rounds (not the oldest 1st round).
        for key in ("m-a", "m-b"):
            idx = json.loads((ws_dir_root / key / "prior_history" / "index.json").read_text(encoding="utf-8"))
            assert [r["run_id"] for r in idx["rounds"]] == prior_ids[-2:]

    def test_prompt_cli_workspace_mode(self, capsys):
        rc = eeai_cli.main(["prompt", "--today", TODAY.isoformat()])
        assert rc == 0
        out = capsys.readouterr().out
        assert "(workspace, history=none)" in out
        assert "WORKSPACE FILES:" in out
        assert "survey.md" in out and "history.csv" in out and "validate.py" in out
        assert "run_python" in out and "submit_forecast" in out
        assert "submit_cells" not in out

        rc_hist = eeai_cli.main(["prompt", "--history-scope", "ensemble", "--today", TODAY.isoformat()])
        assert rc_hist == 0
        out_hist = capsys.readouterr().out
        assert "(workspace, history=ensemble)" in out_hist

    def test_refused_panelist_surfaces_model_count_and_category(self, tmp_path):
        survey, history = S.load(), past_values.history()
        member = {
            "key": "claude-opus-5-6",
            "model": "anthropic/claude-opus-5-6",
            "label": "Opus 5.6",
            "reasoning": "high",
        }

        def refused_harness(**kw):
            return {
                "cells": {},
                "answer": {},
                "fatal": "3 replies in a row failed (the last was refused by the provider)",
                "usage": {
                    "turns": 14,
                    "cost_usd": 1.44,
                    "refusals": 3,
                    "refused": True,
                    "refusal_details": [
                        {"reply": 12, "stop_reason": "refusal", "stop_details_category": "bio"},
                        {"reply": 13, "stop_reason": "refusal", "stop_details_category": "bio"},
                        {"reply": 14, "stop_reason": "refusal", "stop_details_category": "bio"},
                    ],
                },
                "evidence": [],
                "rc": 0,
                "trace": str(tmp_path / "attempt-1" / "events.jsonl"),
            }

        with pytest.raises(RuntimeError) as exc_info:
            run.ask(
                member,
                survey,
                history,
                TODAY,
                "2026-12-25T1600Z-direct",
                retries=0,
                harness_run=refused_harness,
                workspace_dir=tmp_path / "ws",
                sandbox_backend="bwrap",
            )
        msg = str(exc_info.value)
        assert msg.startswith(
            "provider refused 3 replies from anthropic/claude-opus-5-6 (category: bio); "
            "no forecasts after 1 attempt(s)"
        )
        assert "fatal: 3 replies in a row failed" in msg
        assert "trace:" in msg
