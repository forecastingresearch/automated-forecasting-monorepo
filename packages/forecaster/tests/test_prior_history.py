"""Tests for fri_forecaster.prior_history: scoping, self-isolation, bwrap read-only, and fri-forecastd."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from fri_forecaster import prior_history, workspace
from fri_forecaster.service import SpecValidationError, estimate_job_cost, validate_job_spec
from fri_forecaster.service.worker import execute_job

from test_forecast_service_workspace import _LiveWorkspaceServiceFixture, _sample_workspace_spec


def _sample_rounds() -> list[dict]:
    """Two fictional historical rounds with distinct sentinel values per model + ensemble."""
    r2 = prior_history.make_round(
        run_id="2026-12-07T1200Z",
        date="2026-12-07",
        timestamp="2026-12-07T12:00:00Z",
        instrument="demo-v1",
        aggregation="eci_weighted_mean",
        conditions=["sees-last-forecast"],
        questions=[
            {"id": "Q1", "label": "Benchmark Alpha", "question": "Will Alpha exceed 90% by 2027?"},
            {"id": "Q2", "label": "Compute Scale", "question": "Median largest training run in 2027?"},
        ],
        ensemble={
            "answers": {
                "Q1": {"probability": 0.6123},
                "Q2": {"p10": 10.0, "p50": 25.0, "p90": 50.0},
            },
            "weights": {
                "anthropic/claude-alpha-1": 0.6,
                "openai/gpt-beta-2": 0.4,
            },
            "summary": "SENTINEL_ENSEMBLE_SUMMARY_DEC07",
        },
        models=[
            prior_history.make_model_record(
                model="anthropic/claude-alpha-1",
                model_key="claude-alpha-1",
                label="Claude Alpha 1",
                timestamp="2026-12-07T12:05:00Z",
                answers={"Q1": {"probability": 0.7111}, "Q2": {"p10": 12.0, "p50": 28.0, "p90": 55.0}},
                rationale="SENTINEL_ALPHA_OVERALL_DEC07: strong lab scaling signals.",
                rationales={
                    "sec1": "SENTINEL_ALPHA_SEC1_DEC07: revised upward after benchmark release.",
                    "sec2": "SENTINEL_ALPHA_SEC2_DEC07: capex guidance rose 15%.",
                },
                key_sources=["https://example.org/alpha-dec07"],
            ),
            prior_history.make_model_record(
                model="openai/gpt-beta-2",
                model_key="gpt-beta-2",
                label="GPT Beta 2",
                timestamp="2026-12-07T12:06:00Z",
                answers={"Q1": {"probability": 0.4641}, "Q2": {"p10": 8.0, "p50": 21.0, "p90": 42.0}},
                rationale="SENTINEL_BETA_OVERALL_DEC07: cautious on evaluation saturation.",
                rationales={
                    "sec1": "SENTINEL_BETA_SEC1_DEC07: historical base rates remain modest.",
                    "sec2": "SENTINEL_BETA_SEC2_DEC07: power bottlenecks limit cluster size.",
                },
                key_sources=["https://example.org/beta-dec07"],
            ),
        ],
    )
    r1 = prior_history.make_round(
        run_id="2026-11-30T1200Z",
        date="2026-11-30",
        timestamp="2026-11-30T12:00:00Z",
        instrument="demo-v1",
        aggregation="eci_weighted_mean",
        ensemble={
            "answers": {"Q1": {"probability": 0.5555}},
            "summary": "SENTINEL_ENSEMBLE_SUMMARY_NOV30",
        },
        models=[
            prior_history.make_model_record(
                model="anthropic/claude-alpha-1",
                model_key="claude-alpha-1",
                label="Claude Alpha 1",
                answers={"Q1": {"probability": 0.6222}},
                rationale="SENTINEL_ALPHA_OVERALL_NOV30: initial baseline view.",
            ),
            # Note: Beta did not participate in round 1; Gamma did.
            prior_history.make_model_record(
                model="google/gemini-gamma-3",
                model_key="gemini-gamma-3",
                label="Gemini Gamma 3",
                answers={"Q1": {"probability": 0.4888}},
                rationale="SENTINEL_GAMMA_OVERALL_NOV30: skeptic on timeline.",
            ),
        ],
    )
    # Return unsorted to verify chronological sorting.
    return [r2, r1]


def _all_text_in_dir(root: Path) -> str:
    chunks = []
    for p in sorted(root.rglob("*")):
        if p.is_file():
            chunks.append(p.relative_to(root).as_posix())
            chunks.append(p.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(chunks)


class TestPriorHistoryScopingAndIsolation:
    def test_scope_none_is_completely_blind(self, tmp_path):
        rounds = _sample_rounds()
        bundle = prior_history.build_workspace_files(rounds, scope="none")
        assert bundle.scope == "none"
        assert bundle.history_dir is None
        assert bundle.files == {}
        assert bundle.readonly == ()
        assert bundle.prompt_note == ""
        assert bundle.metadata["rounds_included"] == 0

        captured = {}

        def fake_harness_run(**kw):
            captured["prompt"] = kw["prompt"]
            return {"cells": {}, "answer": {"rationale": "blind"}, "evidence": [], "usage": {}, "rc": 0}

        res = workspace.run(
            "anthropic/claude-alpha-1",
            "Forecast Q1 independently.",
            workdir=tmp_path / "run",
            files={"README.md": "Task instructions.\n"},
            readonly=("README.md",),
            prior_history=prior_history.make_config(rounds, scope="none"),
            harness_run=fake_harness_run,
        )
        ws = Path(res["workspace_dir"])
        assert not (ws / "prior_history").exists()
        assert captured["prompt"] == "Forecast Q1 independently."
        assert res["prior_history"]["scope"] == "none"

    def test_scope_ensemble_exposes_ensemble_and_all_model_rationales_chronologically(self):
        rounds = _sample_rounds()
        bundle = prior_history.build_workspace_files(rounds, scope="ensemble")
        assert bundle.scope == "ensemble"
        assert bundle.readonly == ("prior_history",)
        assert bundle.metadata["rounds_included"] == 2
        assert bundle.metadata["round_ids"] == ["2026-11-30T1200Z", "2026-12-07T1200Z"]

        index = json.loads(bundle.files["prior_history/index.json"])
        assert index["round_count"] == 2
        assert [r["date"] for r in index["rounds"]] == ["2026-11-30", "2026-12-07"]

        # Verify every SHA-256 recorded in index.json matches materialized bytes.
        for rel_inside, expected_sha in index["file_sha256"].items():
            full_rel = f"prior_history/{rel_inside}"
            assert full_rel in bundle.files
            assert prior_history._sha256_text(bundle.files[full_rel]) == expected_sha

        latest = json.loads(bundle.files["prior_history/latest.json"])["latest"]
        assert latest["run_id"] == "2026-12-07T1200Z"
        assert latest["ensemble"]["answers"]["Q1"]["probability"] == 0.6123
        assert latest["ensemble"]["summary"] == "SENTINEL_ENSEMBLE_SUMMARY_DEC07"
        assert len(latest["models"]) == 2

        # Both models' full rationales are present in Markdown and JSON.
        all_content = "\n".join(bundle.files.values())
        for sentinel in (
            "SENTINEL_ALPHA_OVERALL_DEC07",
            "SENTINEL_ALPHA_SEC1_DEC07",
            "SENTINEL_BETA_OVERALL_DEC07",
            "SENTINEL_BETA_SEC2_DEC07",
            "SENTINEL_GAMMA_OVERALL_NOV30",
            "https://example.org/alpha-dec07",
            "https://example.org/beta-dec07",
        ):
            assert sentinel in all_content

        # Prompt pointer is minimal (in-environment style: no raw rationale text dumped in prompt).
        assert "prior_history/README.md" in bundle.prompt_note
        assert "prior_history/index.json" in bundle.prompt_note
        assert "SENTINEL_" not in bundle.prompt_note
        assert len(bundle.prompt_note) < 400

    def test_scope_ensemble_max_rounds_caps_to_most_recent(self):
        rounds = _sample_rounds()
        bundle = prior_history.build_workspace_files(rounds, scope="ensemble", max_rounds=1)
        assert bundle.metadata["round_ids"] == ["2026-12-07T1200Z"]
        all_content = "\n".join(bundle.files.values())
        assert "SENTINEL_ALPHA_OVERALL_DEC07" in all_content
        assert "SENTINEL_ALPHA_OVERALL_NOV30" not in all_content
        assert "SENTINEL_GAMMA_OVERALL_NOV30" not in all_content

    def test_scope_self_strict_per_model_isolation(self, tmp_path):
        rounds = _sample_rounds()

        # Model A (Alpha) participated in both rounds.
        alpha_bundle = prior_history.build_workspace_files(
            rounds,
            scope="self",
            target_model="anthropic/claude-alpha-1",
        )
        assert alpha_bundle.metadata["rounds_included"] == 2
        assert alpha_bundle.metadata["rounds_skipped_no_match"] == 0
        ws_alpha = Path(
            workspace.prepare_workspace(
                tmp_path / "ws_alpha",
                files=alpha_bundle.files,
                readonly=alpha_bundle.readonly,
            )
        )
        alpha_dump = _all_text_in_dir(ws_alpha) + "\n" + alpha_bundle.prompt_note

        # Alpha MUST see its own forecasts & rationales across both rounds.
        assert "SENTINEL_ALPHA_OVERALL_DEC07" in alpha_dump
        assert "SENTINEL_ALPHA_SEC1_DEC07" in alpha_dump
        assert "SENTINEL_ALPHA_OVERALL_NOV30" in alpha_dump
        assert "0.7111" in alpha_dump
        assert "0.6222" in alpha_dump

        # Alpha MUST NEVER see Beta, Gamma, or ensemble numbers/summaries/weights.
        for forbidden in (
            "SENTINEL_BETA",
            "SENTINEL_GAMMA",
            "SENTINEL_ENSEMBLE",
            "gpt-beta-2",
            "GPT Beta 2",
            "gemini-gamma-3",
            "Gemini Gamma 3",
            "0.4641",
            "0.4888",
            "0.6123",
            "0.5555",
            "https://example.org/beta-dec07",
            '"weights"',
        ):
            assert forbidden not in alpha_dump, f"Leaked {forbidden!r} into Alpha's self-only workspace"

        # Model B (Beta) participated ONLY in round 2 (round 1 must be skipped cleanly).
        beta_bundle = prior_history.build_workspace_files(
            rounds,
            scope="self",
            target_model={"model": "openai/gpt-beta-2", "key": "gpt-beta-2", "label": "GPT Beta 2"},
        )
        assert beta_bundle.metadata["rounds_included"] == 1
        assert beta_bundle.metadata["rounds_skipped_no_match"] == 1
        assert beta_bundle.metadata["round_ids"] == ["2026-12-07T1200Z"]
        ws_beta = Path(
            workspace.prepare_workspace(
                tmp_path / "ws_beta",
                files=beta_bundle.files,
                readonly=beta_bundle.readonly,
            )
        )
        beta_dump = _all_text_in_dir(ws_beta) + "\n" + beta_bundle.prompt_note
        assert "SENTINEL_BETA_OVERALL_DEC07" in beta_dump
        assert "SENTINEL_BETA_SEC2_DEC07" in beta_dump
        assert "0.4641" in beta_dump
        for forbidden in (
            "SENTINEL_ALPHA",
            "SENTINEL_GAMMA",
            "SENTINEL_ENSEMBLE",
            "claude-alpha-1",
            "Claude Alpha 1",
            "gemini-gamma-3",
            "0.7111",
            "0.6123",
            "2026-11-30",
        ):
            assert forbidden not in beta_dump, f"Leaked {forbidden!r} into Beta's self-only workspace"

    def test_scope_self_unseen_model_and_version_isolation(self):
        rounds = _sample_rounds()
        # Unseen model gets empty history cleanly, zero leakage.
        delta_bundle = prior_history.build_workspace_files(
            rounds,
            scope="self",
            target_model="xai/grok-delta-4",
        )
        assert delta_bundle.metadata["rounds_included"] == 0
        assert delta_bundle.metadata["rounds_skipped_no_match"] == 2
        latest = json.loads(delta_bundle.files["prior_history/latest.json"])
        assert latest["latest"] is None
        dump = "\n".join(delta_bundle.files.values())
        assert "SENTINEL_" not in dump
        assert "claude-alpha-1" not in dump
        assert "No prior forecast rounds are recorded" in delta_bundle.prompt_note

        # Newer model version sharing the same slot key MUST NOT match older version's model ID.
        v2_bundle = prior_history.build_workspace_files(
            rounds,
            scope="self",
            target_model={"model": "anthropic/claude-alpha-2", "key": "claude-alpha-1", "label": "Claude Alpha 1"},
        )
        assert v2_bundle.metadata["rounds_included"] == 0

    def test_scope_self_rule_b_route_vs_pi_model_matching_and_isolation(self, tmp_path):
        """All 4 Rule B member dicts match canonical pi_model history with zero leakage."""
        r0 = prior_history.make_round(
            run_id="main_R0_R0",
            date="2026-12-17",
            timestamp="2026-12-17T14:00:00Z",
            instrument="strategy-ab-v1",
            aggregation="eci_weighted_mean",
            ensemble={
                "answers": {"Q1": {"probability": 0.5432}},
                "weights": {
                    "gpt-6.3-astra": 0.408,
                    "gemini-4-neon": 0.226,
                    "claude-fable-5-2": 0.216,
                    "muse-wonder": 0.150,
                },
                "summary": "SENTINEL_RULEB_ENSEMBLE_SUMMARY",
            },
            models=[
                prior_history.make_model_record(
                    model="openai/gpt-6.3-astra",
                    model_key="gpt-6.3-astra",
                    label="GPT-6.3 Astra",
                    answers={"Q1": {"probability": 0.6101}},
                    rationale="SENTINEL_ASTRA_OWN_RATIONALE",
                ),
                prior_history.make_model_record(
                    model="google/gemini-4-neon",
                    model_key="gemini-4-neon",
                    label="Gemini 4 Neon",
                    answers={"Q1": {"probability": 0.4202}},
                    rationale="SENTINEL_NEON_OWN_RATIONALE",
                ),
                prior_history.make_model_record(
                    model="anthropic/claude-fable-5-2",
                    model_key="claude-fable-5-2",
                    label="Claude Fable 5.2",
                    answers={"Q1": {"probability": 0.5303}},
                    rationale="SENTINEL_FABLE_OWN_RATIONALE",
                ),
                prior_history.make_model_record(
                    model="meta/muse-wonder-1.0",
                    model_key="muse-wonder",
                    label="Muse Wonder",
                    answers={"Q1": {"probability": 0.4904}},
                    rationale="SENTINEL_MUSE_OWN_RATIONALE",
                ),
            ],
        )

        # Exact panel.members shape produced by panel_resolver.py (route in `model`, canonical ID in `pi_model`).
        rule_b_members = [
            (
                {
                    "key": "gpt-6.3-astra",
                    "label": "GPT-6.3 Astra",
                    "epoch_name": "GPT-6.3 Astra",
                    "model": "openai/responses/gpt-6.3-astra",
                    "pi_model": "openai/gpt-6.3-astra",
                    "weight": 0.408,
                },
                "SENTINEL_ASTRA_OWN_RATIONALE",
                "0.6101",
            ),
            (
                {
                    "key": "gemini-4-neon",
                    "label": "Gemini 4 Neon",
                    "epoch_name": "Gemini 4 Neon",
                    "model": "gemini/gemini-4-neon",
                    "pi_model": "google/gemini-4-neon",
                    "weight": 0.226,
                },
                "SENTINEL_NEON_OWN_RATIONALE",
                "0.4202",
            ),
            (
                {
                    "key": "claude-fable-5-2",
                    "label": "Claude Fable 5.2",
                    "epoch_name": "Claude Fable 5.2",
                    "model": "anthropic/claude-fable-5-2",
                    "pi_model": "anthropic/claude-fable-5-2",
                    "weight": 0.216,
                },
                "SENTINEL_FABLE_OWN_RATIONALE",
                "0.5303",
            ),
            (
                {
                    "key": "muse-wonder",
                    "label": "Muse Wonder",
                    "epoch_name": "Muse Wonder",
                    "model": "meta/muse-wonder-1.0",
                    "pi_model": "meta/muse-wonder-1.0",
                    "weight": 0.150,
                },
                "SENTINEL_MUSE_OWN_RATIONALE",
                "0.4904",
            ),
        ]

        cfg = prior_history.make_config([r0], scope="self")
        for member, own_sentinel, own_prob in rule_b_members:
            bundle = prior_history.materialize_config(cfg, target_model=member)
            assert bundle.metadata["rounds_included"] == 1, member["key"]
            assert bundle.metadata["rounds_skipped_no_match"] == 0, member["key"]
            assert bundle.metadata["round_ids"] == ["main_R0_R0"]
            assert "1 prior round(s)" in bundle.prompt_note

            ws = Path(
                workspace.prepare_workspace(
                    tmp_path / f"ws_{member['key']}",
                    files=bundle.files,
                    readonly=bundle.readonly,
                )
            )
            dump = _all_text_in_dir(ws) + "\n" + bundle.prompt_note
            assert own_sentinel in dump
            assert own_prob in dump

            # Strict zero ensemble leakage.
            for ens_tok in ("SENTINEL_RULEB_ENSEMBLE_SUMMARY", "0.5432", '"weights"', '"ensemble"'):
                assert ens_tok not in dump, f"Leaked {ens_tok!r} into {member['key']}"

            # Strict zero cross-model leakage.
            for other_member, other_sentinel, other_prob in rule_b_members:
                if other_member["key"] == member["key"]:
                    continue
                for forbidden in (
                    other_sentinel,
                    other_prob,
                    other_member["key"],
                    other_member["label"],
                    other_member["pi_model"],
                ):
                    assert forbidden not in dump, (
                        f"Leaked {forbidden!r} from {other_member['key']} into {member['key']}"
                    )

        # Route-only string targets and route-only mapping targets (without pi_model) also match cleanly.
        for route_target, expected_sentinel in (
            ("openai/responses/gpt-6.3-astra", "SENTINEL_ASTRA_OWN_RATIONALE"),
            ("gemini/gemini-4-neon", "SENTINEL_NEON_OWN_RATIONALE"),
            ({"model": "openai/responses/gpt-6.3-astra", "key": "gpt-6.3-astra"}, "SENTINEL_ASTRA_OWN_RATIONALE"),
            ({"model": "gemini/gemini-4-neon", "key": "gemini-4-neon"}, "SENTINEL_NEON_OWN_RATIONALE"),
            ({"key": "gpt-6.3-astra"}, "SENTINEL_ASTRA_OWN_RATIONALE"),
        ):
            b = prior_history.materialize_config(cfg, target_model=route_target)
            assert b.metadata["rounds_included"] == 1, f"Failed for {route_target!r}"
            dump = "\n".join(b.files.values())
            assert expected_sentinel in dump
            assert "SENTINEL_RULEB_ENSEMBLE_SUMMARY" not in dump

        # Reverse direction: prior round recorded with legacy route strings matches canonical pi_model targets.
        r0_routes = prior_history.make_round(
            run_id="legacy_route_R0",
            date="2026-12-16",
            models=[
                prior_history.make_model_record(
                    model="openai/responses/gpt-6.3-astra",
                    model_key="gpt-6.3-astra",
                    label="GPT-6.3 Astra",
                    answers={"Q1": {"probability": 0.6101}},
                    rationale="SENTINEL_ASTRA_ROUTE_ROUND",
                ),
                prior_history.make_model_record(
                    model="gemini/gemini-4-neon",
                    model_key="gemini-4-neon",
                    label="Gemini 4 Neon",
                    answers={"Q1": {"probability": 0.4202}},
                    rationale="SENTINEL_NEON_ROUTE_ROUND",
                ),
            ],
        )
        for target, expected_sentinel, forbidden_sentinel in (
            ("openai/gpt-6.3-astra", "SENTINEL_ASTRA_ROUTE_ROUND", "SENTINEL_NEON_ROUTE_ROUND"),
            ("google/gemini-4-neon", "SENTINEL_NEON_ROUTE_ROUND", "SENTINEL_ASTRA_ROUTE_ROUND"),
            (rule_b_members[0][0], "SENTINEL_ASTRA_ROUTE_ROUND", "SENTINEL_NEON_ROUTE_ROUND"),
            (rule_b_members[1][0], "SENTINEL_NEON_ROUTE_ROUND", "SENTINEL_ASTRA_ROUTE_ROUND"),
        ):
            b = prior_history.build_workspace_files([r0_routes], scope="self", target_model=target)
            assert b.metadata["rounds_included"] == 1
            dump = "\n".join(b.files.values())
            assert expected_sentinel in dump
            assert forbidden_sentinel not in dump

        # Strict version-isolation negative tests: newer/other versions sharing the same slot key MUST NOT match.
        for mismatched_target in (
            {
                "key": "gpt-6.3-astra",
                "label": "GPT-6.3 Astra",
                "model": "openai/responses/gpt-6.4-astra",
                "pi_model": "openai/gpt-6.4-astra",
            },
            {
                "key": "gpt-6.3-astra",
                "label": "GPT-6.3 Astra",
                "model": "openai/responses/gpt-6.2-astra",
                "pi_model": "openai/gpt-6.2-astra",
            },
            {
                "key": "gemini-4-neon",
                "label": "Gemini 4 Neon",
                "model": "gemini/gemini-4-carbon",
                "pi_model": "google/gemini-4-carbon",
            },
            "openai/responses/gpt-6.4-astra",
            "gemini/gemini-4-carbon",
        ):
            b = prior_history.materialize_config(cfg, target_model=mismatched_target)
            assert b.metadata["rounds_included"] == 0, f"Unexpected match for {mismatched_target!r}"
            assert b.metadata["rounds_skipped_no_match"] == 1
            dump = "\n".join(b.files.values())
            assert "SENTINEL_" not in dump

        # workspace.run() with a route string model (no history_model override) matches pi_model history cleanly.
        res = workspace.run(
            "openai/responses/gpt-6.3-astra",
            "Forecast Q1.",
            workdir=tmp_path / "ws_run_route",
            files={"README.md": "Instructions\n"},
            readonly=("README.md",),
            prior_history=cfg,
            harness_run=lambda **kw: {"cells": {}, "answer": {"rationale": "ok"}, "evidence": [], "usage": {}, "rc": 0},
        )
        assert res["prior_history"]["rounds_included"] == 1
        assert res["prior_history"]["rounds_skipped_no_match"] == 0
        ws_run_dump = _all_text_in_dir(Path(res["workspace_dir"]) / "prior_history")
        assert "SENTINEL_ASTRA_OWN_RATIONALE" in ws_run_dump
        assert "SENTINEL_NEON_OWN_RATIONALE" not in ws_run_dump
        assert "SENTINEL_RULEB_ENSEMBLE_SUMMARY" not in ws_run_dump

    def test_scope_self_requires_target_model(self):
        rounds = _sample_rounds()
        with pytest.raises(ValueError, match="target_model"):
            prior_history.build_workspace_files(rounds, scope="self", target_model=None)
        with pytest.raises(ValueError, match="target_model"):
            prior_history.build_workspace_files(rounds, scope="self", target_model="   ")

    def test_collision_and_invalid_config_rejected(self, tmp_path):
        rounds = _sample_rounds()
        with pytest.raises(ValueError, match="collides"):
            prior_history.check_no_path_collisions({"prior_history/custom.txt": "x"}, "prior_history")
        with pytest.raises(ValueError, match="collides"):
            workspace.run(
                "anthropic/claude-alpha-1",
                "Prompt",
                workdir=tmp_path / "run",
                files={"prior_history/readme.txt": "conflict"},
                prior_history=prior_history.make_config(rounds, scope="ensemble"),
                harness_run=lambda **kw: {},
            )
        with pytest.raises(ValueError, match="scope"):
            prior_history.validate_config({"scope": "all", "rounds": []})
        with pytest.raises(ValueError, match="cannot be '.'"):
            prior_history.validate_config({"scope": "ensemble", "dir": ".", "rounds": []})
        with pytest.raises(PermissionError, match="escapes workspace"):
            prior_history.validate_config({"scope": "ensemble", "dir": "../outside", "rounds": []})
        with pytest.raises(ValueError, match="strict JSON-serializable"):
            prior_history.make_model_record("anthropic/claude-alpha-1", {"Q1": float("nan")})


class TestPriorHistoryReadOnlyAndBwrapSandbox:
    def test_workspace_file_tools_enforce_readonly_on_prior_history(self, tmp_path):
        bundle = prior_history.build_workspace_files(_sample_rounds(), scope="ensemble")
        ws = workspace.prepare_workspace(
            tmp_path / "ws",
            files={"README.md": "Main task\n", **bundle.files},
            readonly=("README.md", *bundle.readonly),
            ensure_dirs=("output",),
        )
        ro = ("README.md", *bundle.readonly)

        # Agent CAN list, read, and grep prior_history/.
        ls_top = workspace.tool_ls({}, workspace_dir=ws, readonly=ro)
        ph_entry = next(e for e in ls_top["entries"] if e["path"] == "prior_history/")
        assert ph_entry["readonly"] is True

        rd = workspace.tool_read({"path": "prior_history/index.json"}, workspace_dir=ws, readonly=ro)
        assert "fri-prior-history-v1" in rd["content"]

        gr = workspace.tool_grep({"pattern": "SENTINEL_ALPHA_SEC1_DEC07", "path": "prior_history"}, workspace_dir=ws, readonly=ro)
        assert len(gr["matches"]) >= 1

        # Agent CANNOT write, overwrite, edit, or add files anywhere under prior_history/.
        for bad_target in (
            "prior_history/index.json",
            "prior_history/README.md",
            "prior_history/new_file.txt",
            "prior_history/rounds/injected.json",
        ):
            with pytest.raises(PermissionError, match="read-only"):
                workspace.tool_write({"path": bad_target, "content": "tampered"}, workspace_dir=ws, readonly=ro)

        with pytest.raises(PermissionError, match="read-only"):
            workspace.tool_edit(
                {"path": "prior_history/README.md", "old_text": "Read-Only", "new_text": "Writable"},
                workspace_dir=ws,
                readonly=ro,
            )

        # Writing to output/ still succeeds.
        wr = workspace.tool_write({"path": "output/result.json", "content": '{"ok": true}\n'}, workspace_dir=ws, readonly=ro)
        assert wr["ok"] is True

    def test_bwrap_sandbox_enforces_kernel_readonly_on_prior_history(self, tmp_path):
        if workspace.detect_sandbox_backend("bwrap") != "bwrap":
            pytest.skip("bwrap unavailable in test environment")

        bundle = prior_history.build_workspace_files(_sample_rounds(), scope="ensemble")
        ws = workspace.prepare_workspace(
            tmp_path / "ws",
            files={"README.md": "Task\n", **bundle.files},
            readonly=("README.md", *bundle.readonly),
            ensure_dirs=("output",),
        )
        ro = ("README.md", *bundle.readonly)

        probe_code = """
