"""Where runs are stored, how they are read, and which ones a publication accepts."""
import json
import subprocess
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from eeai import build, config, runs as R
from eeai.__main__ import main
from eeai.instruments.composed import run as composed_run, spec as M, synthetic as composed_synthetic
from eeai.instruments.direct import questions as S, run as direct_run, synthetic
from eeai.outcomes import past_values

DAY = date(2026, 11, 11)
MEMBERS = [{"key": "m-a", "label": "Model A", "model": "anthropic/m-a", "reasoning": "max"},
           {"key": "m-b", "label": "Model B", "model": "openai/m-b", "reasoning": "xhigh"}]
PANEL = {"k": 2, "members": [{"label": m["label"]} for m in MEMBERS]}


def direct_rows(run_id, members=MEMBERS, panel=PANEL, synthetic_rows=False):
    survey, history = S.load(), past_values.history()
    fake = synthetic.harness_run(survey, history, DAY)
    return [r for m in members for r in direct_run.ask(m, survey, history, DAY, run_id, panel=panel, harness_run=fake,
                                                       synthetic=synthetic_rows)]


def composed_rows(run_id, members=MEMBERS, panel=PANEL):
    """Real-looking rows: made up, but not marked so, as a publication refuses made-up ones."""
    spec = M.load()
    record = composed_synthetic.placeholder_record(spec)
    fake = composed_synthetic.harness_run(spec, record, DAY)
    rows = [r for m in members for r in composed_run.ask(m, spec, record, DAY, run_id, panel=panel, harness_run=fake,
                                                         synthetic=True)]
    return [{k: v for k, v in r.items() if k != "synthetic"} for r in rows]


def as_v3(rows):
    """Rows as instrument v3 gave them: the survey's own GDP question, which today's question set does not ask."""
    out = []
    for r in rows:
        r = dict(r, instrument="eeai-survey-v3", question_id={"gdp_growth": "gdp"}.get(r["question_id"], r["question_id"]))
        if r["call"]:
            asked = r["call"]["question_set"]
            r["call"] = dict(r["call"], question_set=dict(asked, questions=[
                dict(q, id="gdp") if q["id"] == "gdp_growth" else q for q in asked["questions"]]))
        out.append(r)
    return out


def publish(tmp_path):
    build.main(SimpleNamespace(runs=str(tmp_path / "runs"), out=None, json=str(tmp_path / "blob.json"),
                               site=str(tmp_path / "site"), publication=True))
    return json.loads((tmp_path / "blob.json").read_text())


def test_a_new_run_gets_a_folder_named_for_its_instrument(tmp_path):
    run_id, path = R.start(tmp_path, "direct", DAY, synthetic=True)
    assert (run_id, path) == ("2026-11-11T0000Z-direct", tmp_path / "2026-11-11T0000Z-direct" / "answers.jsonl")
    assert not path.parent.exists()                  # made with the first answers, so a failed run leaves nothing
    rows = [{"a": "x\u2028y", "instrument": "v2"}]
    R.append(path, rows)
    assert R.reopen(tmp_path, run_id, ["v3", "v2"]) == (path, rows)
    with pytest.raises(SystemExit, match="Pass the matching --instrument"):
        R.reopen(tmp_path, run_id, ["another"])
    with pytest.raises(SystemExit, match="--resume"):
        R.start(tmp_path, "direct", DAY, synthetic=True)
    assert R.start(tmp_path, "composed", DAY, synthetic=True)[1] != path


def test_older_single_files_and_folders_are_read_together(tmp_path):
    R.append(tmp_path / "2026-11-01T0000Z.jsonl", [{"instrument": "old"}])
    R.append(tmp_path / "2026-12-01T0000Z-direct" / "answers.jsonl", [{"instrument": "new"}])
    assert [run_id for run_id, _ in R.load(tmp_path)] == ["2026-11-01T0000Z", "2026-12-01T0000Z-direct"]
    assert R.load(tmp_path, "old") == [("2026-11-01T0000Z", [{"instrument": "old"}])]
    assert R.reopen(tmp_path, "2026-11-01T0000Z", ["old"])[0] == tmp_path / "2026-11-01T0000Z.jsonl"


def test_a_publication_accepts_a_complete_run_of_an_earlier_question_set(tmp_path):
    rows = as_v3(direct_rows("2026-11-11T0000Z"))
    R.append(tmp_path / "runs" / "2026-11-11T0000Z.jsonl", rows)
    blob = publish(tmp_path)
    assert blob["latest"]["run_id"] == "2026-11-11T0000Z"
    assert next(q for q in blob["questions"] if q["id"] == "tfp")["ensemble"]


@pytest.mark.parametrize("rows", [
    lambda i: direct_rows(i, MEMBERS[:1]),                             # one LLM of a panel of two
    lambda i: as_v3(direct_rows(i))[:-1],                              # one question missing
    lambda i: direct_rows(i, synthetic_rows=True),
    lambda i: direct_rows("another-run"),
    lambda i: direct_rows(i, MEMBERS[:1], {"k": 1, "off_panel": True, "members": PANEL["members"][:1]}),
    lambda i: composed_rows(i, MEMBERS[:1]),
])
def test_a_publication_refuses_an_incomplete_or_made_up_run(rows):
    with pytest.raises(ValueError, match="complete real panel"):
        R.check_publishable("the-run", rows("the-run"))


def test_a_complete_composed_run_is_publishable():
    R.check_publishable("the-run", composed_rows("the-run"))


