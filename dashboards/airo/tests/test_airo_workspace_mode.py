"""Comprehensive tests for AIRO blind Forecast-in-Environment workspace mode.

Covers:
  (a) Workspace setup & schema validation for headline, front-page, full-survey,
      and side-only runs (including real bwrap sandbox execution of validate.py).
  (b) Strict BLIND invariant: zero prior history mounted, zero prior_history
      references, refusal of prior_baseline/prior_self/news_cache conditions,
      and launch-validator enforcement.
  (c) Production wiring & runner dispatch: --workspace, --inline,
      DASHBOARD_SCHEDULED_FORECAST=1 default, --dry-run, per-call URL guard
      isolation, end-to-end synthetic front-page + full-survey runs, launch
      validation, views (method, rationales, timeline, graph2, databank),
      and CSV export schema parity.
  (d) Output parsing, coherence non-enforcement, retry/error edge cases,
      and resolution-ledger guard.
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import types
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from fri_forecaster import harness, workspace as ws_mod  # noqa: E402
from redlines import experiments, pi_loop, runlog, workspace_mode  # noqa: E402
from redlines.questions import all_questions, load_ladder  # noqa: E402
from redlines.registry import published_panel, record_snapshot  # noqa: E402
from redlines.tools import BLOCK_ENV  # noqa: E402
from redlines.views import databank, graph1, graph2, method, rationales, timeline  # noqa: E402


def _load_runner():
    spec = importlib.util.spec_from_file_location("run_unified_ws_test", REPO / "code" / "run_unified.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ru = _load_runner()
AIRO = experiments.load("airo")
POOLED = AIRO["pooled"]
OTHERS = [c for c in POOLED if c != "none"]
HEADLINE = "catastrophe:ai"
LADDER = [q["id"] for q in load_ladder()["questions"]]
EVERY = list(all_questions())

FRONT_DAY = date(2026, 12, 15)  # Tuesday front-page day
FULL_DAY = date(2026, 12, 29)   # 4-week anchor Tuesday full-survey day

BANNED_COHERENCE_PHRASES = [
    "must respect",
    "non-decreasing",
    "non-increasing",
    "must not increase",
    "may not exceed",
    "strictly harder",
    "contains every specific cause",
    "consistent with each other",
    "logical relation",
]


def _build_inputs(scope: str, *, cid: str = "none", day: date = FRONT_DAY, side_only: bool = False):
    policies = ru.resolve_set(ru.load_policies(ru.COMBINED), day)
    groups, by_group, horizons, _, spec = ru.load_batch(ru.LADDER, ru.CROSS, ru.UNBATCHED)
    horizons = ru.set_horizons(policies, horizons)
    cond = experiments.asking(AIRO, AIRO["conditions"][cid], scope)
    if side_only:
        batch = {g["key"]: [] for g in groups}
        scenarios = []
        its_set = dict(policies, conditions=[])
    elif scope == experiments.FULL:
        batch = by_group
        scenarios = list(policies["conditions"])
        its_set = policies
    else:
        ids = experiments.scope_questions(AIRO, scope, EVERY)
        batch = ru.scope_batch(by_group, ids)
        scenarios = []
        its_set = ru.scope_set(policies)
    elicits = ru.set_elicits(its_set)
    inline_prompt, _, _ = ru.build_prompt_joint(groups, batch, horizons, spec, scenarios, its_set, day)
    inline_prompt = ru.condition_prompt(inline_prompt, cond)
    return {
        "today": day,
        "inline_prompt": inline_prompt,
        "groups": groups,
        "by_group": batch,
        "horizons": horizons,
        "spec": spec,
        "scenarios": scenarios,
        "policies": its_set,
        "condition": cond,
        "elicits": elicits,
        "side_only": side_only,
    }


def _fill_valid_forecast(survey_spec: dict, *, prob: float = 0.05, rationale: str = "Grounded estimate.", sources=None) -> dict:
    tpl = workspace_mode.build_forecast_template(survey_spec)
    if not survey_spec.get("side_only"):
        for cell in tpl["forecasts"]:
            for k in cell["probabilities"]:
                cell["probabilities"][k] = prob
    for e in survey_spec.get("elicits") or []:
        vals = [165.0 + 3.0 * i for i in range(len(e["fields"]))]
        tpl[e["key"]] = dict(zip(e["fields"], vals))
    tpl["rationale"] = rationale
    tpl["key_sources"] = list(sources) if sources is not None else ["https://example.org/report"]
    return tpl


def _assert_pointer_only(prompt: str):
    assert len(prompt) < 1600, f"Workspace prompt too long ({len(prompt)} chars); should be pointer-only"
    for forbidden in (
        "===== CONDITIONS =====",
        "APPLIES TO EVERY INCIDENT QUESTION ABOVE",
        "Resolution criteria",
        "--- catastrophe:ai",
        "--- ladder:",
        "prior_history",
        "prior forecast",
        "prior round",
    ):
        assert forbidden.lower() not in prompt.lower(), f"Pointer prompt must not contain {forbidden!r}"


# ---------------------------------------------------------------------------
# (a) Workspace setup, schema validation, and bwrap sandbox enforcement
# ---------------------------------------------------------------------------


class TestAIROWorkspaceSetupAndValidation:
    @pytest.mark.parametrize(
        "scope,day,expected_q,expected_keys,expect_elicit",
        [
            ("headline", FRONT_DAY, 1, 1, False),
            ("front-page", FRONT_DAY, 1 + len(LADDER), 1, False),
            ("full", FULL_DAY, len(EVERY), 14, True),
        ],
    )
    def test_workspace_files_for_all_scopes(self, scope, day, expected_q, expected_keys, expect_elicit):
        inp = _build_inputs(scope, cid="none", day=day)
        files, survey_spec = workspace_mode.build_workspace_files(**inp)

        assert set(files) == {
            workspace_mode.README_FILE,
            workspace_mode.SURVEY_MD_FILE,
            workspace_mode.SURVEY_JSON_FILE,
            workspace_mode.VALIDATE_SCRIPT,
            workspace_mode.FORECAST_FILE,
        }
        assert not any("prior_history" in k for k in files)

        assert survey_spec["schema"] == workspace_mode.SURVEY_SCHEMA
        assert survey_spec["date"] == day.isoformat()
        assert survey_spec["scope"] == scope
        assert survey_spec["side_only"] is False
        assert len(survey_spec["probability_keys"]) == expected_keys
        assert survey_spec["probability_keys"][0] == "unconditional"
        assert len(survey_spec["cells"]) == 6 * expected_q
        assert bool(survey_spec["elicits"]) is expect_elicit

        # survey.md preserves survey text and strips submit_cells delivery
        assert "submit_cells" not in files[workspace_mode.SURVEY_MD_FILE]
        assert "forecast.json" in files[workspace_mode.SURVEY_MD_FILE]
        assert "validate.py" in files[workspace_mode.SURVEY_MD_FILE]
        if scope == "full":
            assert "===== CONDITIONS =====" in files[workspace_mode.SURVEY_MD_FILE]
            assert "All scores here are on the scale as published by Epoch on " in files[workspace_mode.SURVEY_MD_FILE]
        else:
            assert "===== CONDITIONS =====" not in files[workspace_mode.SURVEY_MD_FILE]

        # Template matches expected cells and elicits
        tpl = json.loads(files[workspace_mode.FORECAST_FILE])
        assert len(tpl["forecasts"]) == 6 * expected_q
        assert ("eci_forecast" in tpl) is expect_elicit
        assert tpl["rationale"] == ""

        # Pointer prompt stays short and carries no survey body
        prompt = workspace_mode.build_workspace_prompt(
            day,
            variant="none",
            elicit_keys=[e["key"] for e in inp["elicits"]],
        )
        _assert_pointer_only(prompt)

        # No coherence constraints stated anywhere in our workspace prompt or README
        combined_text = (prompt + "\n" + files[workspace_mode.README_FILE]).lower()
        for phrase in BANNED_COHERENCE_PHRASES:
            assert phrase not in combined_text, f"Coherence constraint phrase {phrase!r} leaked into workspace"

    def test_side_only_workspace_setup_and_validation(self):
        inp = _build_inputs("full", cid="none", day=FULL_DAY, side_only=True)
        files, survey_spec = workspace_mode.build_workspace_files(**inp)
        assert survey_spec["side_only"] is True
        assert survey_spec["cells"] == []
        assert survey_spec["probability_keys"] == []
        assert len(survey_spec["elicits"]) == 1

        tpl = json.loads(files[workspace_mode.FORECAST_FILE])
        assert "forecasts" not in tpl
        assert "eci_forecast" in tpl

        valid = _fill_valid_forecast(survey_spec)
        assert workspace_mode.validate_workspace_forecast(valid, survey_spec) == []

    def test_all_five_pooled_variants_produce_distinct_pointer_prompts(self):
        prompts = {}
        for cid in POOLED:
            variant = AIRO["conditions"][cid]["variant"]
            p = workspace_mode.build_workspace_prompt(FRONT_DAY, variant=variant)
            _assert_pointer_only(p)
            text = experiments.VARIANTS[variant]
            if text:
                assert p.count(text) == 1
            else:
                for other in OTHERS:
                    assert experiments.VARIANTS[other] not in p
            prompts[cid] = p
        assert len(set(prompts.values())) == 5

    def test_validator_rejects_invalid_and_accepts_incoherent_probabilities(self, tmp_path):
        inp = _build_inputs("full", cid="none", day=FULL_DAY)
        files, survey_spec = workspace_mode.build_workspace_files(**inp)
        ws_dir = Path(ws_mod.prepare_workspace(tmp_path / "ws", files=files, readonly=workspace_mode.BASE_READONLY))

        # 1) Unfilled template fails validation (and caps verbose probability errors cleanly)
        unfilled_problems = workspace_mode.validate_workspace_forecast(
            json.loads((ws_dir / "forecast.json").read_text()), survey_spec,
        )
        assert unfilled_problems
        assert any("rationale" in p for p in unfilled_problems)
        assert any("more probability error" in p for p in unfilled_problems)

        # 2) Valid full-survey forecast passes BOTH host validator AND bwrap sandboxed validate.py --json
        valid = _fill_valid_forecast(survey_spec, prob=0.07)
        # Deliberately break horizon & ladder coherence to prove coherence is NEVER enforced!
        for cell in valid["forecasts"]:
            if cell["question_id"] == HEADLINE and cell["horizon"] == "2030":
                cell["probabilities"]["unconditional"] = 0.80
            if cell["question_id"] == HEADLINE and cell["horizon"] == "2050":
                cell["probabilities"]["unconditional"] = 0.10
            if cell["question_id"] == "ladder:ai:100:deaths" and cell["horizon"] == "2030":
                cell["probabilities"]["unconditional"] = 0.02
            if cell["question_id"] == "ladder:ai:1b:deaths" and cell["horizon"] == "2030":
                cell["probabilities"]["unconditional"] = 0.50

        ws_mod.tool_write(
            {"path": "forecast.json", "content": json.dumps(valid)},
            workspace_dir=str(ws_dir),
            readonly=workspace_mode.BASE_READONLY,
        )
        assert workspace_mode.validate_workspace_forecast(valid, survey_spec) == []

        if ws_mod.detect_sandbox_backend("bwrap") == "bwrap":
            problems = ws_mod.validate_workspace_script(
                {"rationale": "ok"},
                workspace_dir=str(ws_dir),
                script=workspace_mode.VALIDATE_SCRIPT,
                args=["--json"],
                readonly=workspace_mode.BASE_READONLY,
                sandbox_backend="bwrap",
            )
            assert problems == []

        # 3) Edge cases rejected by validator
        # Out-of-range probability
        bad_range = json.loads(json.dumps(valid))
        bad_range["forecasts"][0]["probabilities"]["unconditional"] = 1.05
        assert any("outside [0, 1]" in p for p in workspace_mode.validate_workspace_forecast(bad_range, survey_spec))

        # Boolean probability rejected
        bad_bool = json.loads(json.dumps(valid))
        bad_bool["forecasts"][0]["probabilities"]["unconditional"] = True
        assert any("finite number" in p for p in workspace_mode.validate_workspace_forecast(bad_bool, survey_spec))

        # Missing cell rejected
        bad_missing = json.loads(json.dumps(valid))
        bad_missing["forecasts"].pop()
        assert any("missing 1 cell" in p for p in workspace_mode.validate_workspace_forecast(bad_missing, survey_spec))

        # Duplicate cell rejected
        bad_dup = json.loads(json.dumps(valid))
        bad_dup["forecasts"].append(bad_dup["forecasts"][0])
        assert any("duplicate cell" in p for p in workspace_mode.validate_workspace_forecast(bad_dup, survey_spec))

        # Unordered ECI quantiles rejected
        bad_eci = json.loads(json.dumps(valid))
        bad_eci["eci_forecast"]["p75"] = 160.0
        assert any("eci_forecast" in p and "lowest to highest" in p for p in workspace_mode.validate_workspace_forecast(bad_eci, survey_spec))

        # Out-of-bounds ECI value rejected
        bad_eci_hi = json.loads(json.dumps(valid))
        bad_eci_hi["eci_forecast"]["p90"] = 1500.0
        assert any("exceeds maximum" in p for p in workspace_mode.validate_workspace_forecast(bad_eci_hi, survey_spec))

        # Extra top-level key rejected
        bad_extra = json.loads(json.dumps(valid))
        bad_extra["extra_junk"] = 123
        assert any("unexpected top-level key" in p for p in workspace_mode.validate_workspace_forecast(bad_extra, survey_spec))

        # Empty rationale rejected
        bad_rat = json.loads(json.dumps(valid))
        bad_rat["rationale"] = "   "
        assert any("rationale" in p for p in workspace_mode.validate_workspace_forecast(bad_rat, survey_spec))

        # Sandbox validation fails when forecast.json is broken
        if ws_mod.detect_sandbox_backend("bwrap") == "bwrap":
            ws_mod.tool_write(
                {"path": "forecast.json", "content": json.dumps(bad_eci)},
                workspace_dir=str(ws_dir),
                readonly=workspace_mode.BASE_READONLY,
            )
            problems = ws_mod.validate_workspace_script(
                {"rationale": "ok"},
                workspace_dir=str(ws_dir),
                script=workspace_mode.VALIDATE_SCRIPT,
                args=["--json"],
                readonly=workspace_mode.BASE_READONLY,
                sandbox_backend="bwrap",
            )
            assert any("eci_forecast" in p for p in problems)

    def test_readonly_files_cannot_be_overwritten_by_tools_or_bwrap(self, tmp_path):
        inp = _build_inputs("headline", cid="none", day=FRONT_DAY)
        files, _ = workspace_mode.build_workspace_files(**inp)
        ws_dir = Path(ws_mod.prepare_workspace(tmp_path / "ws", files=files, readonly=workspace_mode.BASE_READONLY))

        for ro_file in workspace_mode.BASE_READONLY:
            with pytest.raises(PermissionError):
                ws_mod.tool_write(
                    {"path": ro_file, "content": "tampered"},
                    workspace_dir=str(ws_dir),
                    readonly=workspace_mode.BASE_READONLY,
                )

        if ws_mod.detect_sandbox_backend("bwrap") == "bwrap":
            res = ws_mod.run_sandboxed_python(
                str(ws_dir),
                code="open('survey.md', 'w').write('hacked')",
                readonly=workspace_mode.BASE_READONLY,
                sandbox_backend="bwrap",
            )
            assert not res["ok"]
            assert (ws_dir / "survey.md").read_text(encoding="utf-8") == files["survey.md"]

    def test_build_service_job_spec_is_blind_and_preserves_guards(self):
        inp = _build_inputs("front-page", cid="none", day=FRONT_DAY)
        spec = workspace_mode.build_service_job_spec(**inp)
        assert spec["project"] == "airo"
        assert spec["mode"] == "workspace"
        assert spec["ensemble"]["rule"] == "rule_b"
        assert spec["workspace"]["allow_python"] is True
        assert spec["workspace"]["validate_script"] == "validate.py"
        assert spec["workspace"]["validate_args"] == ["--json"]
        assert "prior_history" not in spec["workspace"]
        assert not any("prior_history" in f for f in spec["workspace"]["files"])
        assert spec["research"]["block_url_patterns"]
        assert any("airo" in p for p in spec["research"]["block_url_patterns"])


# ---------------------------------------------------------------------------
# (b) Strictly BLIND invariant
# ---------------------------------------------------------------------------


class TestAIROBlindInvariant:
    def test_refuses_prior_and_news_shadow_conditions_in_workspace_mode(self):
        for exp_name in ("prior-baseline-shadow", "prior-recent-shadow", "recent-shadow-noairo"):
            exp = experiments.load(exp_name)
            cond = next(iter(exp["conditions"].values()))
            assert workspace_mode.is_condition_supported(cond) is False
            with pytest.raises(ValueError, match="blind|news-cache"):
                workspace_mode.check_condition_supported(cond)

        axes_exp = experiments.load("axes")
        axes_cond = axes_exp["conditions"]["none"]
        assert workspace_mode.is_condition_supported(axes_cond) is False
        with pytest.raises(ValueError, match="minimal"):
            workspace_mode.check_condition_supported(axes_cond)

    def test_cli_workspace_flag_refuses_prior_baseline_shadow(self):
        r = subprocess.run(
            [
                sys.executable,
                str(REPO / "code" / "run_unified.py"),
                "--experiment",
                "prior-baseline-shadow",
                "--workspace",
                "--dry-run",
            ],
            capture_output=True,
            text=True,
            cwd=REPO,
        )
        assert r.returncode != 0
        assert "strictly blind" in r.stderr

    def test_call_workspace_never_passes_prior_history(self, tmp_path, monkeypatch):
        inp = _build_inputs("headline", cid="none", day=FRONT_DAY)
        files, survey_spec = workspace_mode.build_workspace_files(**inp)
        ws_prompt = workspace_mode.build_workspace_prompt(FRONT_DAY, variant="none")

        seen_ws_run = {}
        orig_ws_run = ws_mod.run

        def spy_ws_run(*args, **kwargs):
            seen_ws_run["kwargs"] = kwargs
            return orig_ws_run(*args, **kwargs)

        def fake_harness(**kw):
            tools_by_name = {t["name"]: t for t in kw["extra_tools"]}
            ws_dir = Path(tools_by_name["read"]["handler"]["kwargs"]["workspace_dir"])
            # Explicitly verify workspace directory contains ONLY the 5 canonical files and NO prior_history
            entries = sorted(p.name for p in ws_dir.iterdir())
            assert entries == sorted(files.keys())
            assert not (ws_dir / "prior_history").exists()
            _assert_pointer_only(kw["prompt"])
            filled = _fill_valid_forecast(survey_spec, prob=0.12, rationale="blind test")
            ws_mod.tool_write(
                {"path": "forecast.json", "content": json.dumps(filled)},
                workspace_dir=str(ws_dir),
                readonly=workspace_mode.BASE_READONLY,
            )
            return {
                "rc": 0,
                "seconds": 2.0,
                "answer": {"rationale": "summary", "key_sources": ["https://example.org/a"]},
                "forced": False,
                "workdir": str(tmp_path / "run"),
                "evidence": [{"tool": "web_search", "args": {"query": "ai risk"}, "result": {"results": [{"url": "https://example.org/a"}]}}],
                "usage": {"turns": 3, "input_tokens": 200, "output_tokens": 50, "cached_tokens": 0, "cost_usd": 0.01},
                "trace": str(tmp_path / "events.jsonl"),
            }

        monkeypatch.setattr(ws_mod, "run", spy_ws_run)
        usage = {}
        ans, ev, ws_dir = pi_loop.call_workspace(
            "openai/responses/gpt-6-astra",
            ws_prompt,
            files=files,
            readonly=workspace_mode.BASE_READONLY,
            submit_forecast=workspace_mode.workspace_submission_tool(),
            workdir=str(tmp_path / "attempt"),
            env={BLOCK_ENV: AIRO["conditions"]["none"]["url_block_patterns"]},
            usage=usage,
            run=fake_harness,
        )
        assert seen_ws_run["kwargs"]["prior_history"] is None
        assert "prior_history" not in ans
        assert not (Path(ws_dir) / "prior_history").exists()
        assert usage["harness"]["execution_mode"] == "workspace"
        assert usage["turns"] == 3
        assert len(ev) == 1
        assert BLOCK_ENV not in os.environ


# ---------------------------------------------------------------------------
# (c) Production wiring, CLI dispatch, end-to-end runs, launch validation & views
# ---------------------------------------------------------------------------


def _fake_workspace_harness(day: date, seen: list):
    """Simulate a model working in the blind workspace and writing forecast.json."""
    def fake(**kw):
        seen.append(kw)
        tools_by_name = {t["name"]: t for t in kw["extra_tools"]}
        ws_dir = Path(tools_by_name["read"]["handler"]["kwargs"]["workspace_dir"])
        ro = tools_by_name["write"]["handler"]["kwargs"]["readonly"]

        # Verify strictly blind workspace on every single call
        assert not (ws_dir / "prior_history").exists()
        assert sorted(p.name for p in ws_dir.iterdir()) == sorted([
            "README.md", "survey.md", "survey.json", "validate.py", "forecast.json",
        ])
        _assert_pointer_only(kw["prompt"])

        survey_spec = json.loads((ws_dir / "survey.json").read_text(encoding="utf-8"))
        cid = survey_spec["condition_id"]
        offset = {"none": 0.0, "independent": 0.001, "recent": 0.002, "critical": 0.003, "two-step": 0.004}.get(cid, 0.0)
        shift = 0.05 if day == FRONT_DAY else 0.15
        p = round(0.04 + offset + shift, 6)
        filled = _fill_valid_forecast(
            survey_spec,
            prob=p,
            rationale=f"synthetic workspace {cid} {day.isoformat()}",
            sources=["https://example.org/primary"],
        )
        ws_mod.tool_write(
            {"path": "forecast.json", "content": json.dumps(filled)},
            workspace_dir=str(ws_dir),
            readonly=ro,
        )
        return {
            "rc": 0,
            "seconds": 3.0,
            "answer": {"rationale": f"summary {cid}", "key_sources": ["https://example.org/primary"]},
            "forced": False,
            "workdir": str(ws_dir.parent),
            "evidence": [
                {"tool": "web_search", "args": {"query": "ai"}, "result": {"results": [{"url": "https://example.org/primary"}]}},
                {"tool": "read_page", "args": {"url": "https://example.org/primary"}, "result": {"text": "content"}},
            ],
            "usage": {"turns": 4, "input_tokens": 500, "output_tokens": 120, "cached_tokens": 0, "cost_usd": 0.02},
            "trace": str(ws_dir.parent / "events.jsonl"),
        }

    return fake


def _run_synthetic_workspace_day(results: Path, day: date, *, workspace: bool = False, inline: bool = False,
                                 scheduled_env: bool = False, seen: list | None = None):
    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(day.year, day.month, day.day, 12, tzinfo=tz)

    run_id = f"{day.isoformat()}T1200Z"
    args = types.SimpleNamespace(
        out=str(results / "runs" / f"{run_id}.jsonl"),
        conditional_out=str(results / "conditional_runs_combined.jsonl"),
        smoke=False,
        dry_run=False,
        models=None,
        allow_ungrounded=True,
        news_snapshot=None,
        prior_publication=None,
        seed_prior_baseline=False,
        retries=0,
        workers=4,
        scope=None,
        workspace=workspace,
        inline=inline,
    )
    panel_labels = [m["label"] for m, _ in published_panel()]
    models = [(label, "x/" + label) for label in panel_labels]
    stamp = {"set": "eci_topk", "k": len(models), "snapshot": record_snapshot()[0].isoformat()}
    legacy_conds = []
    for cid in POOLED:
        lc = {**AIRO["conditions"][cid], "model_set": "eci_topk"}
        lc["sha256"] = experiments.condition_sha256(lc)
        legacy_conds.append(lc)

    env = {"DASHBOARD_RESOLUTIONS_DB": str(results / "resolutions.sqlite")}
    if scheduled_env:
        env["DASHBOARD_SCHEDULED_FORECAST"] = "1"
    else:
        env["DASHBOARD_SCHEDULED_FORECAST"] = ""

    recorded_seen = seen if seen is not None else []
    with patch.dict(os.environ, env), \
            patch.object(ru, "datetime", Clock), \
            patch.object(ru, "load_keys", lambda: None), \
            patch.object(ru, "select_models", lambda model_set, a: (models, stamp)), \
            patch.object(harness, "run", _fake_workspace_harness(day, recorded_seen)):
        os.environ.pop("AIRO_PAIRED_RATIONALE", None)
        ru.run(args, AIRO, legacy_conds, ru.COMBINED, True)
    return recorded_seen


def _validate_day(results: Path, day: date):
    out = results / f"report-{day.isoformat()}.json"
    r = subprocess.run(
        [
            sys.executable,
            str(REPO / "code" / "validate_launch_run.py"),
            "--results",
            str(results),
            "--date",
            day.isoformat(),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        cwd=REPO,
    )
    assert out.exists(), r.stdout + r.stderr
    return r.returncode, json.loads(out.read_text()), r.stdout + r.stderr


class TestAIROWorkspaceDispatchAndEndToEnd:
    def test_resolve_execution_mode_and_cli_flags(self, monkeypatch):
        conds = [AIRO["conditions"][c] for c in POOLED]

        # Default interactive run without env -> inline
        monkeypatch.delenv("DASHBOARD_SCHEDULED_FORECAST", raising=False)
        assert ru.resolve_execution_mode(types.SimpleNamespace(workspace=False, inline=False), conds) == "inline"

        # Explicit --workspace -> workspace
        assert ru.resolve_execution_mode(types.SimpleNamespace(workspace=True, inline=False), conds) == "workspace"

        # Scheduled forecast env -> defaults to workspace
        monkeypatch.setenv("DASHBOARD_SCHEDULED_FORECAST", "1")
        assert ru.resolve_execution_mode(types.SimpleNamespace(workspace=False, inline=False), conds) == "workspace"

        # Explicit --inline overrides scheduled default
        assert ru.resolve_execution_mode(types.SimpleNamespace(workspace=False, inline=True), conds) == "inline"

        # Scheduled forecast env on legacy prior shadow stays inline (never breaks manual shadows)
        shadow_conds = [experiments.load("prior-baseline-shadow")["conditions"]["prior-baseline-shadow"]]
        assert ru.resolve_execution_mode(types.SimpleNamespace(workspace=False, inline=False), shadow_conds) == "inline"

        # side_only=True is forwarded cleanly (e.g. non-minimal condition permitted when side_only=True)
        axes_conds = [experiments.load("axes")["conditions"]["none"]]
        assert ru.resolve_execution_mode(types.SimpleNamespace(workspace=False, inline=False), axes_conds) == "inline"
        assert ru.resolve_execution_mode(
            types.SimpleNamespace(workspace=True, inline=False), axes_conds, side_only=True,
        ) == "workspace"

        # Mutual exclusion
        with pytest.raises(ValueError, match="mutually exclusive"):
            ru.resolve_execution_mode(types.SimpleNamespace(workspace=True, inline=True), conds)

        r = subprocess.run(
            [sys.executable, str(REPO / "code" / "run_unified.py"), "--workspace", "--inline", "--dry-run"],
            capture_output=True,
            text=True,
            cwd=REPO,
        )
        assert r.returncode == 2
        assert "mutually exclusive" in r.stderr

    def test_dry_run_workspace_front_page_and_full_survey(self):
        for day, expect_scope in ((FRONT_DAY, "scope front-page"), (FULL_DAY, "workspace/blind")):
            r = subprocess.run(
                [
                    sys.executable,
                    str(REPO / "code" / "run_unified.py"),
                    "--experiment",
                    "airo",
                    "--workspace",
                    "--dry-run",
                    "--date",
                    day.isoformat(),
                    "--condition",
                    "none",
                    "--condition",
                    "independent",
                ],
                capture_output=True,
                text=True,
                cwd=REPO,
            )
            assert r.returncode == 0, r.stderr
            assert "workspace/blind" in r.stdout
            assert expect_scope in r.stdout
            assert "survey.md=" in r.stdout
            assert "forecast.json=" in r.stdout
            assert "prior_history" not in r.stdout
            assert "URL GUARD" in r.stdout

    def test_end_to_end_front_page_and_full_survey_pass_launch_validator_and_views(self, tmp_path):
        results = tmp_path / "results"
        seen_front = _run_synthetic_workspace_day(results, FRONT_DAY, scheduled_env=True)
        seen_full = _run_synthetic_workspace_day(results, FULL_DAY, workspace=True)

        panel_labels = [m["label"] for m, _ in published_panel()]
        assert len(seen_front) == 5 * len(panel_labels)
        assert len(seen_full) == 5 * len(panel_labels)

        # Verify per-call URL guard reached harness.run on every call
        expected_guard = AIRO["conditions"]["none"]["url_block_patterns"]
        for call_kw in seen_front + seen_full:
            assert call_kw["env"][BLOCK_ENV] == expected_guard
            assert call_kw["cells_tool"] is False
            assert call_kw["submit_validator"]["function"] == "validate_workspace_script"

        # Verify launch validator passes with 0 integrity errors on BOTH days
        rc_front, rep_front, out_front = _validate_day(results, FRONT_DAY)
        assert rc_front == 0, (out_front, rep_front["errors"])
        assert rep_front["passed_integrity_checks"] is True

        rc_full, rep_full, out_full = _validate_day(results, FULL_DAY)
        assert rc_full == 0, (out_full, rep_full["errors"])
        assert rep_full["passed_integrity_checks"] is True

        # Verify views (timeline, graph1, graph2, databank, method, rationales) & CSV export work cleanly
        load = lambda panel_only=True: runlog.load_runlog(results / "none.jsonl", results / "runs", panel_only=panel_only)
        with patch.object(timeline, "load_runlog", load), \
                patch.object(graph1, "load_runlog", load), \
                patch.object(graph2, "load_runlog", load), \
                patch.object(databank, "load_runlog", load), \
                patch.object(method, "load_runlog", load), \
                patch.object(rationales, "load_runlog", load):
            tl = timeline.build()
            g1 = graph1.build()
            g2 = graph2.build()
            bank = databank.build()
            meth = method.build()
            rats = rationales.build()

        assert [s["date"] for s in tl["snapshots"]] == [FRONT_DAY.isoformat(), FULL_DAY.isoformat()]
        assert g1["instrumentInfo"]["runDate"] == FULL_DAY.isoformat()
        assert g2["instrumentInfo"]["runDate"] == FULL_DAY.isoformat()
        assert len(bank["rows"]) == len(EVERY)
        # method.py renders full survey_md (including CONDITIONS) on workspace full-survey runs,
        # and promptSha256 matches the SHA-256 of the rendered prompt text.
        assert meth["today"] == FULL_DAY.isoformat()
        assert meth["promptRecorded"] is True
        assert "===== CONDITIONS =====" in meth["prompt"]
        assert meth["promptSha256"] == hashlib.sha256(meth["prompt"].encode()).hexdigest()
        # rationales.py picks up variant promptInstruction verbatim from workspace pointer prompt
        variant_instructions = {
            c["condition"]: c["promptInstruction"]
            for c in rats["calls"].values()
            if c["date"] == FULL_DAY.isoformat()
        }
        assert variant_instructions["none"] is None
        for other in OTHERS:
            assert variant_instructions[other] == experiments.VARIANTS[other]

        # Verify CSV export schemas are byte-for-byte identical to AIRO's public schema
        from redlines import export
        with patch.object(export, "iter_runlog", lambda: runlog.iter_runlog(results / "none.jsonl", results / "runs")), \
                patch.object(export, "conditional_logs", lambda: []):
            fcsv = tmp_path / "forecasts.csv"
            rcsv = tmp_path / "rationales.csv"
            cond_log = results / "conditional_runs_combined.jsonl"
            n_f = export.forecasts_csv(fcsv, conditional_log=tmp_path / "none.jsonl", combined_log=cond_log)
            n_r = export.rationales_csv(rcsv, conditional_log=tmp_path / "none.jsonl", combined_log=cond_log)
        assert n_f > 0
        assert n_r == len(seen_front) + len(seen_full)
        with fcsv.open(newline="") as fh:
            assert csv.DictReader(fh).fieldnames == export.COLUMNS
        with rcsv.open(newline="") as fh:
            assert csv.DictReader(fh).fieldnames == export.RATIONALE_COLUMNS

    def test_launch_validator_rejects_tampered_survey_or_injected_prior_history(self, tmp_path):
        results = tmp_path / "results"
        _run_synthetic_workspace_day(results, FRONT_DAY, workspace=True)
        cond_file = results / "conditional_runs_combined" / f"{FRONT_DAY.isoformat()}T1200Z.jsonl"
        orig_lines = cond_file.read_text(encoding="utf-8").splitlines()

        # 1) Tampered survey_md fails exact_survey_replay
        tampered = [json.loads(l) for l in orig_lines]
        for r in tampered:
            if r.get("survey_md"):
                r["survey_md"] += "\nEXTRA TAMPERED LINE\n"
                break
        cond_file.write_text("\n".join(json.dumps(r) for r in tampered) + "\n", encoding="utf-8")
        rc, rep, _ = _validate_day(results, FRONT_DAY)
        assert rc != 0
        assert any(e["check"] == "exact_survey_replay" for e in rep["errors"])

        # 2) Injected prior_history metadata fails workspace_blind
        with_prior = [json.loads(l) for l in orig_lines]
        with_prior[0]["prior_history"] = {"scope": "ensemble", "rounds": 1}
        cond_file.write_text("\n".join(json.dumps(r) for r in with_prior) + "\n", encoding="utf-8")
        rc, rep, _ = _validate_day(results, FRONT_DAY)
        assert rc != 0
        assert any(e["check"] == "workspace_blind" for e in rep["errors"])


# ---------------------------------------------------------------------------
# (d) Edge cases: retries, malformed output, source fallback, resolution guard
# ---------------------------------------------------------------------------


class TestAIROWorkspaceEdgeCases:
    def test_retries_on_invalid_workspace_forecast_then_succeeds(self, tmp_path):
        inp = _build_inputs("headline", cid="none", day=FRONT_DAY)
        attempts = {"n": 0}

        def flaky_harness(**kw):
            attempts["n"] += 1
            tools_by_name = {t["name"]: t for t in kw["extra_tools"]}
            ws_dir = Path(tools_by_name["read"]["handler"]["kwargs"]["workspace_dir"])
            ro = tools_by_name["write"]["handler"]["kwargs"]["readonly"]
            survey_spec = json.loads((ws_dir / "survey.json").read_text(encoding="utf-8"))
            if attempts["n"] == 1:
                # Attempt 1 leaves forecast.json malformed
                ws_mod.tool_write({"path": "forecast.json", "content": "{not json"}, workspace_dir=str(ws_dir), readonly=ro)
            else:
                filled = _fill_valid_forecast(survey_spec, prob=0.09, rationale="recovered", sources=[])
                ws_mod.tool_write({"path": "forecast.json", "content": json.dumps(filled)}, workspace_dir=str(ws_dir), readonly=ro)
            return {
                "rc": 0,
                "seconds": 1.0,
                "answer": {"rationale": "fallback summary", "key_sources": ["https://example.org/fallback"]},
                "forced": False,
                "workdir": str(ws_dir.parent),
                "evidence": [{"tool": "web_search", "args": {"query": "q"}, "result": {"results": [{"url": "https://example.org/fallback"}]}}],
                "usage": {"turns": 2, "input_tokens": 100, "output_tokens": 30, "cached_tokens": 0, "cost_usd": 0.005},
                "trace": str(ws_dir.parent / "events.jsonl"),
            }

        with patch.dict(os.environ, {"DASHBOARD_RESOLUTIONS_DB": str(tmp_path / "res.sqlite")}), \
                patch.object(harness, "run", flaky_harness):
            rows = ru.run_one_joint(
                "TestModel", "x/TestModel", inp["groups"], inp["by_group"], inp["horizons"],
                "2026-12-15T1200Z", 1, inp["spec"], inp["scenarios"], inp["policies"],
                inp["condition"], "airo", arm="joint#1", panel={"set": "eci_topk", "k": 1, "snapshot": "2026-12-15"},
                today=FRONT_DAY, execution_mode="workspace",
            )

        assert attempts["n"] == 2
        assert len(rows) == 1
        row = rows[0]
        assert row["execution_mode"] == "workspace"
        assert row["attempts"] == 2
        assert row["rationale"] == "recovered"
        # key_sources fell back to submit_forecast because forecast.json had []
        assert row["key_sources"] == ["https://example.org/fallback"]
        # unread_sources still detects cited-but-not-read URLs
        assert row["unread_sources"] == ["https://example.org/fallback"]
        assert row["delivery"]["mode"] == "workspace"
        assert row["delivery"]["cells_in_workspace"] == 6

    def test_raises_when_workspace_forecast_missing_after_retries(self, tmp_path):
        inp = _build_inputs("headline", cid="none", day=FRONT_DAY)

        def broken_harness(**kw):
            tools_by_name = {t["name"]: t for t in kw["extra_tools"]}
            ws_dir = Path(tools_by_name["read"]["handler"]["kwargs"]["workspace_dir"])
            (ws_dir / "forecast.json").unlink()
            return {
                "rc": 0,
                "seconds": 1.0,
                "answer": {"rationale": "oops"},
                "forced": False,
                "workdir": str(ws_dir.parent),
                "evidence": [],
                "usage": {"turns": 1, "input_tokens": 50, "output_tokens": 10, "cached_tokens": 0, "cost_usd": 0.001},
                "trace": str(ws_dir.parent / "events.jsonl"),
            }

        with patch.dict(os.environ, {"DASHBOARD_RESOLUTIONS_DB": str(tmp_path / "res.sqlite")}), \
                patch.object(harness, "run", broken_harness):
            with pytest.raises(ValueError, match="Missing forecast.json"):
                ru.run_one_joint(
                    "TestModel", "x/TestModel", inp["groups"], inp["by_group"], inp["horizons"],
                    "2026-12-15T1200Z", 0, inp["spec"], inp["scenarios"], inp["policies"],
                    inp["condition"], "airo", arm="joint#1", panel={"set": "eci_topk", "k": 1, "snapshot": "2026-12-15"},
                    today=FRONT_DAY, execution_mode="workspace",
                )

    def test_resolution_ledger_guard_aborts_before_workspace_call(self, tmp_path):
        inp = _build_inputs("headline", cid="none", day=FRONT_DAY)
        from dashboard import resolutions
        called = []

        q = next(q for qs in inp["by_group"].values() for q in qs if q["id"] == HEADLINE)
        target = resolutions.Target(HEADLINE, ru.resolves_on(q["horizons"][0], FRONT_DAY, inp["spec"]), 1)
        with patch.object(resolutions, "resolved_targets", lambda: {target}), \
                patch.object(harness, "run", lambda **kw: called.append(kw)):
            with pytest.raises(ValueError, match="resolved"):
                ru.run_one_joint(
                    "TestModel", "x/TestModel", inp["groups"], inp["by_group"], inp["horizons"],
                    "2026-12-15T1200Z", 0, inp["spec"], inp["scenarios"], inp["policies"],
                    inp["condition"], "airo", arm="joint#1", panel={"set": "eci_topk", "k": 1, "snapshot": "2026-12-15"},
                    today=FRONT_DAY, execution_mode="workspace",
                )
        assert called == []
