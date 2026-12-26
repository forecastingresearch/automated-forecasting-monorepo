"""A provider refuses one panel model's prompt: the model is averaged over the
prompts it finished, or leaves the whole run and the other three are reweighted
(fri_forecaster.refusals).

A front-page day runs through the real runner (run()) with a fake loop in which
one model's call is refused, on a full four-lab panel from a made-up index. The
baseline alone asks the severity ladders, so refusing it leaves cells unanswered
and drops the model (`dropped`); refusing `independent` leaves none, and keeps it
(`kept`). What is pinned for each: every published surface -- the headline, each
question, the per-prompt lines, the ladders, the tables, the CSVs -- the raw log,
the launch validator, and a run that failed before the rule existed being
finished from what it saved. No model or search is called.
"""
import csv
import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import sys
import types
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

from fri_forecaster import panel as fpanel, refusals
from redlines import conditional, eci, experiments, export, prior_history, prior_shadow, registry, runlog
from redlines.views import capability as capability_view, conditional as conditional_view, databank, graph1, graph2, rationales, timeline

from .test_split_schedule import AIRO, FRONT, HEADLINE, POOLED, REPO, ru

SNAPSHOT = date(2026, 12, 20)
# (label, Epoch name, lab, made-up score); every one is a registry model.
INDEX = [("Opus 5.5", "Claude Opus 5.5", "Anthropic", 175.0), ("GPT-6 Astra", "GPT-6 Astra", "OpenAI", 174.0),
         ("Gemini 3.1 Pro", "Gemini 3.1 Pro", "Google DeepMind", 170.0), ("Grok 4.20", "Grok 4.20", "xAI", 162.0)]
LABELS = [row[0] for row in INDEX]
OPUS, *THREE = LABELS
P = dict(zip(LABELS, (0.9, 0.1, 0.2, 0.4)))      # the refused model's answers would move every pooled number
WEIGHTS = dict(zip(THREE, fpanel.eci_weights([174.0, 170.0, 162.0], half_life=5.0)))
POOLED_PCT = 100 * sum(WEIGHTS[label] * P[label] for label in THREE)
REFUSED = [(OPUS, "none")]                        # leaves the ladders unanswered
PARTIAL = [(OPUS, "independent")]                 # the other four asked everything it did
KEPT = [c for c in POOLED if c != "independent"]
SHIFT = {}                                        # {(label, condition): added to that call's answers}
EVERYONE = dict(zip(LABELS, fpanel.eci_weights([row[3] for row in INDEX], half_life=5.0)))


@pytest.fixture
def index(tmp_path, monkeypatch):
    folder = tmp_path / "eci"
    folder.mkdir()
    for path in (REPO / "data").glob("epoch_capabilities_index_*.csv"):
        shutil.copy(path, folder)                    # the registry reads its models' own scores from these
    with (REPO / "data" / "epoch_capabilities_index_2026-10-01.csv").open(newline="") as fh:
        reader = csv.DictReader(fh)
        rows = {r["Model"]: r for r in reader}
    base = rows["GPT-6 Astra"]
    for row in rows.values():
        row["eci"] = min(float(row["eci"]), 150.0)   # every other model ranks below the four
    for _, name, lab, score in INDEX:
        rows[name] = {**base, "Model": name, "Display name": name, "Organization": lab, "eci": score,
                      "eci_ci_low": score - 3, "eci_ci_high": score + 3}
    with (folder / f"epoch_capabilities_index_{SNAPSHOT}.csv").open("w", newline="") as fh:
        writer = csv.DictWriter(fh, reader.fieldnames)
        writer.writeheader()
        writer.writerows(sorted(rows.values(), key=lambda r: -float(r["eci"])))
    monkeypatch.setenv("FORECASTER_ECI_DIR", str(folder))
    return folder


def stamp():
    """The provenance select_models() writes for this index."""
    day, path = eci.latest()
    assert day == SNAPSHOT
    by_epoch = {m["epoch_name"]: m for m in registry.MODELS}
    roster = fpanel.rule_b_roster(eci.ranked(path), 4, table=registry._panel_rows())
    weights = fpanel.eci_weights([r["eci"] for r, _ in roster], half_life=5.0)
    return {"set": registry.PANEL_SET, "rule": registry.PANEL_RULE, "k": 4, "snapshot": day.isoformat(),
            "weighting": {"method": "eci_gap_exp", "half_life": 5.0},
            "members": [{"label": by_epoch[r["model"]]["label"], "lab": lab, "eci": r["eci"], "rank": r["rank"],
                         "weight": round(w, 6)} for (r, lab), w in zip(roster, weights)]}


