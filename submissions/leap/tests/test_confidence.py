"""LEAP resolution confidence: the rating prompt, the answers, the lower median, and the file. No calls."""
import itertools
import json
from datetime import date
from types import SimpleNamespace

import pytest

from leap import build, confidence, instrument, run, validate_submission
from leap.__main__ import main as cli

TODAY = date(2026, 11, 13)
PERCENT = {"name": "percent", "display_text": "Percent (%)", "abbreviation": "%", "min": 0, "max": 100}
COUNT = {"name": "count", "display_text": "Count", "abbreviation": None, "min": 0, "max": None}


def question(qid, *, dimensions=(), dates=(), quantiles=("p10", "p50", "p90"), units=PERCENT, scenarios=(),
             question_type="forecast"):
    return {"id": qid, "question_type": question_type, "question": f"What will {qid} be?", "background": "Made up.",
            "resolution_criteria": "Resolves to the published figure.", "units": units,
            "dimensions": list(dimensions), "scenarios": list(scenarios), "resolution_dates": list(dates),
            "quantiles": list(quantiles)}


SMALL = {"benchmark": "LEAP", "question_set": "recSET", "forecast_due_date": "2026-11-16", "questions": [
    question("recA", dimensions=["North", "South"], dates=["2026-11-30", "2027-05-31"]),
    question("recB", dimensions=["Often", "Rarely"], dates=["2026-11-30"], quantiles=[]),
    question("recC", quantiles=[], question_type="probability",
             units={"name": None, "display_text": None, "abbreviation": None, "min": None, "max": None},
             scenarios=[None, {"name": "Rapid progress", "description": "It moves fast.", "attributes": None}]),
]}

# The shape of a wave answered after its due date: ten questions, 29 entries,
# 71 values, more than half the entries at a resolution date already past.
PAST, NEAR, FAR = "2026-11-30", "2027-05-31", "2028-11-30"
RETROSPECTIVE = {"benchmark": "LEAP", "question_set": "recLATE", "forecast_due_date": "2026-11-22", "questions": [
    question("rec01", dimensions=["East", "West"], dates=[PAST]),
    question("rec02", dimensions=["Lower", "Upper"], dates=["2027-01-31", "2027-04-30"], units=COUNT),
    question("rec03", dates=[PAST, NEAR, FAR]),
    question("rec04", dimensions=["a", "b", "c", "d"], dates=[PAST], quantiles=[]),
    question("rec05", dimensions=["a", "b", "c", "d"], dates=[PAST], quantiles=[]),
    question("rec06", dates=[PAST, NEAR, FAR]),
    question("rec07", dimensions=["East", "West"], dates=[PAST]),
    question("rec08", dates=["2027-01-12"], units=COUNT),
    question("rec09", dates=[PAST, NEAR, FAR]),
    question("rec10", dates=["2026-12-31", "2028-12-31", "2031-12-31"], quantiles=["p25", "p50", "p75"], units=COUNT),
]}
MEMBERS = [{"key": f"m-{c}", "label": f"Model {c.upper()}", "model": f"lab/m-{c}", "reasoning": "max"} for c in "abcd"]


def answers(question_set, shift=0.0, drop=()):
    cells = {}
    for number, q in instrument.numbered(question_set).items():
        items = [{"entry": e["entry"], **{k: 10.0 + 10 * j + i + shift for j, k in enumerate(instrument.value_keys(q))}}
                 for i, e in enumerate(instrument.entries(q)) if (number, e["entry"]) not in drop]
        cells[number] = {"question": number, "entries": items, "rationale": f"why {number}, shift {shift:g}"}
    return cells


def run_rows(question_set, members, monkeypatch, tmp_path, drop=()):
    """A finished run: every member answered every entry (member i shifted by i)."""
    monkeypatch.setenv("LEAP_PI_DIR", str(tmp_path / "pi"))
    rows = []
    for i, m in enumerate(members):
        def harness_run(i=i, **kw):
            return {"rc": 0, "cells": answers(question_set, shift=i, drop=drop if i else ()), "answer": {},
                    "usage": {"turns": 3, "cost_usd": 0.5},
                    "evidence": [{"tool": "web_search", "args": {}, "result": {"results": [1]}}]}
        rows += run.ask(m, question_set, TODAY, "run-1", retries=0, harness_run=harness_run)
    return rows


