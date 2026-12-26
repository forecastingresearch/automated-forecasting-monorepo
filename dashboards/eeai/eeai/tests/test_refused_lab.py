"""A provider refuses one panel model: it leaves the whole run and the other three are reweighted
(fri_forecaster.refusals), for the direct and the composed instrument alike. No model is called."""
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from eeai import build, runs as R
from eeai.__main__ import main
from eeai.instruments.composed import run as composed_run, synthetic as composed_synthetic
from eeai.instruments.direct import questions as S, run as direct_run, synthetic
from eeai.outcomes import past_values
from fri_forecaster import panel

DAY = date(2026, 11, 11)
LABS = [("m-a", "Model A", "Lab A", "anthropic", 175.0), ("m-b", "Model B", "Lab B", "openai", 174.0),
        ("m-c", "Model C", "Lab C", "gemini", 170.0), ("m-d", "Model D", "Lab D", "xai", 162.0)]
MEMBERS = [{"key": key, "label": label, "model": f"{route}/{key}", "reasoning": "high"} for key, label, _, route, _ in LABS]
PANEL = {"set": panel.PANEL_SET_RULE_B, "rule": panel.RULE_LAB, "k": 4, "snapshot": DAY.isoformat(),
         "weighting": {"method": "eci_gap_exp", "half_life": 5.0},
         "members": [{"label": label, "model": f"{route}/{key}", "epoch_name": f"Full {label}", "lab": lab, "eci": eci,
                      "rank": i + 1, "weight": round(w, 6)}
                     for i, ((key, label, lab, route, eci), w) in enumerate(
                         zip(LABS, panel.eci_weights([row[4] for row in LABS], half_life=5.0)))]}
THREE = ["Model B", "Model C", "Model D"]
WEIGHTS = dict(zip(THREE, panel.eci_weights([174.0, 170.0, 162.0], half_life=5.0)))
NOTICE = ("Full Model A is missing from this update because Lab A's safety filter stopped it. "
          "The other three models were reweighted.")


@pytest.fixture(params=["direct", "composed"])
def eeai(request, tmp_path, monkeypatch):
    """-> ask(stopped, *argv): one `eeai run` of the full panel, on made-up answers. `stopped`:
    {key: "refused", "partial" (refused with part of its answers saved), "nearly" (one value short),
    "nearly-recovered" (one value short, then answered in full on the retry), "whole" (every
    value saved, never submitted), "recovered" or "api-error"}."""
    composed = request.param == "composed"
    fake = composed_synthetic if composed else synthetic
    monkeypatch.setattr(composed_run if composed else direct_run, "select_members", 
                        lambda args: (MEMBERS[:1] if args.smoke else MEMBERS, PANEL))
    monkeypatch.setenv("EEAI_PI_DIR", str(tmp_path / "pi"))
    made_up, calls, stopped = fake.harness_run, [], {}

    def harness_run(*args):
        answer = made_up(*args)

        def run(**kw):
            key = kw["model"].split("/")[-1]
            calls.append(key)
            how = stopped.get(key)
            refused = {"refused": True, "refusals": 3, "refusal_details": [{"stop_details_category": "bio"}] * 3}
            ended = {"rc": 0, "seconds": 0.0, "evidence": [], "cells": {}, "answer": {}, "fatal": "3 replies in a row failed",
                     "delivery": {}, "forced": False, "debrief": None, "trace": None, "workdir": kw["workdir"]}
            if how == "refused" or how == "recovered" and not composed and calls.count(key) == 1:
                return {**ended, "usage": {"turns": 3, "cost_usd": 0.1, **refused}}
            if how == "api-error":
                return {**ended, "usage": {"turns": 3, "cost_usd": 0.1, "api_error": "overloaded"}}
            out = answer(**kw)
            if how == "recovered":
                out["usage"] = {**out["usage"], **refused, "refused": False}     # its last reply was the submission
            if how in ("nearly", "whole") or how == "nearly-recovered" and calls.count(key) == 1:
                f = Path(kw["submit_validator"]["kwargs"]["workspace_dir"])
                if how != "whole" and composed:
                    f = f / "output" / "forecasts.csv"
                    f.write_text("".join(f.read_text().splitlines(keepends=True)[:-1]))
                elif how != "whole":
                    f = f / "forecast.json"
                    data = json.loads(f.read_text())
                    leaf = data["questions"]
                    while isinstance(next(iter(leaf.values())), dict):
                        leaf = next(iter(leaf.values()))
                    leaf.pop(next(k for k, v in leaf.items() if isinstance(v, (int, float))))
                    f.write_text(json.dumps(data))
                return {**ended, "usage": {"turns": 3, "cost_usd": 0.1, **refused}}
            if how == "partial":
                kwargs = kw["submit_validator"]["kwargs"]
                if composed:
                    f = Path(kwargs["workspace_dir"]) / "output" / "forecasts.csv"
                    f.write_text("".join(f.read_text().splitlines(keepends=True)[:-1]))
                else:
                    f = Path(kwargs["workspace_dir"]) / "forecast.json"
                    data = json.loads(f.read_text())
                    data["part1"].pop("scenario_probabilities")
                    f.write_text(json.dumps(data))
                return {**ended, "usage": {"turns": 3, "cost_usd": 0.1, **refused}}
            return out
        return run

    monkeypatch.setattr(fake, "harness_run", harness_run)

    def ask(how, *argv):
        stopped.clear()
        stopped.update(how)
        return main(["run", "--instrument", request.param, "--synthetic", "--today", DAY.isoformat(),
                     "--retries", "1", "--out", str(tmp_path / "runs"), *argv])

    run_id = f"{DAY}T0000Z-{request.param}"
    return SimpleNamespace(ask=ask, calls=calls, composed=composed, run_id=run_id,
                           path=R.answers_path(tmp_path / "runs", run_id), tmp=tmp_path)