def model_id(label):
    return next(m["litellm_id"] for m in registry.MODELS if m["label"] == label)


def refused_result(refused=True):
    return {"rc": 0, "answer": {}, "fatal": "3 replies in a row failed", "usage": {
        "refused": refused, "refusals": 3 if refused else 0,
        "refusal_details": [{"stop_reason": "refusal", "stop_details_category": "bio"}] * (3 if refused else 0)}}


def run_day(results, stopped, day=FRONT, attempts=None, retries=0, folders=None):
    """A scheduled run of the published five. `stopped`: {(label, condition): "refused", "api-error" or
    "recovered" (refused, then answered on the retry)}. -> run()'s exit code."""
    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(day.year, day.month, day.day, 12, tzinfo=tz)

    label_of = {model_id(label): label for label in LABELS}
    attempts = {} if attempts is None else attempts

    def fake(model, prompt, *, files, usage=None, **kw):
        spec = json.loads(files["survey.json"])
        label, condition = label_of[model], spec["variant"]
        n = attempts[label, condition] = attempts.get((label, condition), 0) + 1
        how = stopped.get((label, condition))
        folder = results.parent / "ws" / f"{day}-{label}-{condition}-{n}".replace(" ", "_")
        folder.mkdir(parents=True)
        if how in ("refused", "api-error") or how == "recovered" and n == 1:
            if folders is not None:
                folders.append((model, files["survey.md"]))
            res = refused_result(how != "api-error")
            usage["refusals"] = usage.get("refusals", 0) + res["usage"]["refusals"]
            usage["refusal_details"] = usage.get("refusal_details", []) + res["usage"]["refusal_details"]
            raise refusals.call_failure(res, model=model, reason="submit_forecast not called", usages=[usage])
        (folder / "forecast.json").write_text(json.dumps({
            "rationale": f"{label} {condition}", "key_sources": [],
            "forecasts": [{"question_id": c["question_id"], "horizon": c["horizon"],
                           "probabilities": {k: P[label] + SHIFT.get((label, condition), 0) for k in spec["probability_keys"]}} for c in spec["cells"]],
            **{e["key"]: {f: 150 + i for i, f in enumerate(e["fields"])} for e in spec.get("elicits") or ()}}))
        return {"rationale": f"{label} {condition}", "key_sources": []}, [], str(folder)

    run_id = f"{day.isoformat()}T1200Z"
    args = types.SimpleNamespace(
        out=str(results / "runs" / f"{run_id}.jsonl"), conditional_out=str(results / "conditional_runs_combined.jsonl"),
        smoke=False, dry_run=False, models=None, allow_ungrounded=True, news_snapshot=None, prior_publication=None,
        seed_prior_baseline=False, retries=retries, workers=4, scope=None)
    panel = [(label, model_id(label)) for label in LABELS]
    with patch.dict(os.environ, {"DASHBOARD_RESOLUTIONS_DB": str(results / "resolutions.sqlite")}), \
            patch.object(ru, "datetime", Clock), patch.object(ru, "load_keys", lambda: None), \
            patch.object(ru, "select_models", lambda model_set, a: (panel, stamp())), \
            patch.object(ru, "call_workspace", fake):
        try:
            return ru.run(args, AIRO, [AIRO["conditions"][c] for c in POOLED], ru.COMBINED, True) or 0
        except SystemExit as exc:
            return exc.code


def raw(results, log="conditional_runs_combined", day=FRONT):
    return [json.loads(line) for line in (results / log / f"{day}T1200Z.jsonl").read_text().splitlines()]


def validate(results, day=FRONT):
    out = results / "report.json"
    proc = subprocess.run([sys.executable, str(REPO / "code" / "validate_launch_run.py"), "--results", str(results),
                           "--date", day.isoformat(), "--out", str(out)], capture_output=True, text=True, cwd=REPO)
    assert out.exists(), proc.stdout + proc.stderr
    return proc.returncode, json.loads(out.read_text())


def loader(results):
    return lambda **kw: runlog.load_runlog(runlog=results / "none.jsonl", runs_dir=results / "runs", **kw)