def rating_cells(levels):
    """{entry number: level} as the harness returns cells keyed by `entry`."""
    return {k: {"entry": k, "resolution_confidence": v} for k, v in levels.items()}


class Raters:
    """A made-up harness for `rate`: each model's replies in turn, every call recorded."""

    def __init__(self, replies):
        self.replies = {model: list(cells) for model, cells in replies.items()}
        self.calls = []

    def __call__(self, **kw):
        self.calls.append(kw)
        return {"rc": 0, "cells": self.replies[kw["model"]].pop(0), "usage": {"turns": 2, "cost_usd": 0.25},
                "trace": "trace.jsonl"}


def files(tmp_path, question_set, rows):
    questions, runfile = tmp_path / f"{question_set['question_set']}.json", tmp_path / "runs" / "run-1.jsonl"
    runfile.parent.mkdir(exist_ok=True)
    questions.write_text(json.dumps(question_set))
    runfile.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return str(questions), str(runfile)


def rate_args(questions, runfile, tmp_path, **over):
    return SimpleNamespace(**{"questions": questions, "run": runfile, "out": str(tmp_path / "ratings"), "models": None,
                              "retries": 1, "workers": 1, "allow_ungrounded": False, "dry_run": False, **over})


def build_args(questions, runfile, tmp_path, **over):
    return SimpleNamespace(**{"questions": questions, "run": runfile, "model": "system-v1", "organization": "FRI",
                              "model_organization": "FRI", "out": str(tmp_path / "out"), "allow_partial": False,
                              "ratings": None, **over})


# ── the lower median ─────────────────────────────────────────────────────────

def reference_pool(ratings):
    """The four-member rule as first run: the second lowest of the four."""
    levels = ["low", "medium", "high"]
    return levels[sorted(levels.index(r) for r in ratings)[1]]


def test_four_members_pool_to_the_second_lowest_rating_in_every_case():
    for ratings in itertools.product(confidence.LEVELS, repeat=4):
        assert confidence.lower_median(ratings) == reference_pool(ratings), ratings


@pytest.mark.parametrize("ratings, pooled", [
    (["high", "high", "low", "low"], "low"),            # two against two: the lower
    (["high", "high", "medium", "medium"], "medium"),
    (["medium", "medium", "low", "low"], "low"),
    (["high", "high", "high", "low"], "high"),          # three agree: theirs
    (["low", "low", "low", "high"], "low"),
    (["low", "medium", "high", "high"], "medium"),
    (["low", "low", "medium", "high"], "low"),
    (["low", "medium", "medium", "high"], "medium"),
    (["high", "high", "high", "high"], "high"),
])
def test_ties_among_four_members(ratings, pooled):
    for order in itertools.permutations(ratings):       # the members' order never matters
        assert confidence.lower_median(order) == pooled


@pytest.mark.parametrize("ratings, pooled", [
    (["high"], "high"),
    (["low", "high"], "low"),                           # even: the lower of the middle two
    (["medium", "high"], "medium"),
    (["low", "medium", "high"], "medium"),              # odd: the middle one
    (["low", "high", "high"], "high"),
    (["low", "low", "high"], "low"),
    (["low", "low", "medium", "high", "high"], "medium"),
    (["low", "low", "medium", "medium", "high", "high"], "medium"),
    (["low", "low", "low", "high", "high", "high"], "low"),
])
def test_other_numbers_of_members(ratings, pooled):
    assert confidence.lower_median(ratings) == pooled
    assert confidence.lower_median(reversed(ratings)) == pooled


def test_nothing_to_pool_and_an_unknown_rating_are_errors():
    with pytest.raises(ValueError, match="no ratings"):
        confidence.lower_median([])
    with pytest.raises(ValueError):
        confidence.lower_median(["low", "certain"])


