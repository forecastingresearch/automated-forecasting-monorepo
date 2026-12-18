from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import pytest
from fri_forecaster import baseline, harness, workspace as ws_mod

from rsi_dashboard import run, workspace_mode
from rsi_dashboard.instrument import parse, synthetic


def _write_ws_forecast(kwargs, answer):
    tools_by_name = {t["name"]: t for t in kwargs["extra_tools"]}
    ws_dir = Path(tools_by_name["write"]["handler"]["kwargs"]["workspace_dir"])
    ro = tools_by_name["write"]["handler"]["kwargs"]["readonly"]
    ws_mod.tool_write(
        {"path": "forecast.json", "content": json.dumps(answer)},
        workspace_dir=str(ws_dir),
        readonly=ro,
    )
    return ws_dir


def test_baseline_run_recovers_only_missing_member(tmp_path, monkeypatch):
    source = run.SOURCE.read_text()
    response = synthetic(parse(source))
    members = [{"key": key, "model": "fake/" + key} for key in ("first", "second")]
    monkeypatch.setattr(run, "PROJECT", tmp_path)
    monkeypatch.setattr(run.panel, "panel", lambda **kwargs: (members, {"snapshot": datetime.now(timezone.utc).date().isoformat()}))
    monkeypatch.setattr(run.keys, "load_keys", lambda: ["EXA_API_KEY"])
    calls = []

    def scripted(**kwargs):
        calls.append(kwargs["model"])
        assert kwargs["system"] == baseline.SYSTEM
        assert "survey.md" in kwargs["prompt"]
        assert source.rstrip() not in kwargs["prompt"]
        assert kwargs["min_research"] == 0
        assert kwargs["research_tools"] == ("web_search", "read_page")
        answer = json.loads(json.dumps(response))
        if kwargs["model"] == "fake/second":
            if calls.count("fake/second") == 1:
                del answer["answers"]["Q1.1"]
            else:
                answer["answers"]["Q5.1"]["probability"] = 70
        ws_dir = _write_ws_forecast(kwargs, answer)
        assert source.rstrip() in (ws_dir / "survey.md").read_text(encoding="utf-8")
        return {"cells": {}, "answer": {"rationale": "ok"}, "evidence": [], "usage": {}, "rc": 0}

    monkeypatch.setattr(harness, "run", scripted)
    monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run", "--condition", "full-web", "--no-summary"])
    with pytest.raises(ValueError, match="second: invalid workspace forecast"):
        run.main()
    out, = (tmp_path / "results").iterdir()
    assert (out / "first.json").exists()
    assert not (out / "ensemble.json").exists()
    monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run", "--resume", str(out), "--no-summary"])
    run.main()
    assert sorted(calls) == ["fake/first", "fake/second", "fake/second"]
    ensemble = json.loads((out / "ensemble.json").read_text())
    assert ensemble["execution_mode"] == "workspace"
    assert len(ensemble["answers"]) == 19
    assert ensemble["answers"]["Q3.5"] == {"probability": 50}
    assert ensemble["answers"]["Q5.1"]["probability"] == 60

    # The dashboard consumes the completed runner output and verifies its median
    # against the model receipts before presenting it.
    from rsi_dashboard.results import load_run
    snapshot = load_run(out, source, parse(source))
    assert snapshot["answers"]["Q5.1"] == {"probability": 60}
    assert len(snapshot["models"]) == 2
    assert all(len(model["rationales"]) == 5 for model in snapshot["models"])
    ensemble["answers"]["Q5.1"]["probability"] = 61
    (out / "ensemble.json").write_text(json.dumps(ensemble))
    with pytest.raises(ValueError, match="ensemble disagrees"):
        load_run(out, source, parse(source))