@pytest.fixture
def results(tmp_path, index):
    folder = tmp_path / "results"
    (folder / "runs").mkdir(parents=True)
    return folder


@pytest.fixture
def dropped(results):
    assert run_day(results, dict.fromkeys(REFUSED, "refused")) == 0
    return results


@pytest.fixture
def kept(results, monkeypatch):
    """Opus answers 0.9, 0.8, 0.7 and 0.6 on the four prompts it finished: 0.75."""
    for i, condition in enumerate(KEPT):
        monkeypatch.setitem(SHIFT, (OPUS, condition), -0.1 * i)
    assert run_day(results, dict.fromkeys(PARTIAL, "refused")) == 0
    return results


KEPT_P = {**P, OPUS: 0.75}
KEPT_PCT = 100 * sum(EVERYONE[label] * KEPT_P[label] for label in LABELS)
KEPT_WARNING = {
    "model": "Claude Opus 5.5",
    "refused_prompts": 1,
    "total_prompts": 5,
    "reasons": ["bio"],
    "provider": "Anthropic",
    "refused_calls": ["independent"],
    "refusal_count": 3,
}
DROPPED_TIMELINE_WARNING = {
    "model": "Claude Opus 5.5",
    "refused_prompts": 1,
    "total_prompts": 5,
    "reasons": ["bio"],
    "provider": "Anthropic",
    "refused_calls": ["none"],
    "refusal_count": 3,
}
DROPPED_SINGLE_WARNING = {
    "model": "Claude Opus 5.5",
    "refused_prompts": 1,
    "total_prompts": 1,
    "reasons": ["bio"],
    "provider": "Anthropic",
    "refusal_count": 3,
}


def test_a_kept_model_is_recorded_and_nobody_is_reweighted(kept):
    for log in ("runs", "conditional_runs_combined"):
        rows = raw(kept, log)
        assert {(r["label"], r["condition"]) for r in rows} == {(label, c) for label in LABELS for c in POOLED} - set(PARTIAL)
        (panel,) = {json.dumps(r["panel"], sort_keys=True) for r in rows}
    panel = json.loads(panel)
    assert panel["members"] == stamp()["members"] and "dropped" not in panel
    note = panel["partial"]
    assert (note["label"], note["name"], note["model"], note["refusals"], note["category"]) == (
        OPUS, "Claude Opus 5.5", model_id(OPUS), 3, "bio")
    assert (note["refused_calls"], sorted(note["averaged_calls"])) == (["independent"], sorted(KEPT))


def test_a_kept_models_number_is_the_mean_of_its_finished_prompts(kept):
    load = loader(kept)
    with patch.object(timeline, "load_runlog", load):
        blob = timeline.build()
    assert blob["refusal_warnings"] == [KEPT_WARNING]
    assert "notice" not in blob
    assert {m["label"] for m in blob["models"]} == set(LABELS) and blob["snapshots"][-1]["calls"] == 19
    head = next(q for q in blob["questions"] if q["id"] == HEADLINE)
    opus = next(s for s in head["series"] if s["label"] == OPUS)
    for horizon in ("2035", "2100"):
        assert opus["ps"][horizon] == [pytest.approx(75)]
        assert sorted(opus["draws"][horizon][0]) == pytest.approx([60, 70, 80, 90])
        assert head["median"][horizon] == [pytest.approx(KEPT_PCT, abs=0.01)]
        # The refused prompt: the other three's answers, and no aggregate among four-model ones.
        assert head["variants"]["independent"][horizon] == [None]
        assert set(head["variantModels"]["independent"][horizon][0]) == set(THREE)
        for i, condition in enumerate(KEPT):
            want = 100 * sum(EVERYONE[x] * (P[x] - (0.1 * i if x == OPUS else 0)) for x in LABELS)
            assert head["variants"][condition][horizon] == [pytest.approx(want, abs=0.01)]
    for q in blob["questions"]:
        assert {s["label"] for s in q["series"]} == set(LABELS), q["id"]

    with patch.object(databank, "load_runlog", load):
        rows = [row for row in databank.build()["rows"] if row["kind"] == "bottom-line"]
    headline = 100 * sum(EVERYONE[x] * KEPT_P[x] for x in LABELS)
    assert rows and any(row["median"] == pytest.approx(headline, abs=0.01) for row in rows)
    for view in (databank, graph2, rationales):
        with patch.object(view, "load_runlog", load):
            assert OPUS in json.dumps(view.build()), view.__name__
    rows = conditional.load_conditional(kept / "conditional_runs_combined.jsonl")
    assert {r["condition"] for r in rows if r["label"] == OPUS} == set(KEPT)
    (round_,) = prior_history.rounds_from_rows(load())
    assert OPUS in json.dumps(round_)