def test_pool_is_per_entry_across_members():
    by_member = {"m-a": {"1": "high", "2": "low"}, "m-b": {"1": "high", "2": "low"},
                 "m-c": {"1": "medium", "2": "high"}, "m-d": {"1": "low", "2": "high"}}
    assert confidence.pool(by_member, ["1", "2"]) == {"1": "medium", "2": "low"}
    with pytest.raises(KeyError):                       # a member without an entry is never skipped
        confidence.pool({"m-a": {"1": "high"}, "m-b": {}}, ["1"])


# ── the instrument ───────────────────────────────────────────────────────────

def test_the_rating_prompt_is_the_instructions_the_question_set_the_pooled_entries_and_the_members_notes():
    forecasts = [{"id": "recA", "dimension": "Nord – é", "scenario": None, "resolution_date": None, "forecast": 12.5},
                 {"id": "recB", "dimension": None, "scenario": None, "resolution_date": "2027-05-31", "forecast": 3.0}]
    notes = {"recA": "I read the poll.", "recB": None}
    prompt = confidence.build_prompt(SMALL, forecasts, notes)
    assert prompt == (confidence.INSTRUCTIONS + json.dumps(SMALL, ensure_ascii=False)
                      + "\nPooled predictions:\n" + json.dumps({"1": forecasts[0], "2": forecasts[1]}, ensure_ascii=False)
                      + "\nYour earlier research and reasoning for this survey:\n" + json.dumps(notes)
                      + "\nUse this research to rate the pooled predictions. Search again only if needed.")
    assert prompt.startswith("Review the final ensemble predictions below using current evidence. "
                             "Assign one resolution_confidence per numbered entry.")
    assert "Keep all forecast values fixed.\n{" in prompt and "Nord – é" in prompt
    for line in ("High means already known or as good as determined.",
                 "Medium means undetermined but current information makes an outcome close to the answer likely.",
                 "Low means the outcome is open and the answer could be substantially off.",
                 "For yes/no questions judge whether the outcome will be on the forecast side of 50%."):
        assert line in prompt


def test_the_answer_tool_takes_one_level_per_numbered_entry():
    ids = ["1", "2", "3"]
    cell = confidence.cell_schema(ids)
    assert cell == {"type": "object",
                    "properties": {"entry": {"type": "string", "enum": ids},
                                   "resolution_confidence": {"type": "string", "enum": ["low", "medium", "high"]}},
                    "required": ["entry", "resolution_confidence"]}
    assert confidence.tool(ids) == {
        "description": "Submit ratings in forecasts.",
        "parameters": {"type": "object", "properties": {"forecasts": {"type": "array", "items": cell}},
                       "required": ["forecasts"]}}


def test_cleaning_keeps_only_exact_levels_and_names_what_is_missing():
    ids = ["1", "2", "3", "4", "5", "6"]
    cells = {"1": {"entry": "1", "resolution_confidence": "high"},
             "2": {"entry": "2", "resolution_confidence": "High"},      # not repaired
             "3": {"entry": "3"},
             "4": {"entry": "4", "resolution_confidence": None},
             "5": {"entry": "5", "resolution_confidence": 2},
             "9": {"entry": "9", "resolution_confidence": "low"}}       # not an entry
    ratings, problems = confidence.clean_ratings(cells, ids)
    assert ratings == {"1": "high"}
    assert [p.split(":")[0] for p in problems] == ["2", "3", "4", "5", "6"] and problems[-1] == "6: missing"
    assert confidence.clean_ratings(None, ["1"]) == ({}, ["1: missing"])
    assert confidence.clean_ratings(rating_cells({k: "low" for k in ids}), ids) == ({k: "low" for k in ids}, [])


