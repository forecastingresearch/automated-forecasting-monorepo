from datetime import datetime, timezone
import json
import sys

import pytest
from fri_forecaster import baseline, harness

from rsi_dashboard import run
from rsi_dashboard.instrument import parse, synthetic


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
        assert source.rstrip() in kwargs["prompt"]
        assert kwargs["prompt"].endswith(source.rstrip() + "\n\nSubmit your answers using submit_forecast.")
        assert kwargs["min_research"] == 0
        assert kwargs["research_tools"] == ("web_search", "read_page")
        schema = kwargs["tool_parameters"]["submit_forecast"]["properties"]
        assert set(schema["answers"]["required"]) == set(response["answers"])
        assert set(schema["rationales"]["required"]) == set(response["rationales"])
        answer = json.loads(json.dumps(response))
        if kwargs["model"] == "fake/second":
            if calls.count("fake/second") == 1:
                del answer["answers"]["Q1.1"]
            else:
                answer["answers"]["Q5.1"]["probability"] = 70
        return {"answer": answer, "evidence": [], "usage": {}}

    monkeypatch.setattr(harness, "run", scripted)
    monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run"])
    with pytest.raises(ValueError, match="second: invalid submission"):
        run.main()
    out, = (tmp_path / "results").iterdir()
    assert (out / "first.json").exists()
    assert not (out / "ensemble.json").exists()
    monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run", "--resume", str(out)])
    run.main()
    assert sorted(calls) == ["fake/first", "fake/second", "fake/second"]
    ensemble = json.loads((out / "ensemble.json").read_text())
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
        return {"answer": ans, "usage": {}, "evidence": []}

    monkeypatch.setattr(harness, "run", scripted)
    monkeypatch.setattr(sys, "argv", ["run", "--out", str(tmp_path), "--condition", "both"])
    run.main()
    pair, = tmp_path.iterdir()
    source = run.SOURCE.read_text()
    runs = [load_run(pair / name, source, parse(source)) for name in ("full-web", "fri-blocked")]
    assert [r["answers"]["Q3.2"]["probability"] for r in runs] == [40, 20]
    assert [r["web_access"] for r in runs] == ["full-web", "fri-blocked"]
    assert calls[0][0] == calls[1][0]
    assert [env for _, env in calls] == [{"FORECASTER_SEARCH": "exa", BLOCK_ENV: "", BLOCK_DOMAINS_ENV: ""},
                                         {"FORECASTER_SEARCH": "exa", BLOCK_ENV: "", BLOCK_DOMAINS_ENV: "forecastingresearch.org"}]
    monkeypatch.setattr(sys, "argv", ["run", "--resume", str(pair)])
    run.main()
    assert len(calls) == 2
    from rsi_dashboard.results import load_runs
    assert len(load_runs(tmp_path, source, parse(source), publication=True)) == 2
    (pair / "fri-blocked" / "ensemble.json").unlink()
    with pytest.raises(ValueError, match="incomplete run"):
        load_runs(tmp_path, source, parse(source), publication=True)


def test_resolved_rsi_question_excluded_from_both_prompt_and_tools():
    from rsi_dashboard.instrument import selected_sections, survey_prompt
    text = run.SOURCE.read_text()
    excluded = ["Q1.1"]
    prompt = survey_prompt(text, excluded)
    assert "18 forecasting questions in 5 sections" in prompt
    assert "### Q1.1 " not in prompt
    assert "### Q1.2 " in prompt
    selected = selected_sections(parse(text), excluded)
    schema = run.submission_tool(selected)["parameters"]["properties"]["answers"]
    assert "Q1.1" not in schema["properties"] and "Q1.2" in schema["required"]


def test_closed_rsi_questions_keep_every_criteria_text_the_open_ones_rely_on():
    from rsi_dashboard.instrument import selected_sections, survey_prompt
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
    # No closed question is asked: no heading in the prompt, no field in the tool.
    for qid in excluded:
        assert f"### {qid} " not in prompt
    assert "## 1. " not in prompt
    schema = run.submission_tool(selected_sections(original, excluded))["parameters"]["properties"]
    assert not set(excluded) & set(schema["answers"]["properties"])
    assert "1" not in schema["rationales"]["properties"]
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
        return {"answer": ans, "evidence": [], "usage": {}}

    monkeypatch.setattr(harness, "run", scripted)
    monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run"])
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