import errno, json, os, pathlib

# 1. Reading prior_history works cleanly.
idx = json.loads(pathlib.Path("prior_history/index.json").read_text(encoding="utf-8"))
assert idx["round_count"] == 2
latest = json.loads(pathlib.Path("prior_history/latest.json").read_text(encoding="utf-8"))
assert latest["latest"]["ensemble"]["answers"]["Q1"]["probability"] == 0.6123

results = {}

# 2. Overwriting an existing file in prior_history MUST fail.
try:
    open("prior_history/index.json", "w").write("tampered")
    results["overwrite"] = "ALLOWED"
except OSError as e:
    results["overwrite"] = e.errno

# 3. Creating a new file inside prior_history MUST fail.
try:
    open("prior_history/injected.txt", "w").write("tampered")
    results["create"] = "ALLOWED"
except OSError as e:
    results["create"] = e.errno

# 4. Deleting a file inside prior_history MUST fail.
try:
    os.unlink("prior_history/README.md")
    results["unlink"] = "ALLOWED"
except OSError as e:
    results["unlink"] = e.errno

# 5. chmod on a file inside prior_history MUST fail on kernel ro-bind.
try:
    os.chmod("prior_history/index.json", 0o644)
    results["chmod"] = "ALLOWED"
except OSError as e:
    results["chmod"] = e.errno