def test_one_member_is_asked_with_its_own_rationales_and_the_baseline_tools(monkeypatch, tmp_path):
    rows = run_rows(SMALL, MEMBERS[:2], monkeypatch, tmp_path)
    forecasts, short = build.pool(SMALL, rows)
    assert not short and len(forecasts) == 8
    levels = {str(i): confidence.LEVELS[i % 3] for i in range(1, 9)}
    raters = Raters({"lab/m-b": [rating_cells(levels)]})
    row = confidence.ask(MEMBERS[1], SMALL, forecasts, rows, harness_run=raters)
    call, = raters.calls
    assert call["model"] == "lab/m-b" and call["key_fields"] == ["entry"]
    assert call["allowed_keys"] == [str(i) for i in range(1, 9)]
    assert call["cell_schema"] == confidence.cell_schema(call["allowed_keys"]) and call["cells_tool"]
    assert call["tool_parameters"]["submit_cells"] == call["tool_parameters"]["submit_forecast"]
    assert set(call["research_tools"]) == {"web_search", "read_page"}
    assert '"recA": "why q1, shift 1"' in call["prompt"] and "shift 0" not in call["prompt"]      # its own notes only
    assert call["prompt"] == confidence.build_prompt(SMALL, forecasts, {"recA": "why q1, shift 1",
                                                                      "recB": "why q2, shift 1", "recC": "why q3, shift 1"})
    assert row["ratings"] == levels and row["key"] == "m-b" and row["run_id"] == "run-1"
    assert row["question_set"] == "recSET" and row["pooled_sha256"] == confidence.fingerprint(forecasts)
    assert row["call"]["attempts"] == 1 and row["call"]["cost_usd"] == 0.25


def test_incomplete_ratings_are_asked_again_once_then_fail(monkeypatch, tmp_path):
    rows = run_rows(SMALL, MEMBERS[:2], monkeypatch, tmp_path)
    forecasts, _ = build.pool(SMALL, rows)
    full = {str(i): "medium" for i in range(1, 9)}
    partial = {k: v for k, v in full.items() if k != "4"}
    wrong = dict(full, **{"4": "very high"})
    raters = Raters({"lab/m-a": [rating_cells(partial), rating_cells(full)]})
    row = confidence.ask(MEMBERS[0], SMALL, forecasts, rows, harness_run=raters)
    assert row["ratings"] == full and row["call"]["attempts"] == 2 and row["call"]["cost_usd"] == 0.5
    raters = Raters({"lab/m-a": [rating_cells(partial), rating_cells(wrong), rating_cells(full)]})
    with pytest.raises(RuntimeError, match=r"incomplete confidence ratings after 2 attempt\(s\): 7/8"):
        confidence.ask(MEMBERS[0], SMALL, forecasts, rows, harness_run=raters)
    assert len(raters.calls) == 2                       # never a third call, never a partial row


# ── rate, then build ─────────────────────────────────────────────────────────

def test_rate_then_build_puts_the_lower_median_on_every_entry(monkeypatch, tmp_path, capsys):
    rows = run_rows(SMALL, MEMBERS, monkeypatch, tmp_path)
    questions, runfile = files(tmp_path, SMALL, rows)
    ids = [str(i) for i in range(1, 9)]
    by_model = {"lab/m-a": dict.fromkeys(ids, "high"), "lab/m-b": dict.fromkeys(ids, "high"),
                "lab/m-c": dict.fromkeys(ids, "low"), "lab/m-d": dict.fromkeys(ids, "low")}
    by_model["lab/m-c"]["2"] = "high"                   # entry 2: high high high low
    by_model["lab/m-b"]["3"] = "medium"                 # entry 3: high medium low low
    by_model["lab/m-c"]["4"] = by_model["lab/m-d"]["4"] = "medium"      # entry 4: high high medium medium
    raters = Raters({model: [rating_cells(levels)] for model, levels in by_model.items()})
    assert confidence.main(rate_args(questions, runfile, tmp_path), harness_run=raters) == 0
    assert len(raters.calls) == 4
    ratings = tmp_path / "ratings" / "run-1.ratings.jsonl"
    assert [r["key"] for r in run.load_rows(ratings)] == ["m-a", "m-b", "m-c", "m-d"]
    assert "4 of 4 calls, $1.00" in capsys.readouterr().out

    plain, _ = build.submission(SMALL, rows, organization="FRI", model="system-v1", model_organization="FRI")
    assert build.main(build_args(questions, runfile, tmp_path, ratings=str(ratings))) == 0
    assert "resolution_confidence on every entry; validator: 0 errors, 0 warnings" in capsys.readouterr().out
    written = json.loads((tmp_path / "out/system-v1.recSET.json").read_text())
    assert [e["resolution_confidence"] for e in written["forecasts"]] == [
        "low", "high", "low", "medium", "low", "low", "low", "low"]
    assert all(e["rationale"] is None and list(e)[-2:] == ["resolution_confidence", "rationale"]
               for e in written["forecasts"])
    stripped = [{k: v for k, v in e.items() if k not in ("resolution_confidence", "rationale")}
                for e in written["forecasts"]]
    assert stripped == plain["forecasts"]               # no forecast value moved
    assert validate_submission.validate(written, SMALL) == ([], [])
    assert confidence.check(written["forecasts"]) == []