def test_the_downloads_carry_a_kept_models_finished_prompts(kept, tmp_path):
    out = tmp_path / "forecasts.csv"
    rows = lambda *a: runlog.iter_runlog(kept / "none.jsonl", kept / "runs")
    with patch.object(export, "iter_runlog", rows), patch.object(export, "conditional_logs", lambda: []):
        export.forecasts_csv(out, kept / "none.jsonl", kept / "conditional_runs_combined.jsonl")
    lines = [r for r in csv.DictReader(out.open()) if r["question_id"] == HEADLINE and r["horizon"] == "2035"]
    assert {r["model"] for r in lines} == set(LABELS)
    assert len([r for r in lines if r["model"] == OPUS]) == 4 and len(lines) == 19


def test_the_validator_accepts_exactly_the_recorded_partial_member(kept):
    code, report = validate(kept)
    assert (code, report["errors"]) == (0, [])
    ran = report["experiments"]["airo"]
    assert (report["models"], ran["pooled_calls"], len(ran["calls"])) == (sorted(LABELS), 19, 19)
    assert ran["probabilities"] == ran["expected_probabilities"]
    assert ran["partial"]["refused_calls"] == ["independent"] and "dropped" not in ran

    path = kept / "conditional_runs_combined" / f"{FRONT}T1200Z.jsonl"
    good = raw(kept)

    def fails(rows):
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return validate(kept)[0] == 1

    def recorded(**change):
        return [dict(r, panel=dict(r["panel"], partial={**r["panel"]["partial"], **change})) for r in good]

    without = lambda label, condition: [r for r in good if (r["label"], r["condition"]) != (label, condition)]
    assert fails(without(OPUS, "recent"))                         # a second missing prompt, not recorded
    assert fails(without("GPT-6 Astra", "independent"))           # another model's missing prompt
    assert fails([{**r, "panel": {k: v for k, v in r["panel"].items() if k != "partial"}} for r in good])
    assert fails(recorded(label="GPT-6 Astra"))
    assert fails(recorded(averaged_calls=KEPT[:-1]))              # a prompt it says nothing about
    assert fails(recorded(refused_calls=["recent"], averaged_calls=[c for c in POOLED if c != "recent"]))
    # The baseline refused, and recorded as kept: the ladders have no answer from it.
    others = [c for c in POOLED if c != "none"]
    assert fails([r for r in recorded(refused_calls=["none"], averaged_calls=others) if (r["label"], r["condition"]) != (OPUS, "none")])
    # Wrong member weights on a partial record must also fail.
    bad_weights = json.loads(json.dumps(good))
    for r in bad_weights:
        r["panel"]["members"][0]["weight"] = 0.25
    assert fails(bad_weights)
    path.write_text("".join(json.dumps(r) + "\n" for r in good))
    assert validate(kept)[0] == 0