def test_a_composed_run_without_its_simulation_is_left_out(tmp_path, capsys):
    run_id = "2026-11-11T0000Z-composed"
    R.append(R.answers_path(tmp_path / "runs", run_id), composed_rows(run_id, MEMBERS[:1]))
    R.append(R.answers_path(tmp_path / "runs", "2026-11-11T0000Z-direct"), direct_rows("2026-11-11T0000Z-direct"))
    blob = publish(tmp_path)
    assert f"run {run_id} is left out: it has not been simulated" in capsys.readouterr().out
    assert [r["run_id"] for r in blob["runs"]] == ["2026-11-11T0000Z-direct"]


def test_a_publication_needs_a_run(tmp_path):
    with pytest.raises(ValueError, match="requires a completed run"):
        publish(tmp_path)


def page_data(tmp_path, *run_ids):
    """The page's data from the runs named, under tmp_path/runs. A composed run gets a small real simulation."""
    for run_id in run_ids:
        composed = run_id.endswith("composed")
        path = R.answers_path(tmp_path / "runs", run_id)
        R.append(path, (composed_rows if composed else direct_rows)(run_id))
        if composed:
            pytest.importorskip("numpy")
            from eeai.instruments.composed import simulate
            R.simulation_path(tmp_path / "runs", run_id).write_text(json.dumps(simulate.run(path, worlds=50)))
    blob = publish(tmp_path)
    return blob, {q["id"]: q for q in blob["questions"]}


def test_a_card_with_no_forecast_stays_empty(tmp_path):
    # The panel answered GDP growth directly; the card is the composed instrument's, so it does not show that.
    blob, qs = page_data(tmp_path, "2026-11-11T0000Z-direct")
    assert (qs["gdp_growth"]["basis"], qs["gdp_growth"]["detailed"]) == ("detailed", None)
    assert qs["gdp_growth"]["ensemble"]["2030"]              # the dialog's direct forecast
    assert qs["tfp"]["basis"] is None and qs["tfp"]["ensemble"]


def test_each_instrument_fills_its_own_places(tmp_path):
    blob, qs = page_data(tmp_path, "2026-11-11T0000Z-direct", "2026-11-11T0000Z-composed")
    assert qs["gdp_growth"]["detailed"]["run_id"] == "2026-11-11T0000Z-composed"
    assert [q["id"] for q in blob["questions"] if q["detailed"]] == ["gdp_growth"]
    assert (qs["gdp_growth"]["survey_question"], qs["gdp_growth"]["human_question"]) == ("gdp", None)
    assert (qs["tfp"]["survey_question"], qs["tfp"]["human_question"]) == ("tfp", "tfp")


def test_a_page_can_be_published_with_composed_forecasts_only(tmp_path):
    blob, qs = page_data(tmp_path, "2026-11-11T0000Z-composed")
    assert blob["latest"] is None and qs["gdp_growth"]["detailed"] and not qs["gdp_growth"]["ensemble"]
    assert all(not q["ensemble"] for q in blob["questions"])


def test_one_command_asks_either_instrument(tmp_path, capsys):
    common = ["run", "--synthetic", "--smoke", "--today", DAY.isoformat(), "--out", str(tmp_path)]
    assert main(common) == 0                                     # production's command names no instrument
    assert main([*common, "--instrument", "composed"]) == 0
    assert [run_id for run_id, _ in R.find(tmp_path)] == ["2026-11-11T0000Z-composed", "2026-11-11T0000Z-direct"]
    with pytest.raises(SystemExit):
        main([*common, "--model", "anthropic/claude-sonnet-5-5"])        # only the composed instrument has --model
    assert "--model needs --instrument composed" in capsys.readouterr().err


def test_resume_asks_an_incomplete_model_again_and_replaces_its_rows(tmp_path, monkeypatch, capsys):
    made_up = composed_synthetic.harness_run
    calls = []

    def harness_run(spec, record, today):
        run = made_up(spec, record, today)

        def first_leaves_out_a_row(**kwargs):
            out = run(**kwargs)
            calls.append(1)
            if len(calls) == 1:
                f = Path(kwargs["submit_validator"]["kwargs"]["workspace_dir"]) / "output" / "forecasts.csv"
                f.write_text("".join(f.read_text().splitlines(keepends=True)[:-1]))
            return out
        return first_leaves_out_a_row

    monkeypatch.setattr(composed_synthetic, "harness_run", harness_run)
    monkeypatch.setenv("EEAI_PI_DIR", str(tmp_path / "pi"))
    common = ["run", "--instrument", "composed", "--synthetic", "--smoke", "--today", DAY.isoformat(), "--out", str(tmp_path)]
    assert main(common) == 1
    assert "INCOMPLETE" in capsys.readouterr().out
    run_id = "2026-11-11T0000Z-composed"
    first = R.read(R.answers_path(tmp_path, run_id))
    assert first[0]["call"]["incomplete"] == ["1 of 21231 quantile sets missing"]

    assert main([*common, "--resume", run_id]) == 0
    now = R.read(R.answers_path(tmp_path, run_id))
    assert len(now) == len(first)
    assert now[0]["call"]["incomplete"] == [] and now[0]["call"]["replaces"]["incomplete"] == ["1 of 21231 quantile sets missing"]
    assert R.read(tmp_path / run_id / R.REPLACED) == first
    with pytest.raises(SystemExit, match="already answered in full"):
        main([*common, "--resume", run_id])


def test_the_private_files_are_ignored_by_git():
    for path in (config.COMPOSED_BASELINES, config.COMPOSED_SOURCE / "cps_2025.csv", config.RUNS / "a-run" / "answers.jsonl"):
        done = subprocess.run(["git", "check-ignore", "-q", str(path)], cwd=config.HERE)
        if done.returncode == 128:
            pytest.skip("not a git checkout")
        assert done.returncode == 0, path