def test_build_without_ratings_writes_what_it_always_did(monkeypatch, tmp_path, capsys):
    rows = run_rows(SMALL, MEMBERS[:2], monkeypatch, tmp_path)
    questions, runfile = files(tmp_path, SMALL, rows)
    old_args = SimpleNamespace(questions=questions, run=runfile, model="system-v1", organization="FRI",
                               model_organization="FRI", out=str(tmp_path / "out"), allow_partial=False)
    assert build.main(old_args) == 0                    # a caller that has never heard of --ratings
    assert "resolution_confidence" not in capsys.readouterr().out
    text = (tmp_path / "out/system-v1.recSET.json").read_text()
    written = json.loads(text)
    assert written["forecasts"][0] == {"id": "recA", "dimension": "North", "scenario": None,
                                       "resolution_date": "2026-11-30", "p10": 10.5, "p50": 20.5, "p90": 30.5}
    assert all(set(e) <= {"id", "dimension", "scenario", "resolution_date", "p10", "p50", "p90", "forecast"}
               for e in written["forecasts"])
    built, short = build.submission(SMALL, rows, organization="FRI", model="system-v1", model_organization="FRI")
    assert not short and text == json.dumps(built, indent=1, ensure_ascii=False) + "\n"
    assert cli(["build", questions, runfile, "--model", "system-v2", "--out", str(tmp_path / "out")]) == 0
    assert json.loads((tmp_path / "out/system-v2.recSET.json").read_text())["forecasts"] == written["forecasts"]


def test_rate_asks_only_the_members_it_lacks(monkeypatch, tmp_path, capsys):
    rows = run_rows(SMALL, MEMBERS, monkeypatch, tmp_path)
    questions, runfile = files(tmp_path, SMALL, rows)
    good = rating_cells({str(i): "medium" for i in range(1, 9)})
    bad = rating_cells({"1": "medium"})
    raters = Raters({"lab/m-a": [good], "lab/m-b": [bad, bad], "lab/m-c": [good], "lab/m-d": [good]})
    assert confidence.main(rate_args(questions, runfile, tmp_path), harness_run=raters) == 1
    out = capsys.readouterr().out
    assert "FAILED Model B" in out and "3 of 4 calls" in out
    ratings = tmp_path / "ratings" / "run-1.ratings.jsonl"
    assert sorted(r["key"] for r in run.load_rows(ratings)) == ["m-a", "m-c", "m-d"]
    with pytest.raises(SystemExit, match="no ratings from m-b"):       # three of four is not the system's rating
        build.main(build_args(questions, runfile, tmp_path, ratings=str(ratings)))
    assert not (tmp_path / "out").exists()

    again = Raters({"lab/m-b": [good]})                 # anyone else asked would raise KeyError
    assert confidence.main(rate_args(questions, runfile, tmp_path), harness_run=again) == 0
    assert [c["model"] for c in again.calls] == ["lab/m-b"]
    assert len(run.load_rows(ratings)) == 4
    assert confidence.main(rate_args(questions, runfile, tmp_path), harness_run=Raters({})) == 0
    assert "every selected member has already rated" in capsys.readouterr().out
    assert build.main(build_args(questions, runfile, tmp_path, ratings=str(ratings))) == 0