def real(rows):
    return [{k: v for k, v in r.items() if k != "synthetic"} for r in rows]


@pytest.mark.parametrize("how", ["refused", "partial", "nearly"])
def test_a_refused_lab_leaves_the_whole_run(eeai, how):
    assert eeai.ask({"m-a": how}) == 0
    rows = R.read(eeai.path)
    assert {r["label"] for r in rows} == set(THREE)
    (stamp,) = {json.dumps(r["panel"], sort_keys=True) for r in rows}
    stamp = json.loads(stamp)
    assert {m["label"]: m["weight"] for m in stamp["members"]} == pytest.approx(WEIGHTS, abs=1e-6)
    assert sum(m["weight"] for m in stamp["members"]) == pytest.approx(1, abs=2e-6)
    dropped = stamp["dropped"]
    assert (dropped["label"], dropped["category"]) == ("Model A", "bio")
    attempts = 1 if eeai.composed else 2   # the direct instrument's one retry is spent first
    assert (eeai.calls.count("m-a"), dropped["refusals"]) == (attempts, 3 * attempts)
    R.check_publishable(eeai.run_id, real(rows))
    tampered = [dict(r, panel=dict(stamp, dropped=dict(dropped, eci=160.0))) for r in real(rows)]
    with pytest.raises(ValueError, match="do not follow"):
        R.check_publishable(eeai.run_id, tampered)
    with pytest.raises(SystemExit, match="complete without Model A"):
        eeai.ask({}, "--resume", eeai.run_id)


def test_a_refused_model_whose_files_hold_every_value_is_kept(eeai):
    if eeai.composed:
        pytest.skip("made-up composed files do not validate, so there is no whole one to keep")
    assert eeai.ask({"m-a": "whole"}) == 0
    rows = R.read(eeai.path)
    assert {r["label"] for r in rows} == {m["label"] for m in MEMBERS} and not any(r["panel"].get("dropped") for r in rows)