def test_paired_conditions_freeze_one_panel_and_never_pool_answers(tmp_path, monkeypatch):
    from fri_forecaster.tools import BLOCK_DOMAINS_ENV, BLOCK_ENV
    from rsi_dashboard.results import load_run
    members = [{"key": "one", "model": "fake/first"}]
    day = datetime.now(timezone.utc).date().isoformat()
    monkeypatch.setattr(run.panel, "panel", lambda **kwargs: (members, {"snapshot": day}))
    monkeypatch.setattr(run.keys, "load_keys", lambda: ["EXA_API_KEY"])
    calls = []

    def scripted(**kw):
        calls.append((kw["prompt"], kw["env"]))
        ans = synthetic(parse(run.SOURCE.read_text()))
        ans["answers"]["Q3.2"]["probability"] = 20 if kw["env"][BLOCK_DOMAINS_ENV] else 40
        _write_ws_forecast(kw, ans)
        return {"cells": {}, "answer": {"rationale": "ok"}, "usage": {}, "evidence": [], "rc": 0}

    monkeypatch.setattr(harness, "run", scripted)
    monkeypatch.setattr(sys, "argv", ["run", "--out", str(tmp_path), "--condition", "both"])
    run.main()
    pair, = tmp_path.iterdir()
    source = run.SOURCE.read_text()
    runs = [load_run(pair / name, source, parse(source)) for name in ("full-web", "fri-blocked")]
    assert [r["answers"]["Q3.2"]["probability"] for r in runs] == [40, 20]
    assert [r["web_access"] for r in runs] == ["full-web", "fri-blocked"]
    assert calls[0][0] == calls[1][0]
    from fri_forecaster import prior_forecast
    assert [env for _, env in calls] == [
        {"FORECASTER_SEARCH": "exa", BLOCK_ENV: "", BLOCK_DOMAINS_ENV: "",
         prior_forecast.PATH_ENV: "", prior_forecast.HASH_ENV: ""},
        {"FORECASTER_SEARCH": "exa", BLOCK_ENV: "", BLOCK_DOMAINS_ENV: "forecastingresearch.org",
         prior_forecast.PATH_ENV: "", prior_forecast.HASH_ENV: ""},
    ]
    monkeypatch.setattr(sys, "argv", ["run", "--resume", str(pair)])
    run.main()
    assert len(calls) == 2
    from rsi_dashboard.results import load_runs
    assert len(load_runs(tmp_path, source, parse(source), publication=True)) == 2
    (pair / "fri-blocked" / "ensemble.json").unlink()
    with pytest.raises(ValueError, match="incomplete run"):
        load_runs(tmp_path, source, parse(source), publication=True)


def test_resolved_rsi_question_excluded_from_both_prompt_and_workspace_files():
    from rsi_dashboard.instrument import survey_prompt
    text = run.SOURCE.read_text()
    sections = parse(text)
    excluded = ["Q1.1"]
    prompt = survey_prompt(text, excluded)
    assert "18 forecasting questions in 5 sections" in prompt
    assert "### Q1.1 " not in prompt
    assert "### Q1.2 " in prompt
    files = workspace_mode.build_workspace_files("2026-12-18", text, sections, excluded=excluded)
    spec = json.loads(files[workspace_mode.SURVEY_JSON_FILE])
    template = json.loads(files[workspace_mode.FORECAST_FILE])
    qids = [q["id"] for s in spec["sections"] for q in s["questions"]]
    assert "Q1.1" not in qids and "Q1.2" in qids
    assert "Q1.1" not in template["answers"] and "Q1.2" in template["answers"]


def test_closed_rsi_questions_keep_every_criteria_text_the_open_ones_rely_on():
    from rsi_dashboard.instrument import survey_prompt
    text = run.SOURCE.read_text()
    original = parse(text)
    excluded = ["Q1.1", "Q1.2", "Q1.3", "Q1.4"]
    prompt = survey_prompt(text, excluded)
    by_id = {q["id"]: q for s in original for q in s["questions"]}
    # Open questions name Q1.4, whose criteria name Q1.1 and Q1.3. Nothing names Q1.2.
    for qid in ("Q1.4", "Q1.1", "Q1.3"):
        assert f"Reference criteria for {qid}: {by_id[qid]['resolution']}" in prompt
    assert "Reference criteria for Q1.2" not in prompt
    # Section 1 is no longer asked, and its definitions are still what the rest is written in.
    assert original[0]["intro"] in prompt
    assert "15 forecasting questions in 4 sections" in prompt
    # No closed question is asked: no heading in the survey, no field in the workspace template.
    for qid in excluded:
        assert f"### {qid} " not in prompt
    assert "## 1. " not in prompt
    files = workspace_mode.build_workspace_files("2026-12-18", text, original, excluded=excluded)
    template = json.loads(files[workspace_mode.FORECAST_FILE])
    assert not set(excluded) & set(template["answers"])
    assert "1" not in template["rationales"]
    # A reference pulled in by another reference, with its own section still asked.
    partial = survey_prompt(text, ["Q1.1", "Q1.4"])
    assert f"Reference criteria for Q1.1: {by_id['Q1.1']['resolution']}" in partial
    assert "Reference definitions from section" not in partial and "## 1. " in partial