def test_rate_takes_its_members_from_the_run_and_can_be_narrowed(monkeypatch, tmp_path):
    rows = run_rows(SMALL, MEMBERS, monkeypatch, tmp_path)
    questions, runfile = files(tmp_path, SMALL, rows)
    assert [m["model"] for m in confidence.members_of(rows)] == ["lab/m-a", "lab/m-b", "lab/m-c", "lab/m-d"]
    good = rating_cells({str(i): "low" for i in range(1, 9)})
    raters = Raters({"lab/m-c": [good], "lab/m-a": [good]})
    assert confidence.main(rate_args(questions, runfile, tmp_path, models="Model C, m-a"), harness_run=raters) == 0
    assert sorted(c["model"] for c in raters.calls) == ["lab/m-a", "lab/m-c"]
    with pytest.raises(SystemExit, match="not in the run: m-z"):
        confidence.main(rate_args(questions, runfile, tmp_path, models="m-z"), harness_run=Raters({}))


def test_dry_run_prints_the_prompt_and_makes_no_call(monkeypatch, tmp_path, capsys):
    rows = run_rows(SMALL, MEMBERS[:2], monkeypatch, tmp_path)
    questions, runfile = files(tmp_path, SMALL, rows)
    never = lambda **kw: pytest.fail("unexpected call")
    assert confidence.main(rate_args(questions, runfile, tmp_path, dry_run=True), harness_run=never) == 0
    out = capsys.readouterr().out
    assert out.startswith("Review the final ensemble predictions") and '"recA": "why q1, shift 0"' in out
    assert not (tmp_path / "ratings").exists()


def test_a_run_short_of_an_entry_is_not_rated(monkeypatch, tmp_path):
    rows = run_rows(SMALL, MEMBERS[:2], monkeypatch, tmp_path, drop={("q2", "e2")})
    questions, runfile = files(tmp_path, SMALL, rows)
    with pytest.raises(SystemExit, match="1 entries lack a member"):
        confidence.main(rate_args(questions, runfile, tmp_path), harness_run=lambda **kw: pytest.fail("unexpected call"))
    assert not (tmp_path / "ratings").exists()


def test_ratings_of_other_pooled_predictions_are_refused(monkeypatch, tmp_path):
    rows = run_rows(SMALL, MEMBERS[:2], monkeypatch, tmp_path)
    questions, runfile = files(tmp_path, SMALL, rows)
    good = rating_cells({str(i): "high" for i in range(1, 9)})
    raters = Raters({"lab/m-a": [good], "lab/m-b": [good]})
    assert confidence.main(rate_args(questions, runfile, tmp_path), harness_run=raters) == 0
    ratings = str(tmp_path / "ratings" / "run-1.ratings.jsonl")
    moved = [dict(r, values={k: {kk: vv + 1 for kk, vv in v.items()} for k, v in r["values"].items()})
             if r["key"] == "m-a" and r["question_id"] == "recA" else r for r in rows]
    questions, runfile = files(tmp_path, SMALL, moved)  # the same run file, one member's values changed
    with pytest.raises(SystemExit, match="other pooled predictions"):
        build.main(build_args(questions, runfile, tmp_path, ratings=ratings))
    with pytest.raises(SystemExit, match="rates other pooled predictions"):
        confidence.main(rate_args(questions, runfile, tmp_path), harness_run=lambda **kw: pytest.fail("unexpected call"))
    assert not (tmp_path / "out").exists()


def test_build_refuses_ratings_from_outside_the_run_or_with_a_hole(monkeypatch, tmp_path):
    rows = run_rows(SMALL, MEMBERS[:2], monkeypatch, tmp_path)
    forecasts, _ = build.pool(SMALL, rows)
    def rating(key, levels):
        return {"question_set": "recSET", "key": key, "ratings": levels, "pooled_sha256": confidence.fingerprint(forecasts)}
    full = {str(i): "high" for i in range(1, 9)}
    kw = dict(organization="FRI", model="system-v1", model_organization="FRI")
    with pytest.raises(SystemExit, match="ratings from m-x, not in the run"):
        build.submission(SMALL, rows, rating_rows=[rating("m-a", full), rating("m-b", full), rating("m-x", full)], **kw)
    hole = {k: v for k, v in full.items() if k != "8"}
    with pytest.raises(SystemExit, match="ratings from m-b are incomplete"):
        build.submission(SMALL, rows, rating_rows=[rating("m-a", full), rating("m-b", hole)], **kw)
    odd = dict(full, **{"8": "certain"})
    with pytest.raises(SystemExit, match="ratings from m-b are incomplete"):
        build.submission(SMALL, rows, rating_rows=[rating("m-a", full), rating("m-b", odd)], **kw)
    other_wave = dict(rating("m-a", full), question_set="recOTHER")
    with pytest.raises(SystemExit, match="no ratings from m-a"):       # another wave's rows do not count
        build.submission(SMALL, rows, rating_rows=[other_wave, rating("m-b", full)], **kw)
    built, short = build.submission(SMALL, rows, rating_rows=[rating("m-b", full), rating("m-a", dict(full, **{"8": "low"}))], **kw)
    assert not short and [e["resolution_confidence"] for e in built["forecasts"]] == ["high"] * 7 + ["low"]


