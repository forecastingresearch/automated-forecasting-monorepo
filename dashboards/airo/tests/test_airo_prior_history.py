"""Tests for AIRO workspace prior-history adapter (`redlines.prior_history`)."""
from __future__ import annotations

import json

from fri_forecaster import prior_history

from redlines import prior_history as airo_prior_history


def _synthetic_airo_rows():
    rows = []
    specs = [
        ("2026-12-01", "2026-12-01T1200Z", "anthropic/claude-alpha-1", "Alpha 1", 0.30, "AIRO_ALPHA_CALL_DEC01", "AIRO_ALPHA_DEBRIEF_DEC01"),
        ("2026-12-01", "2026-12-01T1200Z", "openai/gpt-beta-2", "Beta 2", 0.10, "AIRO_BETA_CALL_DEC01", "AIRO_BETA_DEBRIEF_DEC01"),
        ("2026-12-08", "2026-12-08T1200Z", "anthropic/claude-alpha-1", "Alpha 1", 0.34, "AIRO_ALPHA_CALL_DEC08", "AIRO_ALPHA_DEBRIEF_DEC08"),
        ("2026-12-08", "2026-12-08T1200Z", "openai/gpt-beta-2", "Beta 2", 0.14, "AIRO_BETA_CALL_DEC08", "AIRO_BETA_DEBRIEF_DEC08"),
    ]
    for day, run_id, model, label, prob, call_rat, debrief_rat in specs:
        rows.append({
            "run_id": run_id,
            "run_date": day,
            "elicited_at": f"{day}T12:10:00+00:00",
            "condition": "none",
            "scenario": None,
            "instrument_version": "combined-v3",
            "model": model,
            "label": label,
            "question_id": "1. AI Cyberattack 1k Deaths",
            "forecasts": [{"horizon": "1y", "probability": prob}, {"horizon": "5y", "probability": min(1.0, prob + 0.1)}],
            "rationale": call_rat,
            "debrief": {"1. AI Cyberattack 1k Deaths": {"rationale": debrief_rat}},
            "key_sources": [f"https://example.org/{label.lower().replace(' ', '-')}-{day}"],
            "elicited": {
                "target_date": "2027-12-01",
                "eci_forecast": {"p10": 150, "p25": 160, "p50": 170, "p75": 180, "p90": 190},
            },
        })
    return rows


def test_airo_rounds_from_rows_ensemble_and_self_isolation():
    rows = _synthetic_airo_rows()
    rounds = airo_prior_history.rounds_from_rows(rows, require_complete_panel=False)
    assert len(rounds) == 2
    assert [r["date"] for r in rounds] == ["2026-12-01", "2026-12-08"]

    # Ensemble view includes median probabilities, ECI forecast, and both models' rationales & debriefs.
    ens_bundle = prior_history.build_workspace_files(rounds, scope="ensemble")
    latest = json.loads(ens_bundle.files["prior_history/latest.json"])["latest"]
    assert latest["ensemble"]["answers"]["1. AI Cyberattack 1k Deaths"]["1y"] == 0.24
    assert latest["ensemble"]["extra"]["eci_forecast"]["p50"] == 170.0
    ens_text = "\n".join(ens_bundle.files.values())
    assert "AIRO_ALPHA_CALL_DEC08" in ens_text
    assert "AIRO_ALPHA_DEBRIEF_DEC08" in ens_text
    assert "AIRO_BETA_CALL_DEC08" in ens_text
    assert "AIRO_BETA_DEBRIEF_DEC08" in ens_text

    # Self view for Alpha excludes Beta and ensemble completely.
    alpha_bundle = prior_history.build_workspace_files(
        rounds,
        scope="self",
        target_model="anthropic/claude-alpha-1",
    )
    alpha_text = "\n".join(alpha_bundle.files.values())
    assert "AIRO_ALPHA_CALL_DEC01" in alpha_text
    assert "AIRO_ALPHA_DEBRIEF_DEC08" in alpha_text
    assert "AIRO_BETA" not in alpha_text
    assert "gpt-beta-2" not in alpha_text
    assert "0.24" not in alpha_text