def test_a_refused_model_one_value_short_uses_its_retry(eeai):
    if eeai.composed:
        pytest.skip("synthetic composed runs are not retried")
    assert eeai.ask({"m-a": "nearly-recovered"}) == 0
    assert eeai.calls.count("m-a") == 2
    rows = R.read(eeai.path)
    assert {r["label"] for r in rows} == {m["label"] for m in MEMBERS} and not any(r["panel"].get("dropped") for r in rows)
    call = next(r["call"] for r in rows if r["label"] == "Model A" and r["call"])
    assert (call["attempts"], call["values"]) == (2, call["values_asked"])


def test_the_page_pools_the_three_and_says_why(eeai):
    assert eeai.ask({"m-a": "refused"}) == 0
    rows = real(R.read(eeai.path))
    eeai.path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    if eeai.composed:
        pytest.importorskip("numpy")
        from eeai.instruments.composed import simulate
        sim = simulate.run(eeai.path, worlds=50)
        assert sim["weights"] == pytest.approx(WEIGHTS, abs=1e-6)
        R.simulation_path(eeai.tmp / "runs", eeai.run_id).write_text(json.dumps(sim))
    build.main(SimpleNamespace(runs=str(eeai.tmp / "runs"), out=None, json=str(eeai.tmp / "blob.json"),
                               site=str(eeai.tmp / "site"), publication=True))
    text = (eeai.tmp / "blob.json").read_text()
    blob = json.loads(text)
    assert blob["notice"] == NOTICE and NOTICE in (eeai.tmp / "site" / "index.html").read_text()
    assert text.count("Model A") == 1                             # the warning, and no contribution
    if not eeai.composed:
        assert blob["latest"]["models"] == THREE
        q = next(q for q in blob["questions"] if q["ensemble"])
        horizon, scenarios = next(iter(q["ensemble"].items()))
        values = {m["label"]: m["forecasts"][horizon]["unconditional"]["p50"] for m in q["models"]}
        assert scenarios["unconditional"]["p50"] == pytest.approx(
            sum(WEIGHTS[label] * v for label, v in values.items()), abs=0.01)


def test_a_model_that_recovered_is_kept(eeai):
    assert eeai.ask({"m-a": "recovered"}) == 0
    rows = R.read(eeai.path)
    assert len({r["label"] for r in rows}) == 4 and not any(r["panel"].get("dropped") for r in rows)
    assert "notice" not in build.build(S.load(), history=past_values.history(), runs=[] if eeai.composed else [(eeai.run_id, rows)])


@pytest.mark.parametrize("stopped, argv", [
    ({"m-a": "api-error"}, ()),
    ({"m-a": "refused", "m-b": "api-error"}, ()),
    ({"m-a": "refused", "m-b": "refused"}, ()),
    ({"m-a": "refused"}, ("--smoke",)),                            # not the whole panel
])
def test_any_other_failure_still_fails_the_run(eeai, stopped, argv, capsys):
    assert eeai.ask(stopped, *argv) == 1
    assert "not complete" in capsys.readouterr().out
    if not argv:
        rows = R.read(eeai.path)
        assert not any(r["panel"].get("dropped") for r in rows)
        with pytest.raises(ValueError, match="complete real panel"):
            R.check_publishable(eeai.run_id, real(rows))
        # Asked again, and still refused with everyone else in full: now it is dropped.
        assert eeai.ask({"m-a": "refused"}, "--resume", eeai.run_id) == 0
        assert {r["label"] for r in R.read(eeai.path)} == set(THREE)


def test_answers_an_earlier_call_saved_are_set_aside_not_deleted(tmp_path):
    from fri_forecaster import refusals
    path = tmp_path / "a-run" / R.ANSWERS
    rows = [{"label": m["label"], "key": m["key"], "panel": PANEL, "call": None} for m in MEMBERS]
    R.append(path, rows)
    refused = refusals.ProviderRefusal("refused", refusals=3, category="bio")
    assert R.settle(path, PANEL, [("Model A", refused)])
    assert [r["label"] for r in R.read(path)] == THREE
    assert R.read(path.with_name(R.REPLACED)) == rows[:1]