def test_a_full_survey_day_keeps_or_drops_by_what_was_left_unanswered(results, tmp_path):
    full = date(2026, 12, 29)
    assert experiments.scope_on(AIRO, AIRO["conditions"]["none"], full) == experiments.FULL
    assert run_day(results, dict.fromkeys(PARTIAL, "refused"), day=full) == 0
    rows = raw(results, day=full)
    assert any(r["scenario"] for r in rows) and rows[0]["panel"]["partial"]["label"] == OPUS
    asked, finished = ru.saved_cells(results / "conditional_runs_combined" / f"{full}T1200Z.jsonl", f"{full}T1200Z", POOLED)
    assert any(cell[0] == "elicited" for cell in asked["none"])
    assert finished[OPUS]["none"] == asked["none"] > asked["independent"]
    load = loader(results)
    with patch.object(graph1, "load_runlog", load):
        assert OPUS in json.dumps(graph1.build())
    combined = results / "conditional_runs_combined.jsonl"
    policy_sources = ((combined, REPO / "data" / "combined_conditions.json", "policy",
                       conditional.protocol_line(conditional.COMBINED_PROTOCOL)),)
    with patch.object(conditional_view, "SOURCES", policy_sources):
        cond_blob = conditional_view.build()
    assert {m["label"] for m in cond_blob["models"]} == set(LABELS) and cond_blob["questions"]
    cap_sources = ((combined, REPO / "data" / "combined_conditions.json", "capability",
                    conditional.protocol_line(conditional.COMBINED_PROTOCOL)),)
    cap_rows = conditional_view.current_forecast_rows(conditional_view.pick_source(cap_sources)["rows"])
    assert {r["label"] for r in cap_rows} == set(LABELS)
    cap_models, cap_ens = capability_view._forecasts(cap_rows, conditional.group_view(json.loads((REPO / "data" / "combined_conditions.json").read_text()), "capability"), dict(registry.model_colors()))
    assert {m["label"] for m in cap_models} == set(LABELS) and cap_ens is not None
    assert validate(results, day=full)[1]["errors"] == []

    # prior_shadow.freeze() on a kept (partial) full-survey run uses all 4 Baseline calls.
    class FutureDate(date):
        @classmethod
        def today(cls):
            return date(2027, 2, 1)

    with patch.object(timeline, "load_runlog", load):
        kept_tl = timeline.build()
    site = tmp_path / "site-kept"
    site.mkdir()
    (site / "index.html").write_text(f"<script>window.__TIMELINE__ = {json.dumps(kept_tl)};</script>")
    with patch.object(prior_shadow, "date", FutureDate):
        frozen_kept = prior_shadow.freeze(site, results, directory=tmp_path / "snaps-kept")
    assert frozen_kept["models"] == 4 and frozen_kept["forecast_date"] == full.isoformat()
    frozen_kept_data = json.loads(Path(frozen_kept["path"]).read_text())
    assert frozen_kept_data["eci_forecast"]["p50"] == pytest.approx(152.0)

    later = date(2027, 1, 26)                                     # the next full-survey day
    assert run_day(results, dict.fromkeys(REFUSED, "refused"), day=later) == 0
    assert raw(results, day=later)[0]["panel"]["dropped"]["label"] == OPUS

    # prior_shadow.freeze() on a dropped full-survey run uses only the 3 remaining Baseline calls.
    with patch.object(timeline, "load_runlog", load):
        dropped_tl = timeline.build()
    site_dropped = tmp_path / "site-dropped"
    site_dropped.mkdir()
    (site_dropped / "index.html").write_text(f"<script>window.__TIMELINE__ = {json.dumps(dropped_tl)};</script>")
    with patch.object(prior_shadow, "date", FutureDate):
        frozen_dropped = prior_shadow.freeze(site_dropped, results, directory=tmp_path / "snaps-dropped")
    assert frozen_dropped["models"] == 3 and frozen_dropped["forecast_date"] == later.isoformat()