def test_check_wants_a_level_on_every_entry_or_on_none():
    entry = {"id": "recA", "dimension": None, "scenario": None, "resolution_date": None, "forecast": 1.0}
    assert confidence.check([entry, entry]) == []
    assert confidence.check([dict(entry, resolution_confidence=level) for level in confidence.LEVELS]) == []
    assert confidence.check([dict(entry, resolution_confidence="high"), entry]) == ["forecasts[1]: no resolution_confidence"]
    for bad in (None, "High", "certain", 2):
        problems = confidence.check([dict(entry, resolution_confidence=bad)])
        assert len(problems) == 1 and "is not one of low, medium, high" in problems[0]


# ── a wave answered after its dates ──────────────────────────────────────────

def test_a_retrospective_wave_is_asked_rated_and_built_whole(monkeypatch, tmp_path):
    """Past due and resolution dates are not a resolution: nothing is left out
    of the run, and every entry of the file gets a rating."""
    from fri_forecaster.eligibility import is_resolved
    assert not any(is_resolved(q) for q in RETROSPECTIVE["questions"])
    assert sum(len(instrument.entries(q)) for q in RETROSPECTIVE["questions"]) == 29
    assert instrument.n_values(RETROSPECTIVE) == 71
    rows = run_rows(RETROSPECTIVE, MEMBERS, monkeypatch, tmp_path)
    questions, runfile = files(tmp_path, RETROSPECTIVE, rows)
    forecasts, short = build.pool(RETROSPECTIVE, rows)
    assert not short and len(forecasts) == 29
    ids = [str(i) for i in range(1, 30)]

    def levels(member):                                 # past dates known to all; the rest split two against two
        return {k: "high" if e["resolution_date"] == PAST else ("medium" if member < 2 else "low")
                for k, e in zip(ids, forecasts)}
    raters = Raters({m["model"]: [rating_cells(levels(i))] for i, m in enumerate(MEMBERS)})
    assert confidence.main(rate_args(questions, runfile, tmp_path, workers=4), harness_run=raters) == 0
    assert all(c["allowed_keys"] == ids and '"forecast_due_date": "2026-11-22"' in c["prompt"] for c in raters.calls)
    ratings = str(tmp_path / "ratings" / "run-1.ratings.jsonl")
    assert cli(["build", questions, runfile, "--model", "system-v1", "--out", str(tmp_path / "out"),
                "--ratings", ratings]) == 0
    written = json.loads((tmp_path / "out/system-v1.recLATE.json").read_text())
    assert len(written["forecasts"]) == 29
    assert [e["resolution_confidence"] for e in written["forecasts"]] == [
        "high" if e["resolution_date"] == PAST else "low" for e in written["forecasts"]]
    assert sum(e["resolution_confidence"] == "high" for e in written["forecasts"]) == 15
    assert validate_submission.validate(written, RETROSPECTIVE) == ([], [])


def test_the_command_line_has_rate_and_build_takes_ratings(tmp_path, capsys):
    with pytest.raises(SystemExit):
        cli(["rate", "--help"])
    out = capsys.readouterr().out
    assert "--dry-run" in out and "--models" in out and "--retries" in out
    with pytest.raises(SystemExit):
        cli(["build", "--help"])
    assert "--ratings" in capsys.readouterr().out
