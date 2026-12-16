"""The download: one zip beside the page, everything the page is built from.

    README.md        what is in here
    forecasts.csv    one line per number: run, model, question, horizon, scenario, percentile
    rationales.csv   each model's written rationale per question
    ai_progress.csv  the Part 1 answers: scenario probabilities, indicator weights, the two milestones
    questions.json   the questions and scenarios as asked
    human_questions.json  the human survey's questions
    history.csv      the record drawn behind each forecast
    runs/*.jsonl     the run files: every row, with each call's prompt, searches and page reads

Written by `python3 -m eeai build`; the page's "Download data" button serves it.
"""
import json

from . import config, runs as R
from .instruments.direct import questions as S
from dashboard import download
from .instruments.human import human as human_survey

NAME = "eeai-data.zip"
FORECAST_COLUMNS = ["run_id", "run_date", "model", "model_id", "question_id", "question", "unit",
                    "horizon", "scenario", "percentile", "value"]
RATIONALE_COLUMNS = ["run_id", "run_date", "model", "model_id", "question_id", "question", "rationale"]
PROGRESS_COLUMNS = ["run_id", "run_date", "model", "model_id", "item", "field", "value"]

README = """# EEAI (Economic Effects of AI): the data

{note}A panel of frontier AI models takes the Forecasting Research Institute's
Economic Effects of AI survey. Each model answers the whole survey in one call,
searching the web first. The page shows, for each number, the ECI-weighted
ensemble mean across the models of a run (Rule B: top 4 by Epoch ECI, at most
one per lab, H=5 ECI-gap weighting; legacy runs retain the unweighted median).
Instrument: {instrument}. Runs: {runs}.

- forecasts.csv: one line per number a model gave.
  Columns: {forecast_columns}.
  `scenario` is unconditional, slow, moderate or rapid; `percentile` is p50
  (the median), and p10 and p90 where the survey asks for them.
- rationales.csv: each model's written rationale for each question.
- ai_progress.csv: the answers about AI itself: the probability of each
  scenario, the weight on each capability indicator, and two milestones.
- questions.json: the current definitions. The run files retain the original prompts.
- human_questions.json: the questions as the human experts were asked them.
- history.csv: the baseline drawn on the page (series, date, value).
{baseline_description}
- resolutions.json: first outcomes with rule versions and source evidence. When a target has revisions,
  its `revisions` array contains the full source history, including the first release.
- runs/: the run files, one JSON object per line and one line per model and
  question. A call's first line carries the prompt, every search and page
  read, and the token usage.
"""


def _retired(survey):
    """The survey questions an earlier instrument asked the panel and the current one does not
    (gdp, before v4): their rows stay in the download as the runs gave them."""
    current = {q["id"] for q in survey["questions"]}
    return {q["id"]: q for q in human_survey.questions() if q["id"] not in current}


def forecast_lines(survey, runs):
    qs, retired = {q["id"]: q for q in survey["questions"]}, _retired(survey)
    for _, rows in runs:
        for r in rows:
            q = qs.get(r["question_id"])
            if q:
                cells = S.asked(survey, q)
            elif r["question_id"] in retired:
                q = retired[r["question_id"]]
                cells = [(h, s, p) for h, by in r["forecasts"].items() for s, ps in by.items() for p in ps]
            else:
                continue
            for h, s, p in cells:
                v = ((r["forecasts"].get(h) or {}).get(s) or {}).get(p)
                if v is not None:
                    yield [r["run_id"], r["run_date"], r["label"], r["model"], q["id"], q["short"], q["unit"], h, s, p, v]


def rationale_lines(survey, runs):
    qs = {q["id"]: q for q in survey["questions"]} | _retired(survey)
    for _, rows in runs:
        for r in rows:
            if r["question_id"] in qs and r.get("rationale"):
                yield [r["run_id"], r["run_date"], r["label"], r["model"], r["question_id"],
                       qs[r["question_id"]]["short"], r["rationale"]]


def progress_lines(runs):
    for _, rows in runs:
        for r in rows:
            for item, answer in ((r.get("call") or {}).get("part1") or {}).items():
                for field, v in (answer.items() if isinstance(answer, dict) else [("", answer)]):
                    yield [r["run_id"], r["run_date"], r["label"], r["model"], item, field, v]


def bundle(out, survey, runs, runs_dir=None, outcomes=None, history_bytes=None, human=None, vintage=None, baseline=None,
           composed_files=()):
    """Write the zip. -> its member names.
    composed_files: the composed instrument's files (instruments/composed/export.files), written under composed/."""
    synthetic = any(r.get("synthetic") for _, rows in runs for r in rows)
    readme = README.format(
        note="PLACEHOLDER DATA: these numbers are made up to show the layout.\n\n" if synthetic else "",
        instrument=survey["instrument"], runs=", ".join(run_id for run_id, _ in runs),
        forecast_columns=", ".join(FORECAST_COLUMNS),
        baseline_description=("- baseline.json: the source and as-of date of history.csv.\n" if baseline else "").rstrip())
    if human:
        readme += f"\nHuman forecasts are cohort aggregates from the original EEAI survey. Warehouse extract dated {vintage}.\n"
    if composed_files:
        readme += ("\ncomposed/: the composed instrument behind the detailed forecasts (GDP growth built from 22 industries): "
                   "every component each model forecast, the simulation's summaries, and the run file. "
                   "composed/README.md says what is in it.\n")
    return download.bundle(out, [
        ("README.md", readme),
        *([("human_forecasts.csv", human_survey.encode(human))] if human else []),
        ("forecasts.csv", download.csv_text(FORECAST_COLUMNS, forecast_lines(survey, runs))),
        ("rationales.csv", download.csv_text(RATIONALE_COLUMNS, rationale_lines(survey, runs))),
        ("ai_progress.csv", download.csv_text(PROGRESS_COLUMNS, progress_lines(runs))),
        ("questions.json", json.dumps(survey, ensure_ascii=False, indent=1) + "\n"),
        ("human_questions.json", json.dumps(human_survey.document(), ensure_ascii=False, indent=1) + "\n"),
        ("history.csv", config.HISTORY if history_bytes is None else history_bytes),
        *([("baseline.json", json.dumps(baseline, indent=2) + "\n")] if baseline else []),
        *([("resolutions.json", json.dumps([dict(question=q, horizon=h, **value)
            for (q, h, _), value in sorted(outcomes.items())], indent=2))] if outcomes else []),
        *((f"runs/{run_id}.jsonl", R.answers_path(runs_dir or config.RUNS, run_id)) for run_id, _ in runs),
        *((f"composed/{name}", content) for name, content in composed_files),
    ])