def test_the_warning_goes_only_on_the_views_that_show_the_refused_run(results):
    """The policy and capability tabs keep the last full survey while the front page moves on."""
    combined, conditions = results / "conditional_runs_combined.jsonl", "data/combined_conditions.json"
    line = conditional.protocol_line(conditional.COMBINED_PROTOCOL)

    def warnings():
        with patch.object(timeline, "load_runlog", loader(results)), \
                patch.object(conditional_view, "SOURCES", ((combined, REPO / conditions, "policy", line),)), \
                patch.object(capability_view, "latest_conditional", lambda log, *a, **kw: conditional.latest_conditional(combined, *a, **kw)), \
                patch.object(capability_view, "log_exists", lambda log: Path(log).stem == combined.stem):
            blobs = timeline.build(), conditional_view.build(), capability_view.build()
        assert all(blob["instrumentInfo"]["available"] for blob in blobs)
        assert all("notice" not in blob for blob in blobs)
        return [(blob["instrumentInfo"]["runDate"], blob.get("refusal_warnings")) for blob in blobs]

    # A dropped full-survey run affects all three views (1 of 5 on Timeline, 1 of 1 on single-prompt Policy/Capability);
    # a clean front-page day clears Forecasts only.
    full, front = "2026-12-29", "2027-01-01"
    assert run_day(results, dict.fromkeys(REFUSED, "refused"), day=date.fromisoformat(full)) == 0
    assert warnings() == [
        (full, [DROPPED_TIMELINE_WARNING]),
        (full, [DROPPED_SINGLE_WARNING]),
        (full, [DROPPED_SINGLE_WARNING]),
    ]
    assert run_day(results, {}, day=date.fromisoformat(front)) == 0
    assert warnings() == [
        (front, None),
        (full, [DROPPED_SINGLE_WARNING]),
        (full, [DROPPED_SINGLE_WARNING]),
    ]
    # A clean full survey clears Policy levers and Capability; a later front-page refusal marks Forecasts only.
    survey, later = "2027-01-26", "2027-01-29"
    assert run_day(results, {}, day=date.fromisoformat(survey)) == 0
    assert warnings() == [(survey, None)] * 3
    assert run_day(results, dict.fromkeys(PARTIAL, "refused"), day=date.fromisoformat(later)) == 0
    assert warnings() == [(later, [KEPT_WARNING]), (survey, None), (survey, None)]
    # On a split full-survey day, a headline-only refusal does not affect single-prompt Policy/Capability views.
    split_partial = "2027-02-23"
    assert run_day(results, dict.fromkeys(PARTIAL, "refused"), day=date.fromisoformat(split_partial)) == 0
    assert warnings() == [(split_partial, [KEPT_WARNING]), (split_partial, None), (split_partial, None)]
    # When a view does include rows from a refused prompt (e.g. an all-5-prompts full survey), it shows the warning.
    partial_panel = raw(results, day=date.fromisoformat(split_partial))[0]["panel"]
    assert runlog.run_refusal_warnings([{"panel": partial_panel, "condition": "none"},
                                        {"panel": partial_panel, "condition": "independent"}]) == {
        "refusal_warnings": [{**KEPT_WARNING, "total_prompts": 2}],
    }
    assert runlog.run_refusal_warnings([{"panel": partial_panel, "condition": "none"}]) == {}
    assert not hasattr(runlog, "run_notice")


def test_the_raw_log_keeps_every_saved_call_and_records_the_drop(dropped):
    for log in ("runs", "conditional_runs_combined"):
        rows = raw(dropped, log)
        calls = {(r["label"], r["condition"]) for r in rows}
        assert calls == {(label, c) for label in LABELS for c in POOLED} - set(REFUSED)
        (panel,) = {json.dumps(r["panel"], sort_keys=True) for r in rows}
    panel = json.loads(panel)
    assert [m["label"] for m in panel["members"]] == THREE
    assert {m["label"]: m["weight"] for m in panel["members"]} == pytest.approx(WEIGHTS, abs=1e-6)
    assert sum(m["weight"] for m in panel["members"]) == pytest.approx(1, abs=2e-6)
    note = panel["dropped"]
    assert (note["label"], note["name"], note["model"], note["lab"], note["refusals"], note["category"]) == (
        OPUS, "Claude Opus 5.5", model_id(OPUS), "Anthropic", 3, "bio")
    assert note["original_weights"] == {m["label"]: m["weight"] for m in stamp()["members"]}
    assert note["final_weights"] == {m["label"]: m["weight"] for m in panel["members"]}


def test_no_pooled_number_mixes_the_dropped_model_in(dropped):
    load = loader(dropped)
    assert {r["label"] for r in load()} == set(THREE)
    with patch.object(timeline, "load_runlog", load):
        blob = timeline.build()
    assert blob["refusal_warnings"] == [DROPPED_TIMELINE_WARNING]
    assert "notice" not in blob
    assert [m["label"] for m in blob["models"]] == THREE
    head = next(q for q in blob["questions"] if q["id"] == HEADLINE)
    assert set(head["median"]) >= {"2035", "2100"}
    for horizon, values in head["median"].items():
        assert values == [pytest.approx(POOLED_PCT, abs=0.06)], horizon
    for condition in POOLED:                                      # each prompt's own line, and its breakdown
        for horizon, values in head["variants"][condition].items():
            assert values == [pytest.approx(POOLED_PCT, abs=0.06)], (condition, horizon)
            assert set(head["variantModels"][condition][horizon][0]) == set(THREE)
    for q in blob["questions"]:
        assert {s["label"] for s in q["series"]} <= set(THREE), q["id"]
    assert blob["snapshots"][-1]["calls"] == 15

    with patch.object(databank, "load_runlog", load):
        medians = [row["median"] for row in databank.build()["rows"] if row["kind"] == "bottom-line"]
    assert medians and medians == [pytest.approx(POOLED_PCT, abs=0.01)] * len(medians)
    for view in (databank, graph1, graph2, rationales):
        with patch.object(view, "load_runlog", load):
            assert OPUS not in json.dumps(view.build()), view.__name__

    combined = dropped / "conditional_runs_combined.jsonl"
    assert {r["label"] for r in conditional.load_conditional(combined)} == set(THREE)
    assert OPUS in {r["label"] for r in conditional.load_conditional(combined, pooled_only=False)}

    (round_,) = prior_history.rounds_from_rows(load())
    assert OPUS not in json.dumps(round_)


