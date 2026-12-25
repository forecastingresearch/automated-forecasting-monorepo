# dashboards/rsi/tests/test_refused_seat.py
"""A panel member whose provider refuses the call gives its seat, for that run,
to its lab's next model (rsi_dashboard.substitution). Every model is a fake."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import pytest

from fri_forecaster import harness, panel as forecaster_panel, workspace as ws_mod
from rsi_dashboard import prior, results, run, summarize
from rsi_dashboard.instrument import parse, synthetic

TOP, NEXT, LAST, OTHER = "anthropic/top", "anthropic/next", "anthropic/last", "openai/other"
PROBABILITY = {TOP: 90, NEXT: 40, LAST: 30, OTHER: 10}
BIO = {"turns": 14, "cost_usd": 1.44, "refusals": 3, "refused": True, "api_error": "declined (fictional)",
       "refusal_details": [{"reply": i, "stop_reason": "refusal", "stop_details_category": "bio"} for i in (12, 13, 14)]}


def model(name, label, eci, rank, **extra):
    return {"key": name.split("/")[1], "model": name, "label": label, "lab": name.split("/")[0], "eci": eci, "rank": rank, **extra}


@pytest.fixture
def forecast(tmp_path, monkeypatch):
    """Run the RSI panel with the named models failing as told. -> (run folder, calls)"""
    day = datetime.now(timezone.utc).date().isoformat()
    ws = forecaster_panel.eci_weights([176.0, 174.0])
    members = [model(TOP, "Top", 176.0, 1, weight=ws[0]), model(OTHER, "Other", 174.0, 2, weight=ws[1])]
    provenance = {"set": "eci_top4_1perlab", "rule": "one_per_lab", "k": 2, "snapshot": day,
                  "weighting": {"method": "eci_gap_exp", "half_life": 5.0},
                  "members": [{k: m[k] for k in ("label", "model", "eci", "weight")} for m in members],
                  "refusal_alternates": {TOP: [model(NEXT, "Next", 171.0, 3), model(LAST, "Last", 168.0, 6)], OTHER: []}}
    monkeypatch.delenv("RSI_RESULTS", raising=False)
    monkeypatch.setattr(run.panel, "panel", lambda **kw: (members, provenance))
    monkeypatch.setattr(run.keys, "load_keys", lambda: ["EXA_API_KEY"])
    sections = parse(run.SOURCE.read_text(encoding="utf-8"))
    out = tmp_path / "out"

    def go(failing, *, resume=None, summary=False):
        calls = []

        def fake(**kw):
            calls.append(kw["model"])
            if kw.get("research_tools") == ():
                return {"answer": {"headline": "h", "overview": "o",
                                   "developments": [{"title": "t", "summary": "s", "questions": []}]}, "usage": {}}
            if kw["model"] in failing:
                return {"cells": {}, "answer": {}, "evidence": [], "rc": 0, "usage": failing[kw["model"]]}
            tools = {t["name"]: t["handler"]["kwargs"] for t in kw["extra_tools"]}
            blank = json.loads((Path(tools["write"]["workspace_dir"]) / "forecast.json").read_text())
            assert blank["answers"]["Q5.1"]["probability"] is None   # nobody else's half-finished forecast
            answer = synthetic(sections)
            answer["answers"]["Q5.1"]["probability"] = PROBABILITY[kw["model"]]
            ws_mod.tool_write({"path": "forecast.json", "content": json.dumps(answer)},
                              workspace_dir=tools["write"]["workspace_dir"], readonly=tools["write"]["readonly"])
            return {"cells": {}, "answer": {"rationale": "ok"}, "evidence": [], "rc": 0, "usage": {"turns": 9}}

        monkeypatch.setattr(harness, "run", fake)
        argv = ["--resume", str(resume)] if resume else ["--out", str(out), "--allow-no-prior"]
        monkeypatch.setattr(sys, "argv", ["rsi_dashboard.run", *argv, *([] if summary else ["--no-summary"])])
        try:
            run.main()
        finally:
            go.folder = next(out.iterdir())
        return go.folder, calls
    return go


def load(folder):
    source = run.SOURCE.read_text(encoding="utf-8")
    return results.load_run(folder, source, parse(source))


def test_the_labs_next_model_answers_and_the_run_says_so(forecast):
    folder, calls = forecast({TOP: BIO}, summary=True)
    assert sorted(calls[:-1]) == [NEXT, TOP, OTHER] and calls[-1] == NEXT   # the summary skips the refused model too
    receipt = json.loads((folder / "top.json").read_text())
    ensemble = json.loads((folder / "ensemble.json").read_text())
    assert receipt["model"] == NEXT
    assert receipt["substitution"]["refusals"] == [{"model": TOP, "replies": 3, "categories": ["bio"]}]
    assert ensemble["substitutions"] == [receipt["substitution"]]
    # Its own ECI sets its weight, and the other seat's rises with it: 171 against 174, not 176 against 174.
    ws = forecaster_panel.eci_weights([171.0, 174.0])
    assert ensemble["models"] == [NEXT, OTHER]
    assert ensemble["weights"] == {NEXT: round(ws[0], 6), OTHER: round(ws[1], 6)}
    assert ensemble["answers"]["Q5.1"]["probability"] == round(40 * ws[0] + 10 * ws[1], 4)

    published = load(folder)
    assert [(m["id"], m["label"]) for m in published["models"]] == [(NEXT, "Next (for Top)"), (OTHER, "Other")]
    assert published["weekly_summary"]["model"] == NEXT
    source = run.SOURCE.read_text(encoding="utf-8")
    assert prior.load_workspace_history(folder.parent, source, parse(source))[-1]["models"][0]["label"] == "Next (for Top)"


def test_a_scheduled_run_sends_a_notice_when_a_seat_changed_hands(forecast, monkeypatch):
    sent = []
    monkeypatch.setattr(run.alert, "send", lambda *a, **kw: sent.append((*a, kw["severity"])))
    monkeypatch.setenv("DASHBOARD_SCHEDULED_FORECAST", "1")
    forecast({TOP: BIO})
    assert sent == [("rsi", "model substituted", "Next for Top (its provider refused it)", "notice")]


def test_the_plan_as_frozen_still_names_the_model_that_was_chosen(forecast):
    folder, _ = forecast({TOP: BIO})
    plan = json.loads((folder / "plan.json").read_text())
    assert [m["model"] for m in plan["members"]] == [TOP, OTHER]


def test_two_refusals_go_to_the_second_alternate(forecast):
    folder, calls = forecast({TOP: BIO, NEXT: BIO})
    receipt = json.loads((folder / "top.json").read_text())
    assert receipt["model"] == LAST and [r["model"] for r in receipt["substitution"]["refusals"]] == [TOP, NEXT]
    assert load(folder)["models"][0]["label"] == "Last (for Top)"


def test_a_lab_with_every_model_refused_fails_the_run(forecast):
    with pytest.raises(ValueError, match="top: provider refused 3 .*; then next: .*; then last: .*category: bio"):
        forecast({TOP: BIO, NEXT: BIO, LAST: BIO})
    assert not (forecast.folder / "ensemble.json").exists()


@pytest.mark.parametrize("usage", [
    {"api_error": "invalid x-api-key"}, {"api_error": "overloaded"}, {},
    {"refusals": 2, "refused": False},   # refused twice, then went on and failed some other way
])
def test_no_other_failure_seats_another_model(forecast, usage):
    with pytest.raises(ValueError, match="top: .*invalid workspace forecast"):
        forecast({TOP: usage})
    assert not (forecast.folder / "top.json").exists() and not (forecast.folder / "ensemble.json").exists()
    folder, calls = forecast({}, resume=forecast.folder)
    assert TOP in calls and not {NEXT, LAST} & set(calls)
    assert "substitutions" not in json.loads((folder / "ensemble.json").read_text())


def test_a_resumed_run_keeps_the_substitute_it_already_has(forecast):
    with pytest.raises(ValueError, match="other: "):
        forecast({TOP: BIO, OTHER: {}})
    folder, calls = forecast({}, resume=forecast.folder)
    assert calls == [OTHER]   # neither the refused model nor its substitute is asked again
    assert load(folder)["models"][0]["id"] == NEXT


@pytest.mark.parametrize("change", [
    lambda r: r.pop("substitution"),                                   # a stand-in that does not say so
    lambda r: r.update(model=OTHER),                                   # another lab's model
    lambda r: r["substitution"]["seated"].update(eci=180.0),           # a better score than the snapshot's
    lambda r: r["substitution"].update(refusals=[]),                   # no refusal behind it
])
def test_a_receipt_no_refusal_explains_is_not_published(forecast, change):
    folder, _ = forecast({TOP: BIO})
    receipt = json.loads((folder / "top.json").read_text())
    change(receipt)
    (folder / "top.json").write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match="mismatched model receipt"):
        load(folder)