def test_original_run_publishes_alongside_new_instrument(tmp_path):
    import hashlib
    import re
    from rsi_dashboard.results import load_run

    source = run.SOURCE.read_text()
    original = re.sub(r"### Q3\.5 .*?(?=## 4\.)", "", source, flags=re.S).replace(
        "19 forecasting questions", "18 forecasting questions")
    response = synthetic(parse(original))
    digest = hashlib.sha256(original.encode()).hexdigest()
    meta = {"condition": "baseline", "date": "2026-11-20", "prompt_sha256": digest}
    plan = dict(meta, survey=original, prompt=original, members=[{"model": "test", "key": "one"}])
    run.save(tmp_path / "plan.json", plan)
    run.save(tmp_path / "one.json", dict(model="test", prompt_sha256=digest, response=response))
    run.save(tmp_path / "ensemble.json", dict(meta, models=["test"], answers=response["answers"]))

    published = load_run(tmp_path, source, parse(source))
    assert published["answers"] == response["answers"]
    assert "Q3.5" not in published["answers"]
    run.save(tmp_path / "plan.json", dict(plan, survey=original + "unrecognized revision"))
    with pytest.raises(ValueError, match="unrecognized frozen survey"):
        load_run(tmp_path, source, parse(source))


def test_rsi_uses_rule_b_eci_weighted_mean_by_default(tmp_path, monkeypatch):
    from fri_forecaster import panel as forecaster_panel
    from rsi_dashboard.results import load_run

    source = run.SOURCE.read_text()
    response = synthetic(parse(source))
    # Three models with distinct ECI scores (gap 5.0 and 10.0 -> weights 4/7, 2/7, 1/7).
    ecis = [170.0, 165.0, 160.0]
    ws = forecaster_panel.eci_weights(ecis, half_life=5.0)
    members = [
        {"key": "m1", "model": "anthropic/m1", "label": "M1", "lab": "Anthropic", "eci": ecis[0], "weight": ws[0]},
        {"key": "m2", "model": "openai/m2", "label": "M2", "lab": "OpenAI", "eci": ecis[1], "weight": ws[1]},
        {"key": "m3", "model": "google/m3", "label": "M3", "lab": "Google DeepMind", "eci": ecis[2], "weight": ws[2]},
    ]
    provenance = {
        "set": forecaster_panel.PANEL_SET_RULE_B,
        "rule": forecaster_panel.RULE_LAB,
        "k": 3,
        "snapshot": datetime.now(timezone.utc).date().isoformat(),
        "weighting": {"method": "eci_gap_exp", "half_life": 5.0},
        "members": [{"label": m["label"], "model": m["model"], "eci": m["eci"], "weight": m["weight"]} for m in members],
    }
    seen_panel_kwargs = {}

    def fake_panel(**kwargs):
        seen_panel_kwargs.update(kwargs)
        return members, provenance

    monkeypatch.setattr(run, "PROJECT", tmp_path)
    monkeypatch.setattr(run.panel, "panel", fake_panel)
    monkeypatch.setattr(run.keys, "load_keys", lambda: ["EXA_API_KEY"])
    probs = {"anthropic/m1": 80, "openai/m2": 50, "google/m3": 10}

    def scripted(**kwargs):
        ans = json.loads(json.dumps(response))
        ans["answers"]["Q5.1"]["probability"] = probs[kwargs["model"]]
        _write_ws_forecast(kwargs, ans)
        return {"cells": {}, "answer": {"rationale": "ok"}, "evidence": [], "usage": {}, "rc": 0}

    monkeypatch.setattr(harness, "run", scripted)
    monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run", "--condition", "full-web", "--no-summary"])
    run.main()

    assert seen_panel_kwargs["require_keys"] is True
    assert seen_panel_kwargs["alert_deployment"] == "rsi"
    out, = (tmp_path / "results").iterdir()
    ensemble = json.loads((out / "ensemble.json").read_text())
    expected_q51 = round((80 * 4 + 50 * 2 + 10 * 1) / 7, 4)
    assert ensemble["aggregation"] == "eci_weighted_mean"
    assert ensemble["half_life"] == 5.0
    assert ensemble["answers"]["Q5.1"]["probability"] == expected_q51
    assert expected_q51 != 50  # unweighted median would be 50

    published = load_run(out, source, parse(source))
    assert published["answers"]["Q5.1"]["probability"] == expected_q51
    ensemble["answers"]["Q5.1"]["probability"] = 50
    (out / "ensemble.json").write_text(json.dumps(ensemble))
    with pytest.raises(ValueError, match="ensemble disagrees"):
        load_run(out, source, parse(source))


