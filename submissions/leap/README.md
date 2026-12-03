# LEAP: the panel answers a survey wave

LEAP is FRI's monthly panel on AI questions. Each wave arrives as one JSON
question set and goes back as one JSON file per forecasting system. A question
asks for a number at every combination of its dimensions, scenarios and
resolution dates (an *entry*), as percentiles or as one point forecast.

The system submitted is the standing panel under the Baseline condition: the top
four models by Epoch's index (`fri_forecaster.panel`), each asked the whole
question set once with web search (`fri_forecaster.baseline`), pooled by an
equal-weight mean per value. The same Baseline ensemble is used for ForecastBench's Chorus comparison.
Match the search backend when using a registered ForecastBench name for a LEAP run.

```
leap/
  instrument.py            the question set as one prompt, the answer tools, the cleaning
  run.py                   ask the panel: one call per member -> <out>/<stamp>.jsonl
  confidence.py            each member rates the pooled entries; the ratings, pooled
  build.py                 pool the members, write and check the submission file
  validate_submission.py   the organisers' validator, as sent with every question set
tests/                     a made-up model and question set; no calls
```

## A wave

Run from this directory, or anywhere once installed (`pip install -e .`). The
question set and everything a run writes stay outside the repository.

```sh
python -m leap prompt QUESTIONS.json                          # what a model is asked; free
python -m leap run    QUESTIONS.json --out WAVE/runs          # PAID: four model calls with search
python -m leap run    QUESTIONS.json --out WAVE/runs --resume RUN_ID   # only the members it lacks
python -m leap build  QUESTIONS.json WAVE/runs/RUN_ID.jsonl --model NAME --out WAVE
```

When the wave asks for `resolution_confidence`, rate between `run` and `build`:

```sh
python -m leap rate   QUESTIONS.json WAVE/runs/RUN_ID.jsonl --out WAVE/ratings --dry-run   # what a member is asked; free
python -m leap rate   QUESTIONS.json WAVE/runs/RUN_ID.jsonl --out WAVE/ratings             # PAID: one call per member
python -m leap build  QUESTIONS.json WAVE/runs/RUN_ID.jsonl --model NAME --out WAVE \
                      --ratings WAVE/ratings/RUN_ID.ratings.jsonl
```

`build` writes `WAVE/<model>.<question_set>.json` and prints the validator's
verdict. That file is the submission; it is sent by hand.

- Keys come from the installation's one keys file (`fri_forecaster.keys`). The
  panel is chosen from AIRO's Epoch snapshots; `LEAP_ECI_DIR` names another
  directory of snapshots and automatic model rows.
- A model answers by entry number (`e1`, `e2`, ...), so the dimension and
  scenario names in the file are the question set's own strings.
- An entry is kept whole or not at all: a value that is missing, not a number,
  outside the unit's range, or percentiles that decrease drop the entry. It is
  never repaired. A member short of values is asked again once.
- Every member must have every entry. A partial ensemble is a different system,
  so `build` refuses one unless told `--allow-partial`.
- A panel member that cannot be run fails the run; no other model stands in.

## Resolution confidence

An entry may carry `resolution_confidence`: `low`, `medium` or `high`, how sure
the system is that the entry will match the question's eventual resolution
(`high`: already known or as good as determined; `medium`: undetermined, but
likely to land close to the answer; `low`: open, and the answer could be
substantially off). `build` writes it only when given `--ratings`; without it
the file is what it always was.

- `rate` asks the members of the run file, not the panel of the day: the same
  models that made the forecasts rate them. Each is shown the question set, the
  pooled entries (numbered `1`, `2`, ... across the file) and its own rationales
  from the run, with search, and rates every entry. No forecast value changes.
- A member's ratings are kept whole or not at all: an entry unrated, or rated
  anything else, and the member is asked again once, then fails the step.
- The system's rating is the lower median of the members' ratings on
  `low < medium < high`: with four members, the second lowest. Two against two
  takes the lower rating.
- Ratings go to `<out>/RUN_ID.ratings.jsonl`, a row per member as each call
  lands. Running `rate` again asks only the members it lacks.
- Ratings belong to the pooled predictions they were given for. `rate` refuses
  a run in which a member lacks an entry, and `build --ratings` refuses ratings
  that are not from every member of the run, or that were given for other
  pooled values (a run file changed since).
- A rated entry also carries `rationale: null`: the entry schema of a wave that
  asks for the rating requires the key, and an ensemble has no one rationale.
- The organisers' validator (`validate_submission.py`, kept as sent) does not
  look at `resolution_confidence`; `build --ratings` checks it itself.

## A wave whose dates have passed

`run` leaves out only questions the question set itself marks resolved
(`resolved: true` or `status: "resolved"`). A due date or a resolution date in
the past is not a resolution, so a wave answered after its `forecast_due_date`
is asked in full, entries with past resolution dates included, and the models
may find the outcome by search. That is what a rating of `high` is for. Such a
file is a retrospective run: say so when sending it, and do not compare it with
forecasts made before the dates as if the two had the same information.
`--today` on `run` only sets the date the prompt states; it does not hide
later evidence from search.

A finished wave needs nothing kept here: the code is the same for the next one.