def test_the_downloads_leave_the_dropped_model_out(dropped, tmp_path):
    rows = lambda *a: runlog.iter_runlog(dropped / "none.jsonl", dropped / "runs")
    for write in (export.forecasts_csv, export.rationales_csv, export.debriefs_csv):
        out = tmp_path / f"{write.__name__}.csv"
        with patch.object(export, "iter_runlog", rows), patch.object(export, "conditional_logs", lambda: []):
            write(out, dropped / "none.jsonl", dropped / "conditional_runs_combined.jsonl")
        lines = list(csv.DictReader(out.open()))
        if write is not export.debriefs_csv:
            assert {r["model"] for r in lines} == set(THREE), write.__name__
        if write is export.forecasts_csv:
            assert {"2035", "2100"} <= {r["horizon"] for r in lines}


def test_the_validator_accepts_the_day_and_rejects_a_drop_that_does_not_follow(dropped):
    code, report = validate(dropped)
    assert (code, report["errors"]) == (0, [])
    assert report["models"] == sorted(THREE)
    ran = report["experiments"]["airo"]
    assert (ran["pooled_calls"], len(ran["calls"]), ran["dropped"]["label"]) == (15, 15, OPUS)
    assert ran["dropped_rows"] == sum(r["label"] == OPUS for r in raw(dropped))

    path = dropped / "conditional_runs_combined" / f"{FRONT}T1200Z.jsonl"
    good = path.read_text()
    for change in ({"eci": 190.0}, {"label": "Fable 5"}, {"final_weights": {}}):
        path.write_text("".join(json.dumps(dict(r, panel=dict(r["panel"], dropped={**r["panel"]["dropped"], **change}))) + "\n"
                                for r in raw(dropped)))
        assert validate(dropped)[0] == 1, change
        path.write_text(good)


def test_the_dropped_model_keeps_its_earlier_days(results):
    earlier = date(2026, 12, 18)
    assert run_day(results, {}, day=earlier) == 0
    assert run_day(results, dict.fromkeys(REFUSED, "refused")) == 0
    with patch.object(timeline, "load_runlog", loader(results)):
        head = next(q for q in timeline.build()["questions"] if q["id"] == HEADLINE)
    opus = next(s for s in head["series"] if s["label"] == OPUS)
    assert opus["ps"]["2100"] == [90.0, None]
    everyone = fpanel.eci_weights([row[3] for row in INDEX], half_life=5.0)
    assert head["median"]["2100"] == [pytest.approx(100 * sum(w * p for w, p in zip(everyone, P.values())), abs=0.06),
                                      pytest.approx(POOLED_PCT, abs=0.06)]
    # The next full day clears the warning.
    assert run_day(results, {}, day=date(2026, 12, 25)) == 0
    with patch.object(timeline, "load_runlog", loader(results)):
        tl = timeline.build()
        assert "refusal_warnings" not in tl and "notice" not in tl


def test_a_refused_call_that_recovered_on_its_retry_is_kept(results):
    attempts = {}
    assert run_day(results, dict.fromkeys(REFUSED, "recovered"), retries=2, attempts=attempts) == 0
    assert attempts[REFUSED[0]] == 2
    assert {r["label"] for r in raw(results)} == set(LABELS)
    assert not any(r["panel"].get("dropped") for r in raw(results))


def test_the_retries_are_spent_before_a_model_is_dropped(results):
    attempts = {}
    assert run_day(results, dict.fromkeys(REFUSED, "refused"), retries=2, attempts=attempts) == 0
    assert attempts[REFUSED[0]] == 3
    assert raw(results)[0]["panel"]["dropped"]["refusals"] == 9