def _fake_summary_answer():
    return {
        "headline": "Models nudged 2030 fast-year probability up after new agent coding releases.",
        "overview": "Panelists cited incremental gains in autonomous R&D tasks while keeping near-term 2027 estimates modest.",
        "developments": [
            {
                "title": "Coding agent milestones",
                "summary": "New open-ended agent evaluations led two models to raise Q1.1 and Q3.2.",
                "questions": ["Q1.1", "Q3.2", "Q9.9"],
            },
            {
                "title": "Internal lead unchanged",
                "summary": "Models saw no evidence of widening internal lab leads and kept Q4.1 anchored.",
                "questions": ["Q4.1"],
            },
        ],
    }


def test_sees_last_forecast_fails_closed_without_prior_unless_allowed(tmp_path, monkeypatch):
    members = [{"key": "one", "model": "anthropic/m1", "label": "M1"}]
    day = datetime.now(timezone.utc).date().isoformat()
    monkeypatch.setattr(run.panel, "panel", lambda **kwargs: (members, {"snapshot": day}))
    monkeypatch.setattr(run.keys, "load_keys", lambda: ["EXA_API_KEY"])
    monkeypatch.delenv("RSI_RESULTS", raising=False)
    monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run", "--out", str(tmp_path)])
    with pytest.raises(ValueError, match="requires a prior completed run"):
        run.main()
    assert list(tmp_path.iterdir()) == []

    # Explicit bootstrap succeeds with --allow-no-prior (no prior history mounted).
    seen = []

    def scripted(**kw):
        seen.append(kw)
        if kw["research_tools"] == ():
            return {"answer": _fake_summary_answer(), "usage": {"cost_usd": 0.01}, "evidence": []}
        _write_ws_forecast(kw, synthetic(parse(run.SOURCE.read_text())))
        return {"cells": {}, "answer": {"rationale": "ok"}, "usage": {}, "evidence": [], "rc": 0}

    monkeypatch.setattr(harness, "run", scripted)
    monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run", "--out", str(tmp_path), "--allow-no-prior"])
    run.main()
    out, = tmp_path.iterdir()
    plan = json.loads((out / "plan.json").read_text())
    assert plan["web_access"] == "sees-last-forecast"
    assert plan["execution_mode"] == "workspace"
    assert plan["history_scope"] == "none"
    assert "prior_snapshot" not in plan
    assert "prior_history" not in plan
    assert "file:///forecasts/prior-ensemble.json" not in seen[0]["prompt"]
    assert (out / "weekly_summary.json").is_file()