# 6. Writing outside prior_history (e.g. output/) works cleanly.
pathlib.Path("output/check.json").write_text(json.dumps(results), encoding="utf-8")
print(json.dumps(results))
"""
        res = workspace.run_sandboxed_python(
            ws,
            code=probe_code,
            readonly=ro,
            sandbox_backend="bwrap",
        )
        assert res["ok"] is True, res["stderr"]
        assert res["sandbox"] == "bwrap"
        outcomes = json.loads(res["stdout"].strip())
        for op in ("overwrite", "create", "unlink", "chmod"):
            assert outcomes[op] in (errno.EROFS, errno.EACCES, errno.EPERM), f"{op} was not blocked: {outcomes}"


class TestPriorHistoryServiceIntegration:
    def test_schema_validates_workspace_prior_history_and_protects_dir(self):
        rounds = _sample_rounds()
        spec = _sample_workspace_spec()
        spec["workspace"]["prior_history"] = prior_history.make_config(rounds, scope="self", max_rounds=2)

        norm = validate_job_spec(spec)
        assert norm["workspace"]["prior_history"]["scope"] == "self"
        assert norm["workspace"]["prior_history"]["dir"] == "prior_history"
        assert "prior_history" in norm["workspace"]["readonly"]

        est = estimate_job_cost(norm, panel_size=2)
        assert est["estimated_cost_usd"] > 0

        # Reject collision with workspace.files
        bad = _sample_workspace_spec()
        bad["workspace"]["files"]["prior_history/notes.txt"] = "collision"
        bad["workspace"]["prior_history"] = prior_history.make_config(rounds, scope="ensemble")
        with pytest.raises(SpecValidationError, match="collides"):
            validate_job_spec(bad)

        # Reject invalid scope
        bad2 = _sample_workspace_spec()
        bad2["workspace"]["prior_history"] = {"scope": "bogus", "rounds": []}
        with pytest.raises(SpecValidationError, match="scope"):
            validate_job_spec(bad2)

    def test_worker_materializes_isolated_self_history_per_panel_model(self, tmp_path):
        if workspace.detect_sandbox_backend("bwrap") != "bwrap":
            pytest.skip("bwrap unavailable in test environment")

        fx = _LiveWorkspaceServiceFixture(tmp_path)
        try:
            rounds = _sample_rounds()
            spec = _sample_workspace_spec(
                ensemble={
                    "rule": "explicit",
                    "models": ["anthropic/claude-alpha-1", "openai/gpt-beta-2"],
                },
            )
            spec["workspace"]["prior_history"] = prior_history.make_config(rounds, scope="self")

            client = fx.client(common_name="cos-main-cid")
            sub = client.submit(spec)
            job_id = sub["job_id"]
            assert sub["status"] == "queued"

            seen_prompts: dict[str, str] = {}
            seen_workspaces: dict[str, str] = {}

            def fake_baseline_run(model, prompt, *, workdir, extra_tools=None, **kwargs):
                seen_prompts[model] = prompt
                ws_dir = next(
                    t["handler"]["kwargs"]["workspace_dir"]
                    for t in (extra_tools or [])
                    if t["name"] == "read"
                )
                ro = next(
                    t["handler"]["kwargs"]["readonly"]
                    for t in (extra_tools or [])
                    if t["name"] == "write"
                )
                seen_workspaces[model] = ws_dir

                # Confirm agent cannot tamper with prior_history via workspace tools or bwrap.
                with pytest.raises(PermissionError, match="read-only"):
                    workspace.tool_write(
                        {"path": "prior_history/tamper.txt", "content": "nope"},
                        workspace_dir=ws_dir,
                        readonly=ro,
                    )
                py_res = workspace.tool_run_python(
                    {
                        "code": (
                            "import pathlib\n"
                            "try:\n"
                            "    pathlib.Path('prior_history/index.json').write_text('x')\n"
                            "    raise SystemExit(2)\n"
                            "except OSError:\n"
                            "    pathlib.Path('output/out.csv').write_text('42\\n', encoding='utf-8')\n"
                        )
                    },
                    workspace_dir=ws_dir,
                    readonly=ro,
                    sandbox_backend="bwrap",
                )
                assert py_res["ok"] is True, py_res["stderr"]
                return {
                    "cells": {},
                    "answer": {"rationale": f"Done for {model}"},
                    "evidence": [],
                    "usage": {"turns": 2, "input_tokens": 100, "output_tokens": 50, "cost_usd": 0.05},
                    "rc": 0,
                }

            status = execute_job(
                job_id,
                store=fx.store,
                jobs_dir=fx.jobs_dir,
                env_file=fx.env_file,
                eci_dir=fx.eci_dir,
                baseline_runner=fake_baseline_run,
            )
            assert status == "succeeded"

            # Verify strict per-model isolation across the two panel workspaces!
            alpha_ws = Path(seen_workspaces["anthropic/claude-alpha-1"])
            beta_ws = Path(seen_workspaces["openai/gpt-beta-2"])
            alpha_dump = _all_text_in_dir(alpha_ws / "prior_history")
            beta_dump = _all_text_in_dir(beta_ws / "prior_history")

            assert "SENTINEL_ALPHA_OVERALL_DEC07" in alpha_dump
            assert "SENTINEL_ALPHA_OVERALL_NOV30" in alpha_dump
            assert "SENTINEL_BETA" not in alpha_dump
            assert "SENTINEL_GAMMA" not in alpha_dump
            assert "SENTINEL_ENSEMBLE" not in alpha_dump

            assert "SENTINEL_BETA_OVERALL_DEC07" in beta_dump
            assert "SENTINEL_ALPHA" not in beta_dump
            assert "SENTINEL_GAMMA" not in beta_dump
            assert "SENTINEL_ENSEMBLE" not in beta_dump

            # Verify concise prompt pointer was appended for both models.
            assert "prior_history/README.md" in seen_prompts["anthropic/claude-alpha-1"]
            assert "2 prior round(s)" in seen_prompts["anthropic/claude-alpha-1"]
            assert "1 prior round(s)" in seen_prompts["openai/gpt-beta-2"]

            # Verify result.json records provenance and excludes prior_history from model workspace_artifacts.
            result = client.result(job_id)
            by_model = {m["pi_model"]: m for m in result["models"]}
            assert by_model["anthropic/claude-alpha-1"]["workspace_artifacts"] == ["output/out.csv"]
            assert by_model["openai/gpt-beta-2"]["workspace_artifacts"] == ["output/out.csv"]
            assert by_model["anthropic/claude-alpha-1"]["prior_history"]["rounds_included"] == 2
            assert by_model["openai/gpt-beta-2"]["prior_history"]["rounds_included"] == 1
        finally:
            fx.close()

    def test_worker_scope_self_matches_route_vs_pi_model_panel_members(self, tmp_path):
        """End-to-end worker test: panel members with route != pi_model match canonical prior rounds."""
        if workspace.detect_sandbox_backend("bwrap") != "bwrap":
            pytest.skip("bwrap unavailable in test environment")

        fx = _LiveWorkspaceServiceFixture(tmp_path)
        try:
            fx.env_file.write_text(
                fx.env_file.read_text(encoding="utf-8") + "META_API_KEY=meta-live-secret\n",
                encoding="utf-8",
            )
            r0 = prior_history.make_round(
                run_id="main_R0_R0",
                date="2026-12-17",
                ensemble={
                    "answers": {"Q1": {"probability": 0.5555}},
                    "weights": {
                        "gpt-6.3-astra": 0.408,
                        "gemini-4-neon": 0.226,
                        "claude-fable-5-2": 0.216,
                        "muse-wonder": 0.150,
                    },
                    "summary": "SENTINEL_WORKER_ENSEMBLE",
                },
                models=[
                    prior_history.make_model_record(
                        model="openai/gpt-6.3-astra",
                        model_key="gpt-6.3-astra",
                        label="GPT-6.3 Astra",
                        answers={"Q1": {"probability": 0.6101}},
                        rationale="SENTINEL_WORKER_ASTRA",
                    ),
                    prior_history.make_model_record(
                        model="google/gemini-4-neon",
                        model_key="gemini-4-neon",
                        label="Gemini 4 Neon",
                        answers={"Q1": {"probability": 0.4202}},
                        rationale="SENTINEL_WORKER_NEON",
                    ),
                    prior_history.make_model_record(
                        model="anthropic/claude-fable-5-2",
                        model_key="claude-fable-5-2",
                        label="Claude Fable 5.2",
                        answers={"Q1": {"probability": 0.5303}},
                        rationale="SENTINEL_WORKER_FABLE",
                    ),
                    prior_history.make_model_record(
                        model="meta/muse-wonder-1.0",
                        model_key="muse-wonder",
                        label="Muse Wonder",
                        answers={"Q1": {"probability": 0.4904}},
                        rationale="SENTINEL_WORKER_MUSE",
                    ),
                ],
            )
            spec = _sample_workspace_spec(
                ensemble={
                    "rule": "explicit",
                    "models": [
                        "openai/responses/gpt-6.3-astra",
                        "gemini/gemini-4-neon",
                        "anthropic/claude-fable-5-2",
                        "meta/muse-wonder-1.0",
                    ],
                },
            )
            spec["workspace"]["prior_history"] = prior_history.make_config([r0], scope="self")

            client = fx.client(common_name="cos-main-cid")
            sub = client.submit(spec)
            job_id = sub["job_id"]
            assert sub["status"] == "queued"

            seen_workspaces: dict[str, str] = {}
            seen_prompts: dict[str, str] = {}

            def fake_baseline_run(model, prompt, *, workdir, extra_tools=None, **kwargs):
                seen_prompts[model] = prompt
                ws_dir = next(
                    t["handler"]["kwargs"]["workspace_dir"]
                    for t in (extra_tools or [])
                    if t["name"] == "read"
                )
                seen_workspaces[model] = ws_dir
                (Path(ws_dir) / "output" / "out.csv").write_text("42\n", encoding="utf-8")
                return {
                    "cells": {},
                    "answer": {"rationale": f"Done for {model}"},
                    "evidence": [],
                    "usage": {"turns": 1, "input_tokens": 50, "output_tokens": 25, "cost_usd": 0.02},
                    "rc": 0,
                }

            status = execute_job(
                job_id,
                store=fx.store,
                jobs_dir=fx.jobs_dir,
                env_file=fx.env_file,
                eci_dir=fx.eci_dir,
                baseline_runner=fake_baseline_run,
            )
            assert status == "succeeded"

            expected = {
                "openai/responses/gpt-6.3-astra": ("openai/gpt-6.3-astra", "SENTINEL_WORKER_ASTRA"),
                "gemini/gemini-4-neon": ("google/gemini-4-neon", "SENTINEL_WORKER_NEON"),
                "anthropic/claude-fable-5-2": ("anthropic/claude-fable-5-2", "SENTINEL_WORKER_FABLE"),
                "meta/muse-wonder-1.0": ("meta/muse-wonder-1.0", "SENTINEL_WORKER_MUSE"),
            }
            all_sentinels = {s for _, s in expected.values()}

            result = client.result(job_id)
            by_pi = {m["pi_model"]: m for m in result["models"]}

            for route, (pi_id, own_sentinel) in expected.items():
                assert by_pi[pi_id]["prior_history"]["rounds_included"] == 1
                assert by_pi[pi_id]["prior_history"]["rounds_skipped_no_match"] == 0
                assert "1 prior round(s)" in seen_prompts[route]
                dump = _all_text_in_dir(Path(seen_workspaces[route]) / "prior_history")
                assert own_sentinel in dump
                assert "SENTINEL_WORKER_ENSEMBLE" not in dump
                for other_sentinel in all_sentinels - {own_sentinel}:
                    assert other_sentinel not in dump
        finally:
            fx.close()

    def test_from_service_result_adapter(self):
        service_result = {
            "schema_version": "1",
            "project": "demo",
            "title": "Demo job",
            "mode": "questions",
            "aggregation": {"method": "eci_weighted_mean", "weights": {"alpha": 0.6, "beta": 0.4}},
            "items": [
                {
                    "question_id": "q1",
                    "horizon": "2027",
                    "answer_type": "binary",
                    "aggregate": {"probability": 0.58},
                }
            ],
            "models": [
                {
                    "model_key": "alpha",
                    "epoch_name": "Alpha 1",
                    "pi_model": "anthropic/claude-alpha-1",
                    "status": "succeeded",
                    "answer": {"rationale": "Alpha overall rationale", "key_sources": ["https://example.org/a"]},
                    "cells": {"q1|2027": {"question_id": "q1", "horizon": "2027", "probability": 0.65, "rationale": "Alpha q1 note"}},
                },
                {
                    "model_key": "beta",
                    "epoch_name": "Beta 2",
                    "pi_model": "openai/gpt-beta-2",
                    "status": "failed",
                    "answer": {},
                    "cells": {},
                },
            ],
        }
        rnd = prior_history.from_service_result(service_result, run_id="job-123", date="2026-12-10")
        assert rnd["run_id"] == "job-123"
        assert rnd["ensemble"]["answers"]["q1"]["2027"] == {"probability": 0.58}
        assert len(rnd["models"]) == 1
        assert rnd["models"][0]["model"] == "anthropic/claude-alpha-1"
        assert rnd["models"][0]["rationale"] == "Alpha overall rationale"
        assert rnd["models"][0]["rationales"]["q1|2027"] == "Alpha q1 note"