@pytest.mark.parametrize("stopped", [
    {(OPUS, "independent"): "api-error"},
    {(OPUS, "independent"): "refused", (OPUS, "recent"): "api-error"},
    {(OPUS, "independent"): "refused", ("GPT-6 Astra", "none"): "api-error"},
    {(OPUS, "independent"): "refused", ("GPT-6 Astra", "none"): "refused"},
    {(OPUS, "independent"): "refused", ("GPT-6 Astra", "recent"): "refused"},      # both could be kept: a person's choice
])
def test_any_other_failure_still_fails_the_day(results, stopped):
    assert run_day(results, stopped) == 1
    assert not any(refusals.outcome(r["panel"]) for r in raw(results))
    assert validate(results)[0] == 1


@pytest.mark.parametrize("condition, record", [("none", "dropped"), ("independent", "partial")])
def test_a_run_that_failed_before_the_rule_is_finished_from_what_it_saved(results, tmp_path, monkeypatch, capsys, condition, record):
    folders = []
    with patch.object(ru, "settle_refused", lambda *a, **kw: False):
        assert run_day(results, {(OPUS, condition): "refused"}, retries=2, folders=folders) == 1
    before = raw(results)
    started = int(dt.datetime(FRONT.year, FRONT.month, FRONT.day, 12, tzinfo=dt.timezone.utc).timestamp())
    pi = tmp_path / "pi"

    def save(ns, model, survey, refused=True):
        folder = pi / f"ws-{model.replace('/', '_')}-{ns}"
        (folder / "workspace").mkdir(parents=True)
        (folder / "workspace" / "survey.md").write_text(survey)
        (folder / "attempt-1").mkdir()
        reply = {"role": "assistant", "stopReason": "error", "errorMessage": "x"}
        if refused:
            reply["rawStopReason"] = "refusal"
        (folder / "attempt-1" / "events.jsonl").write_text(json.dumps({"type": "message_end", "message": reply}) + "\n")
        (folder / "attempt-1" / "fatal.json").write_text(json.dumps({"error": "stopped"}))

    monkeypatch.setenv("REDLINES_PI_DIR", str(pi))
    monkeypatch.setattr(ru, "RUNS_DIR", str(results / "runs"))
    monkeypatch.setattr(ru, "ROOT", str(tmp_path / "root"))
    (tmp_path / "root" / "data").mkdir(parents=True)
    (tmp_path / "root" / "results").symlink_to(results)
    scenarios = AIRO["conditions"]["none"]["scenarios"]
    (tmp_path / "root" / scenarios).write_text((REPO / scenarios).read_text())
    run_id = f"{FRONT}T1200Z"

    assert ru.finish_refused(run_id, AIRO) == 1                  # no saved attempt: nothing is assumed
    model, survey = folders[0]
    assert hashlib.sha256(survey.encode()).hexdigest() not in {r["survey_sha256"] for r in before if r["condition"] != condition}
    save((started - 90000) * 10**9, model, survey, refused=False)      # another day's
    save((started + 900) * 10**9, model, "another prompt", refused=False)
    for i in (60, 120, 180):
        save((started + i) * 10**9, model, survey)
    assert raw(results) == before
    with patch.object(ru, "call_workspace", side_effect=AssertionError("no model may be called")):
        assert ru.finish_refused(run_id, AIRO) == 0
    after = raw(results)
    assert [{k: v for k, v in r.items() if k != "panel"} for r in after] == [
        {k: v for k, v in r.items() if k != "panel"} for r in before]
    assert after[0]["panel"][record]["refusals"] == 3
    assert raw(results, "runs")[0]["panel"] == after[0]["panel"]
    assert validate(results)[0] == 0
    capsys.readouterr()
    assert ru.finish_refused(run_id, AIRO) == 0                  # finished once, finished
    assert "already settled (no change)" in capsys.readouterr().out
    assert raw(results) == after


def test_a_later_attempt_that_failed_otherwise_is_not_a_refusal(tmp_path, monkeypatch):
    from redlines import pi_loop
    monkeypatch.setenv("REDLINES_PI_DIR", str(tmp_path))
    for name in ("ws-lab_m-100", "ws-lab_m-200", "ws-lab_m-2-300", "ws-other_m-400"):
        (tmp_path / name).mkdir()
    assert sorted(p.name for p in pi_loop.call_folders("lab/m")) == ["ws-lab_m-100", "ws-lab_m-200"]