def test_sees_last_forecast_freezes_prior_history_and_generates_weekly_summary(tmp_path, monkeypatch):
    from fri_forecaster.tools import BLOCK_DOMAINS_ENV, BLOCK_ENV
    from rsi_dashboard import summarize
    from rsi_dashboard.results import load_run, load_runs

    source = run.SOURCE.read_text()
    sections = parse(source)
    day = datetime.now(timezone.utc).date().isoformat()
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
        "members": [{"label": m["label"], "model": m["model"], "eci": m["eci"], "weight": m["weight"]} for m in members],
    }
    monkeypatch.setattr(run.panel, "panel", lambda **kwargs: (members, provenance))
    monkeypatch.setattr(run.keys, "load_keys", lambda: ["EXA_API_KEY"])

    # 1) Seed a historical paired run in state_results (simulating existing production data).
    state_results = tmp_path / "state-results"
    state_results.mkdir()

    def paired_scripted(**kw):
        ans = synthetic(sections)
        ans["answers"]["Q3.2"]["probability"] = 20 if kw["env"][BLOCK_DOMAINS_ENV] else 40
        _write_ws_forecast(kw, ans)
        return {"cells": {}, "answer": {"rationale": "ok"}, "usage": {}, "evidence": [], "rc": 0}

    monkeypatch.setattr(harness, "run", paired_scripted)
    monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run", "--out", str(state_results), "--condition", "both"])
    run.main()

    # 2) Run the default sees-last-forecast job writing to an empty attempts dir,
    #    with RSI_RESULTS pointing at state_results (exact production.py pattern).
    attempts_dir = tmp_path / "attempts-job"
    attempts_dir.mkdir()
    monkeypatch.setenv("RSI_RESULTS", str(state_results))

    forecast_calls = []
    summary_calls = []

    def sees_last_scripted(**kw):
        if kw["research_tools"] == ():
            summary_calls.append(kw)
            return {"answer": _fake_summary_answer(), "usage": {"cost_usd": 0.02}, "evidence": []}
        forecast_calls.append(kw)
        ans = synthetic(sections)
        ans["answers"]["Q3.2"]["probability"] = 45 if kw["model"] == "anthropic/m1" else 39
        ans["rationales"]["3"] = f"Updated Q3.2 upward from 30% on new coding agent news ({kw['model']})."
        ws_dir = _write_ws_forecast(kw, ans)
        assert (ws_dir / "prior_history" / "index.json").is_file()
        return {"cells": {}, "answer": {"rationale": "ok"}, "usage": {}, "evidence": [], "rc": 0}

    monkeypatch.setattr(harness, "run", sees_last_scripted)
    monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run", "--out", str(attempts_dir)])
    run.main()

    new_run, = attempts_dir.iterdir()
    assert len(forecast_calls) == 2
    assert len(summary_calls) == 1
    for fc in forecast_calls:
        assert "prior_history/" in fc["prompt"]
        assert fc["env"][BLOCK_ENV] == "" and fc["env"][BLOCK_DOMAINS_ENV] == ""

    # Verify the summary call uses top Rule B model, no research tools, and grounded prompt.
    sc = summary_calls[0]
    assert sc["model"] == "anthropic/m1"
    assert sc["research_tools"] == ()
    assert sc["cells_tool"] is False
    assert sc["system"] == summarize.SUMMARY_SYSTEM
    assert "20% -> 43%" in sc["prompt"]  # prior_history latest arm (fri-blocked=20%) -> weighted mean (45*2 + 39*1)/3 = 43
    assert "Updated Q3.2 upward from 30%" in sc["prompt"]

    # Move completed run into state_results (as production.py does) and validate all runs load.
    dest = state_results / new_run.name
    new_run.rename(dest)
    loaded = load_run(dest, source, sections)
    assert loaded["web_access"] == "sees-last-forecast"
    assert loaded["answers"]["Q3.2"]["probability"] == 43.0
    assert loaded["weekly_summary"]["headline"] == _fake_summary_answer()["headline"]
    assert loaded["weekly_summary"]["model"] == "anthropic/m1"
    assert loaded["weekly_summary"]["model_label"] == "M1"
    assert loaded["weekly_summary"]["prior_date"] == day
    # Unknown question ID Q9.9 filtered out of summary chips cleanly.
    assert loaded["weekly_summary"]["developments"][0]["questions"] == ["Q1.1", "Q3.2"]

    all_runs = load_runs(state_results, source, sections, publication=True)
    assert [r["web_access"] for r in all_runs] == ["full-web", "fri-blocked", "sees-last-forecast"]

    # Tampering with frozen prior history fails closed in load_run.
    (dest / workspace_mode.PRIOR_HISTORY_FILE).write_text("{}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="hash mismatch"):
        load_run(dest, source, sections)


def test_summary_rejects_openrouter_and_degrades_gracefully_in_scheduled_run(tmp_path, monkeypatch):
    from rsi_dashboard import summarize

    source = run.SOURCE.read_text()
    sections = parse(source)
    day = datetime.now(timezone.utc).date().isoformat()
    members = [{"key": "m1", "model": "anthropic/m1", "label": "M1"}]
    monkeypatch.setattr(run.panel, "panel", lambda **kwargs: (members, {"snapshot": day}))
    monkeypatch.setattr(run.keys, "load_keys", lambda: ["EXA_API_KEY"])
    monkeypatch.setenv("DASHBOARD_SCHEDULED_FORECAST", "1")
    monkeypatch.delenv("RSI_RESULTS", raising=False)

    alerts = []
    monkeypatch.setattr(run.alert, "send", lambda *a, **kw: alerts.append((a, kw)) or 1)

    def fail_only_summary(**kw):
        if kw["research_tools"] == ():
            raise RuntimeError("transient summary outage")
        _write_ws_forecast(kw, synthetic(sections))
        return {"cells": {}, "answer": {"rationale": "ok"}, "usage": {}, "evidence": [], "rc": 0}

    monkeypatch.setattr(harness, "run", fail_only_summary)
    monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run", "--out", str(tmp_path), "--allow-no-prior"])
    run.main()

    out, = tmp_path.iterdir()
    assert (out / "ensemble.json").is_file()
    assert not (out / summarize.SUMMARY_FILE).exists()
    assert len(alerts) == 1
    assert alerts[0][0][:2] == ("rsi", "weekly summary failed")
    assert alerts[0][1]["severity"] == "notice"

    # OpenRouter and non-direct-lab overrides are rejected hard.
    with pytest.raises(ValueError, match="OpenRouter"):
        summarize.summarize_run(out, model_override="openrouter/anthropic/claude")
    with pytest.raises(ValueError, match="direct lab API"):
        summarize.summarize_run(out, model_override="deepinfra/meta-llama/Llama-3.3-70B")
    with pytest.raises(ValueError, match="direct lab API"):
        summarize.summarize_run(out, model_override="claude-opus-5-5")

    # Standalone summarize backfills weekly_summary.json cleanly.
    rec = summarize.summarize_run(
        out,
        harness_run=lambda **kw: {"answer": _fake_summary_answer(), "usage": {}, "evidence": []},
    )
    assert rec["headline"] == _fake_summary_answer()["headline"]
    assert (out / summarize.SUMMARY_FILE).is_file()


def test_summarize_run_verifies_prior_snapshot_and_load_run_checks_prompt_prior_agreement(tmp_path):
    import hashlib
    from rsi_dashboard import prior, summarize
    from rsi_dashboard.results import load_run

    source = run.SOURCE.read_text()
    sections = parse(source)
    response = synthetic(sections)

    prior_bytes = b'{"schema":"rsi-prior-ensemble-v1","forecast_date":"2026-11-20","questions":[]}\n'
    prior_sha = hashlib.sha256(prior_bytes).hexdigest()
    (tmp_path / prior.PRIOR_FILE).write_bytes(prior_bytes)
    prior_meta = {"file": prior.PRIOR_FILE, "sha256": prior_sha, "forecast_date": "2026-11-20",
                  "source_run": "prev", "source_conditions": ["full-web"], "questions": 0}

    prompt = prior.build_prompt("2026-11-27", source, has_prior=True)
    digest = hashlib.sha256(prompt.encode()).hexdigest()
    plan = {
        "condition": "baseline",
        "web_access": "sees-last-forecast",
        "blocked_domains": [],
        "prior_snapshot": prior_meta,
        "date": "2026-11-27",
        "survey": source,
        "prompt": prompt,
        "prompt_sha256": digest,
        "members": [{"key": "one", "model": "anthropic/m1", "label": "M1"}],
    }
    run.save(tmp_path / "plan.json", plan)
    run.save(tmp_path / "one.json", {
        "web_access": "sees-last-forecast",
        "blocked_domains": [],
        "prior_snapshot_sha256": prior_sha,
        "model": "anthropic/m1",
        "prompt_sha256": digest,
        "response": response,
    })
    run.save(tmp_path / "ensemble.json", {
        "condition": "baseline",
        "web_access": "sees-last-forecast",
        "blocked_domains": [],
        "prior_snapshot": prior_meta,
        "date": "2026-11-27",
        "prompt_sha256": digest,
        "models": ["anthropic/m1"],
        "answers": response["answers"],
    })

    # Tampered prior snapshot fails closed inside summarize_run too.
    (tmp_path / prior.PRIOR_FILE).write_text('{"tampered": true}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="hash mismatch"):
        summarize.summarize_run(
            tmp_path,
            harness_run=lambda **kw: {"answer": _fake_summary_answer(), "usage": {}, "evidence": []},
        )
    (tmp_path / prior.PRIOR_FILE).write_bytes(prior_bytes)

    # Without excluded_questions, load_run still rejects a prompt missing the prior pointer.
    bad_prompt = prior.build_prompt("2026-11-27", source, has_prior=False)
    bad_digest = hashlib.sha256(bad_prompt.encode()).hexdigest()
    plan["prompt"] = bad_prompt
    plan["prompt_sha256"] = bad_digest
    run.save(tmp_path / "plan.json", plan)
    one = json.loads((tmp_path / "one.json").read_text())
    one["prompt_sha256"] = bad_digest
    run.save(tmp_path / "one.json", one)
    ens = json.loads((tmp_path / "ensemble.json").read_text())
    ens["prompt_sha256"] = bad_digest
    run.save(tmp_path / "ensemble.json", ens)
    with pytest.raises(ValueError, match="frozen prompt disagrees with prior forecast snapshot"):
        load_run(tmp_path, source, sections)


def test_load_run_rejects_mismatched_weekly_summary_and_validates_excluded_prior_prompt(tmp_path):
    import hashlib
    from rsi_dashboard import prior, summarize
    from rsi_dashboard.results import load_run

    source = run.SOURCE.read_text()
    sections = parse(source)
    excluded = ["Q1.1"]
    open_sections = run.selected_sections(sections, excluded)
    response = synthetic(open_sections)

    prior_bytes = b'{"schema":"rsi-prior-ensemble-v1","forecast_date":"2026-11-20","questions":[]}\n'
    prior_sha = hashlib.sha256(prior_bytes).hexdigest()
    (tmp_path / prior.PRIOR_FILE).write_bytes(prior_bytes)
    prior_meta = {"file": prior.PRIOR_FILE, "sha256": prior_sha, "forecast_date": "2026-11-20",
                  "source_run": "prev", "source_conditions": ["full-web"], "questions": 0}

    prompt = prior.build_prompt("2026-11-27", source, excluded, has_prior=True)
    digest = hashlib.sha256(prompt.encode()).hexdigest()
    plan = {
        "condition": "baseline",
        "web_access": "sees-last-forecast",
        "blocked_domains": [],
        "date": "2026-11-27",
        "survey": source,
        "excluded_questions": excluded,
        "prior_snapshot": prior_meta,
        "prompt": prompt,
        "prompt_sha256": digest,
        "members": [{"key": "one", "model": "anthropic/m1", "label": "M1"}],
    }
    run.save(tmp_path / "plan.json", plan)
    run.save(tmp_path / "one.json", {
        "web_access": "sees-last-forecast",
        "blocked_domains": [],
        "prior_snapshot_sha256": prior_sha,
        "model": "anthropic/m1",
        "prompt_sha256": digest,
        "response": response,
    })
    run.save(tmp_path / "ensemble.json", {
        "condition": "baseline",
        "web_access": "sees-last-forecast",
        "blocked_domains": [],
        "prior_snapshot": prior_meta,
        "date": "2026-11-27",
        "prompt_sha256": digest,
        "models": ["anthropic/m1"],
        "answers": response["answers"],
    })
    loaded = load_run(tmp_path, source, sections)
    assert "Q1.1" not in loaded["answers"] and "weekly_summary" not in loaded

    # Corrupt/mismatched summary hash fails closed.
    run.save(tmp_path / summarize.SUMMARY_FILE, {
        "schema": summarize.SUMMARY_SCHEMA,
        "date": "2026-11-27",
        "prior_date": "2026-11-20",
        "model": "anthropic/m1",
        "model_label": "M1",
        "source_prompt_sha256": "wrong",
        **_fake_summary_answer(),
    })
    with pytest.raises(ValueError, match="does not match this run's prompt hash"):
        load_run(tmp_path, source, sections)
