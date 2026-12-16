"""Tests for EEAI workspace prior-history adapter (`eeai.instruments.direct.prior_history`)."""
from __future__ import annotations

from datetime import date
import json

from fri_forecaster import prior_history

from eeai.instruments.direct import prior_history as eeai_prior_history, questions as S, run as eeai_run, synthetic
from eeai.outcomes import past_values


def test_eeai_load_workspace_history_preserves_rationales_and_self_isolation(tmp_path):
    survey = S.load()
    history = past_values.history()
    members = [
        {"key": "alpha", "model": "anthropic/claude-alpha-1", "label": "Alpha 1"},
        {"key": "beta", "model": "openai/gpt-beta-2", "label": "Beta 2"},
    ]

    for day_str in ("2026-12-01", "2026-12-08"):
        today = date.fromisoformat(day_str)
        run_id = f"{day_str}T0000Z"
        hrun = synthetic.harness_run(survey, history, today)
        all_rows = []
        for m in members:
            rows = eeai_run.ask(
                m,
                survey,
                history,
                today,
                run_id,
                panel={"members": members, "k": 2},
                harness_run=hrun,
                env={"FORECASTER_SEARCH": "exa"},
                synthetic=True,
            )
            # Attach distinct sentinel rationales to test isolation.
            rows[0]["call"]["rationale"] = f"EEAI_CALL_{m['key'].upper()}_{day_str}"
            for r in rows:
                r["rationale"] = f"EEAI_Q_{m['key'].upper()}_{r['question_id']}_{day_str}"
            all_rows.extend(rows)
        (tmp_path / f"{run_id}.jsonl").write_text(
            "\n".join(json.dumps(r) for r in all_rows) + "\n",
            encoding="utf-8",
        )

    cfg_ens = eeai_prior_history.workspace_history_config(tmp_path, scope="ensemble", survey=survey)
    bundle_ens = prior_history.materialize_config(cfg_ens)
    assert bundle_ens.metadata["rounds_included"] == 2
    ens_text = "\n".join(bundle_ens.files.values())
    assert "EEAI_CALL_ALPHA_2026-12-08" in ens_text
    assert "EEAI_CALL_BETA_2026-12-08" in ens_text
    first_qid = survey["questions"][0]["id"]
    assert f"EEAI_Q_ALPHA_{first_qid}_2026-12-01" in ens_text
    assert f"EEAI_Q_BETA_{first_qid}_2026-12-08" in ens_text

    # Strict self-isolation for Beta: sees only Beta's rationales & forecasts.
    cfg_self = eeai_prior_history.workspace_history_config(tmp_path, scope="self", survey=survey)
    bundle_beta = prior_history.materialize_config(cfg_self, target_model=members[1])
    beta_text = "\n".join(bundle_beta.files.values())
    assert "EEAI_CALL_BETA_2026-12-08" in beta_text
    assert f"EEAI_Q_BETA_{first_qid}_2026-12-01" in beta_text
    assert "EEAI_CALL_ALPHA" not in beta_text
    assert "EEAI_Q_ALPHA" not in beta_text
    assert "claude-alpha-1" not in beta_text
    assert '"ensemble"' not in beta_text
