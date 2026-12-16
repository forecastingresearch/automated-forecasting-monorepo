"""Tests for RSI workspace prior-history adapter (`rsi_dashboard.prior.load_workspace_history`)."""
from __future__ import annotations

import hashlib
import json

from fri_forecaster import prior_history

from rsi_dashboard import prior, run
from rsi_dashboard.instrument import parse, synthetic


def _write_completed_rsi_run(
    folder,
    *,
    day: str,
    survey: str,
    sections: list[dict],
    members: list[dict],
    per_model_overrides: dict[str, dict],
    web_access: str = "full-web",
    weekly_summary: dict | None = None,
):
    folder.mkdir(parents=True, exist_ok=True)
    prompt = prior.build_prompt(day, survey, has_prior=False)
    digest = hashlib.sha256(prompt.encode()).hexdigest()
    plan = {
        "condition": "baseline",
        "search": "exa",
        "web_access": web_access,
        "blocked_domains": [] if web_access != "fri-blocked" else ["forecastingresearch.org"],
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
        ov = per_model_overrides.get(member["key"], {})
        for qid, vals in ov.get("answers", {}).items():
            resp["answers"][qid].update(vals)
        for sec_id, text in ov.get("rationales", {}).items():
            resp["rationales"][sec_id] = text
        rec = {
            "search": "exa",
            "web_access": web_access,
            "blocked_domains": plan["blocked_domains"],
            "model": member["model"],
            "prompt_sha256": digest,
            "response": resp,
            "usage": {},
            "evidence": [],
        }
        run.save(folder / f"{member['key']}.json", rec)
        responses.append(resp)

    from statistics import median
    from rsi_dashboard.instrument import fields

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
            "web_access": web_access,
            "blocked_domains": plan["blocked_domains"],
            "date": day,
            "prompt_sha256": digest,
            "models": [m["model"] for m in members],
            "answers": ens,
        },
    )
    if weekly_summary is not None:
        run.save(folder / "weekly_summary.json", weekly_summary)


def test_rsi_workspace_history_preserves_full_rationales_and_self_isolation(tmp_path):
    survey = run.SOURCE.read_text(encoding="utf-8")
    sections = parse(survey)
    members = [
        {"key": "alpha", "model": "anthropic/claude-alpha-1", "label": "Alpha 1"},
        {"key": "beta", "model": "openai/gpt-beta-2", "label": "Beta 2"},
    ]

    _write_completed_rsi_run(
        tmp_path / "20261201T120000.000000Z",
        day="2026-12-01",
        survey=survey,
        sections=sections,
        members=members,
        per_model_overrides={
            "alpha": {
                "answers": {"Q1.1": {"p10": 10, "p50": 20, "p90": 30}, "Q5.1": {"probability": 72}},
                "rationales": {"1": "RSI_ALPHA_SEC1_DEC01_RATIONALE"},
            },
            "beta": {
                "answers": {"Q1.1": {"p10": 2, "p50": 4, "p90": 6}, "Q5.1": {"probability": 32}},
                "rationales": {"1": "RSI_BETA_SEC1_DEC01_RATIONALE"},
            },
        },
    )
    _write_completed_rsi_run(
        tmp_path / "20261208T120000.000000Z",
        day="2026-12-08",
        survey=survey,
        sections=sections,
        members=members,
        per_model_overrides={
            "alpha": {
                "answers": {"Q1.1": {"p10": 12, "p50": 24, "p90": 36}, "Q5.1": {"probability": 80}},
                "rationales": {"1": "RSI_ALPHA_SEC1_DEC08_RATIONALE"},
            },
            "beta": {
                "answers": {"Q1.1": {"p10": 4, "p50": 8, "p90": 12}, "Q5.1": {"probability": 40}},
                "rationales": {"1": "RSI_BETA_SEC1_DEC08_RATIONALE"},
            },
        },
    )

    cfg_ens = prior.workspace_history_config(tmp_path, survey, sections, scope="ensemble")
    bundle_ens = prior_history.materialize_config(cfg_ens)
    assert bundle_ens.metadata["rounds_included"] == 2
    ens_all = "\n".join(bundle_ens.files.values())
    assert "RSI_ALPHA_SEC1_DEC01_RATIONALE" in ens_all
    assert "RSI_BETA_SEC1_DEC08_RATIONALE" in ens_all
    latest_ens = json.loads(bundle_ens.files["prior_history/latest.json"])["latest"]
    assert latest_ens["ensemble"]["answers"]["Q5.1"]["probability"] == 60
    assert latest_ens["ensemble"]["answers"]["Q1.1"] == {"p10": 8, "p50": 16, "p90": 24}

    # Strict self isolation for Alpha: sees ONLY Alpha's rationales and numbers.
    cfg_self = prior.workspace_history_config(tmp_path, survey, sections, scope="self")
    bundle_alpha = prior_history.materialize_config(cfg_self, target_model=members[0])
    alpha_all = "\n".join(bundle_alpha.files.values())
    assert "RSI_ALPHA_SEC1_DEC01_RATIONALE" in alpha_all
    assert "RSI_ALPHA_SEC1_DEC08_RATIONALE" in alpha_all
    assert "RSI_BETA_SEC1" not in alpha_all
    assert "gpt-beta-2" not in alpha_all
    assert '"ensemble"' not in alpha_all

    # Blind scope='none' loads nothing.
    cfg_none = prior.workspace_history_config(tmp_path, survey, sections, scope="none")
    bundle_none = prior_history.materialize_config(cfg_none)
    assert bundle_none.files == {}


def test_rsi_workspace_history_handles_legacy_oct29_per_variant_rationale_dicts(tmp_path, monkeypatch):
    from rsi_dashboard import results as rsi_results

    survey = run.SOURCE.read_text(encoding="utf-8")
    sections = parse(survey)
    fake_oct29 = {
        "id": "2026-10-29-airo",
        "date": "2026-10-29",
        "web_access": "full-web",
        "method": "AIRO five-prompt average per model, then median across models",
        "answers": {"Q1.1": {"p10": 5, "p50": 15, "p90": 35}},
        "models": [
            {
                "id": "anthropic/claude-opus-5-5",
                "label": "Opus 5.5",
                "answers": {"Q1.1": {"p10": 5, "p50": 15, "p90": 35}},
                "question_rationales": {
                    "Q1.1": {
                        "none": "Baseline variant rationale for Q1.1.",
                        "recent": "Recent-news variant rationale for Q1.1.",
                    }
                },
            }
        ],
    }
    monkeypatch.setattr(rsi_results, "load_runs", lambda *a, **kw: [fake_oct29])
    rounds = prior.load_workspace_history(tmp_path, survey, sections)
    assert len(rounds) == 1
    q11_rat = rounds[0]["models"][0]["rationales"]["Q1.1"]
    assert "[none] Baseline variant rationale for Q1.1." in q11_rat
    assert "[recent] Recent-news variant rationale for Q1.1." in q11_rat
    bundle = prior_history.build_workspace_files(rounds, scope="ensemble")
    assert "Baseline variant rationale for Q1.1." in "\n".join(bundle.files.values())
