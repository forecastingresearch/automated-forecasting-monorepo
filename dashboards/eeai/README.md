# EEAI: the Economic Effects of AI dashboard

EEAI forecasts the economic effects of AI. It asks a standing panel of AI
models, sets their forecasts beside those of human experts, and draws both on
one page. v0.2, December 2026.

## How it fits together

An **instrument** is a set of questions and the answers to it. There are three:

| Instrument | Who answers | What it asks |
|---|---|---|
| `direct` | the AI panel | the outcomes themselves, such as GDP growth in 2030 |
| `composed` | the AI panel | the parts of the economy, from which the outcomes are computed |
| `human` | experts and superforecasters | FRI's survey, "Economic Effects of AI" |

Each instrument has its own questions, its own AI scenarios and its own code.
They share two things:

- **Runs** (`eeai/runs.py`). A run is one instrument asked of the panel once.
  Each run has a folder, `eeai/results/runs/<time>-<instrument>/`, with the
  answers in `answers.jsonl`. A composed run also gets `simulation.json`.
  Runs from before December 2026 are single files, `<time>.jsonl`, and are
  still read.
- **The page** (`eeai/slots.py`, `eeai/build.py`). The page has a fixed place
  for each forecast. `slots.py` says which instrument fills each place. When
  that forecast does not exist, the card says "No model forecast yet" and
  still draws the past values.

Today the composed instrument fills the GDP growth card. The direct instrument
fills the other 14.

**To add a human survey,** add a folder under `instruments/human/surveys/` with its
`questions.json` and `answers.csv`. `human.load(survey=...)` reads it. The page
draws one survey, `human.SURVEY`.

## What is in this directory

The whole dashboard. Outside it EEAI uses only the harness
(`packages/forecaster`: the panel, the Baseline condition, the agent loop,
search) and AIRO's Epoch snapshots (`dashboards/airo/data/`).

```
eeai/
  __main__.py          the commands
  runs.py              where runs are stored, how they are read, when one is complete
  slots.py             which instrument fills each place on the page
  build.py             the runs -> the page
  export.py            the download (eeai-data.zip)
  make_questions.py    the survey documents -> the two questions.json files and history.csv
  instruments/
    direct/            questions.json; the prompt, the answer tools, the run, the panel's ensemble
    composed/          components.json; the workspace, the run, the simulation, the detailed forecast;
                       data/ (the 2025 values, not tracked)
    human/             surveys/2025-10/ (questions.json, answers.csv); warehouse/ (the queries)
  outcomes/
    history.csv        the past values the survey charted
    past_values.py     past values from FRED, for the charts and the prompts
    resolve.py         what happened, from FRED
    manual_resolutions.py   what happened, entered by a person
  data/source/         FRI's survey documents (not tracked)
  web/                 the page's source: chunks, manifest, img/; fonts/ (licensed, not tracked)
  tests/               pytest eeai/tests
  results/             the runs and outcomes (not tracked)
  site/                the built site (not tracked)
```

Run every command from this directory (`dashboards/eeai`).

## The direct instrument

The survey's questions, in one call per model (`python3 -m eeai prompt` prints
it), each also asked at nearer dates that FRI added (instrument
`eeai-survey-v4`; v4 asks GDP growth by year, v3 adds the resolution rules and pins the baseline, v2 added the near dates, and v1 was the survey's own dates only, and its rows continue):

- **AI progress.** The probability of each of the survey's three scenarios for
  AI capability at the end of 2030 (slow, moderate, rapid), the relative
  importance of the five capability indicators, and two milestone probabilities
  (a household robot; reliability).
- **Economic outcomes.** 15 questions about the US economy at the beginning of
  2027, 2028 and 2029 (added) and of 2030 and 2050 (the survey's)
  (GDP, labor and total factor productivity, participation, unemployment, youth
  unemployment, three job-category shares, wealth inequality, labor share,
  median household income, life satisfaction, AI-assisted work hours, AI
  electricity use). Each is asked unconditionally and under each scenario; the
  five the survey tags "uncertainty" also ask the 10th and 90th percentiles,
  unconditionally and under rapid. 464 numbers, and a rationale per question.
  A near date is the survey's 2030 wording with
  its years moved back, so a five-year growth window stays five years and
  every forecast is a later point on the charted series. Once a date has
  passed, the panel is no longer asked about it and its last forecast stands.
- **GDP growth, by year.** One question is FRI's own, in place of the
  survey's. The survey asks for GDP growth annualized over five years
  (2025–2030 and 2045–2050) only to spare the experts' time. The panel is
  asked for growth in each year from 2026 to 2030, then the average annual
  growth over 2031–35, 2036–40, 2041–45 and 2046–50, with the 10th and 90th
  percentiles under every condition (`gdp_growth`). The composed instrument
  uses the same years and definition, so its forecast and the direct one
  compare exactly. It resolves on the year's BEA
  growth rate (`annual_growth`); its record is the annual series, which
  `python3 -m eeai refresh` reads whole from FRED, and a real run refuses to
  start without it.

Wording, definitions and resolution sources are the survey's, verbatim
(`eeai/make_questions.py` writes them to `instruments/direct/questions.json`).
Where a human respondent saw a chart, the model gets the series
(`outcomes/history.csv`). The survey's own questions are in the human
instrument's `questions.json`: its wording and its two dates, 156 numbers. The
human forecasts on the page answer those. Each panel question names its survey
question (`survey_question`) and says whether it is that question as worded
(`as_surveyed`). Only then are the human forecasts drawn beside the panel's.

Not asked, by decision: Part 2 (short-term forecasts) and Part 4 (policies),
whose dates have passed or are weeks away; the items that measure the respondent
(the knowledge quiz, the worldview items, policy support, the cognitive tasks);
and the occupation ranking, whose occupation subsets are in a sheet outside the
survey.

## How it is asked

The Baseline condition on the shared panel, both from `packages/forecaster`:

- `fri_forecaster.panel`: the four highest-ECI models we can run, one seat per
  model family, from the newest Epoch snapshot under the repository's `data/`
  (`EEAI_ECI_DIR` names another directory).
- `fri_forecaster.baseline`: no system prompt, web search and page reading
  offered (Exa by default) and never required, reasoning at the top level, no debrief.
  This is AIRO's published `none` condition.
- The models cannot search or read FRI's own pages (`forecastingresearch.org`
  and its subdomains, and FRI's Substack): the human panel's answers to this
  survey are published there, and the first smoke call read them. The list is
  `eeai.config.BLOCKED_URLS`; each call records it. A snippet on someone
  else's page can still quote FRI.

```bash
python3 -m eeai prompt                        # the prompt, the tools, the panel; calls nothing
python3 -m eeai run --smoke                   # PAID: the top model only
python3 -m eeai run                           # PAID: the panel -> eeai/results/runs/<time>-direct/
python3 -m eeai run --resume RUN_ID           # PAID: the models that run does not have yet
python3 -m eeai build                         # the runs -> eeai/site/
python3 -m eeai run --synthetic --out DIR     # made-up answers, to look at the page
python3 -m eeai build --runs DIR --site DIR
```

If one model's provider refuses it and every other model has answered in full, the
run drops it and reweights the others (`fri_forecaster.refusals`; the rule is in
`packages/forecaster/README.md`). Every row then records the reweighted panel and
who left it, and the page says so. This covers both instruments, each settled on its
own run. Each asks a model once, so a refused model is kept only if its saved files
already hold every value asked; one that stopped part way is dropped.

A run using the default search backend requires `EXA_API_KEY`. Keys are read as the harness
reads them (`fri_forecaster/keys.py`).

## The page

`python3 -m eeai build` writes `eeai/site/`: `index.html` (assembled from
`eeai/web/` by the dashboard kit, `packages/dashboard`), `eeai-data.zip`, and the logo and fonts the
page links to. The folder is self-contained; any static web server can serve
it. The panel's number is the ECI-weighted mean across models of each value
(the median, for runs made before ECI weighting). The page
draws what is asked: points at each date, joined to the latest data by
straight lines. A recorded outcome appears alongside the forecast. The table
shows the signed error for unconditional forecasts and for the realized AI
scenario once FRI records its end-of-2030 decision.

The headline charts for real GDP growth, labor force participation, and the wealth share of the top 10% share a Current/History toggle. The remaining indicators have their own toggle. Current
shows forecasts by target year. History tracks one target across forecast
runs and shows the outcome once available. The horizon and AI progress
controls apply across both chart areas. A fresh visit opens on the long-term view with 2050 selected and forecasts conditional on AI progress. Near-term covers the five calendar
years after the latest run. Long-term shows the original 2030 and 2050
targets, and the five-year averages between them for GDP growth. History includes a year selector within the chosen window.
The page address preserves these choices (for example,
`#split=1&term=long&horizon=2030&history=hero`).

Hover a target year to compare the available model and human forecasts on one
axis. Each tooltip row gives the forecast date. Human forecasts use the
October 2025–February 2026 fieldwork period reported in the
[study methods](https://forecastingresearch.org/research/economic-effects-of-ai).
In the conditional view, hovering a scenario line reveals its elicited 80%
interval where available. Open any forecast card for all forecast tables, the question definition and rationales.

**Detailed forecasts.** Real GDP growth is the first forecast the page builds
up from parts instead of asking for it directly: each model forecasts every
industry's real output and prices, and the composed instrument (below) computes
GDP growth from them. Its card carries a "Detailed forecast" tag and draws the
built-up forecast. Its dialog has five views, and a sixth once an outcome is in:

- **How it's built:** each industry's growth or contribution to GDP growth as
  bars, with each model's reasoning for the industry chosen, and a diagram of
  the computation.
- **Forecasts:** every date and condition, for the panel and each model.
- **Direct forecast:** the panel's answer to the question asked directly,
  beside the built-up one, with the models' rationales.
- **Human forecasts:** the built-up forecast restated for the survey's
  five-year question, beside the experts' answers.
- **Scenarios:** the three AI scenarios in full, and each model's probabilities.
- **Outcomes:** once a date's outcome is recorded, the outcome beside the
  detailed forecast.

The data come from `instruments/composed/forecasts.py`, from the latest composed
run that has been simulated. Until there is one, the card says "No model
forecast yet" and draws the past values. The direct forecast is still in the
dialog.

Motion is small and optional: the modal fades in and out, the control just
used presses in, and the forecasts (not the record or the axes) fade in when a
control redraws a chart. A reader who asks for reduced motion gets none.

One control switches every chart between the unconditional forecast and the
forecasts conditional on AI progress (the three scenarios, with no
unconditional line). `eeai-data.zip` (`eeai/export.py`) holds the forecasts, rationales and AI progress answers as CSV,
the questions, the history and the run files. The page's "Download data"
buttons serve it.

**Deploying v0.2.** A standard deploy keeps the published page data and
replaces only the page code. The v0.2 page code reads fields that older page
data lacks, so deploy v0.2 the first time with `mode=publish-data`, which
builds the page data again from the runs. The GDP growth card's past values
appear after the next daily refresh (15:15 UTC), which reads them from FRED.

## The composed instrument

The direct instrument asks for an outcome. This one asks for the parts of the
economy and computes the outcome from them. Its stored label is
`eeai-model-v0`, from when it was called the economy model. The design is FRI's
note "Initial economy model for the dashboard" (13 and 18 November 2026). The
panel forecasts the components of an accounting model of the US economy, and
every top-line outcome is computed from them:

- **Components.** 22 industries and 22 occupation groups. By industry: real
  value added, its price, labor productivity, hours per worker, capital input,
  the labor share. The occupation mix (484 cells). By occupation: unemployment,
  median earnings, and four automation components. Population, the
  no-occupation unemployed, the earnings deciles, the ECI and the PCE price
  index. Five direct forecasts as cross-checks. That is 760 components, asked
  for 3 scenarios and 9 years (2026 to 2030, 2035, 2040, 2045, 2050) as five
  quantiles each, plus 711 baselines for 2025: 21,231 quantile sets per model,
  and the scenario probabilities.
- **Definition.** `components.json` is written by hand and compact (one template
  per kind of component); `spec.py` expands it. The scenarios are in it too. They
  are the survey's today, and can change without touching another instrument. A
  new scenario there reaches the prompt, the checks and the simulation. The page
  itself still draws three, with fixed colours.
- **One call per model, in a workspace.** `workspace.py`
  runs each model through `fri_forecaster.workspace.run`. The model works in a
  folder of files:
  - `README.md`: the task, the scenarios, the conventions and the file formats.
  - `spec/components.json`: the expanded definition.
  - `data/baselines.csv`: the 2025 record.
  - `validate.py`: checks the output's format, completeness, bounds, quantile
    order and share sums, and rejects boilerplate rationales.
  - `output/`: the model writes `forecasts.csv`, `rationales.json` and
    `scenario_probabilities.json` here.

  The first four files are read-only. The model has `web_search` and
  `read_page`, file tools that cannot leave the folder, and `run_python`.
  `run_python` runs in a sandbox with no network and no API keys (`bwrap`; it
  refuses to run without one). `submit_forecast` is refused until the output
  passes `validate.py`. A call whose output still fails is asked once more to
  fix it. The call gets 200 turns (`config.COMPOSED_MAX_TURNS`) and no time
  limit; each `run_python` stops after 180 seconds. Everything else is the
  Baseline condition. `validate.py` is copied into the folder as it is, so it
  imports nothing from `eeai`. The
  identities and the simulation are never in the folder, so their
  cross-checks stay an independent check of the model's answers.
  Each model's folder is `$EEAI_PI_DIR/<run id>/<model key>/workspace`, or
  `DIR/<model key>` with `--workspace-dir DIR`.
- **Incomplete models.** A model is incomplete when it still lacks values or
  scenario probabilities, or `validate.py` still finds problems. The run
  says INCOMPLETE and exits 1. `run --resume RUN_ID` asks it again in the
  same folder: it keeps its files but not its earlier conversation. Its new
  rows replace the old ones, which move to `answers.replaced.jsonl`.
- **Simulation.** `simulate.py`: each quantile set is fitted with a
  five-term metalog (Keelin 2016) on a log or log-odds scale, falling back to
  straight lines in normal scores where the metalog is not increasing; 10,000
  independent worlds per scenario and model; the identities
  (`identities.py`); the unconditional forecast mixes a model's
  scenarios by its probabilities. The ensemble's percentile is the
  ECI-weighted mean of the models' own percentiles, the rule the direct
  instrument uses; its scenario probabilities are weighted the same way.
  Growth is the annual rate: year on year to 2030, then the average
  annual rate since the previous date shown.
- **On the page.** For now, only GDP growth shows these results, as the
  detailed forecast on its card (see "The page"). The simulation summarizes
  each outcome as its 5th, 10th, 25th, 50th, 75th, 90th and 95th percentiles,
  so the card's 80% ranges mean what the survey's do. The run's files are
  under `composed/` in `eeai-data.zip`. A publication refuses a run that is
  synthetic, incomplete or from outside the panel.

```bash
python3 -m eeai prompt --instrument composed           # the prompt, the workspace's files and its README.md
python3 -m eeai composed-baselines --template          # data/source/published_2025.csv, to fill in
python3 -m eeai composed-baselines                     # CPS extract + published figures -> data/baselines.csv
python3 -m eeai run --instrument composed --synthetic --out DIR    # made-up answers
python3 -m eeai run --instrument composed --smoke      # PAID: the top model only
python3 -m eeai run --instrument composed --model PROVIDER/ID --workspace-dir DIR   # PAID: a test of one model; keeps its files
python3 -m eeai run --instrument composed --resume RUN_ID   # PAID: the models the run lacks, or that are incomplete
python3 -m eeai simulate RUN_ID                        # -> the run's simulation.json (needs: pip install -e '.[composed]')
python3 -m eeai build                                  # the page, with GDP growth's detailed forecast
```

**The 2025 record, by hand.** Download an IPUMS CPS extract (cps.ipums.org)
of the eleven 2025 basic monthly samples (there is no October 2025 survey;
the federal government shutdown stopped its collection), as CSV, with YEAR, MONTH, WTFINL,
AGE, EMPSTAT, CLASSWKR, IND, OCC and AHRSWORKT, to
`instruments/composed/data/source/cps_2025.csv` (not tracked). Fill in
`published_2025.csv` beside it from BEA and BLS, then run `composed-baselines`. A
real run refuses to start without `data/baselines.csv`; synthetic runs
use a made-up placeholder economy.

> **Handle `baselines.csv` with care.** 552 of its values are totals
> tabulated from IPUMS CPS. IPUMS's terms ban redistributing its data without
> permission but do not say whether totals count; IPUMS forum answers say they
> may be published if cited. Until IPUMS (ipums@umn.edu) confirms it, the file
> is not tracked in git and is left out of the public download
> `eeai-data.zip`; each installation builds its own copy. The models read
> it in their workspace, not in the prompt. Their 2025 answers restate many
> of its values, and the download keeps those answers in each run file. Any
> publication must cite IPUMS CPS (https://cps.ipums.org/cps/citation.shtml).

**Still open.**

- The whole panel has not answered it yet. Single models have, in tests
  (December 2026). A publication refuses those runs.
- The checks of the 2025 identities against official totals pass on the
  placeholder economy only.
- The CPS extract gives more employment than BLS publishes: 164.4 million
  against 163.5 million on average in 2025, and 0.5 to 1.3 million more in
  every month. Participation comes out at 62.8% against 62.4%. The cause is
  not yet known; the extract's weights are the first suspect.
- The code ranges in `make_baselines.py` match the Census code lists: the
  industry ranges match the NAICS codes of the 2022 industry list, and the
  occupation ranges match the SOC major groups of the 2018 occupation list.
  "Not specified manufacturing" (3990) goes to durable goods.
- One test run with Sonnet 5.5 cost $12.29 and took 126 turns and 50 minutes.
  All 21,231 quantile sets passed. Most of the panel's models have not been
  tried yet.
- No scoring yet.

## Economic data and resolution

Run these commands from `dashboards/eeai`. The API client reads `FRED_API_KEY`
from the environment or the private forecaster keys file, or a raw key from the
file named by `FRED_API_KEY_FILE`.

```bash
python3 -m eeai replay unemployment 2024 --as-of 2024-02-01
python3 -m eeai replay unemployment 2024 --as-of 2024-02-02
python3 -m eeai replay gdp 2025 --as-of 2025-01-30
python3 -m eeai refresh
python3 -m eeai build
```

Replay inspects the source without storing a decision. The first two examples
should return pending and 3.7%. GDP should round to 2.39%. Refresh retrieves
baseline observations at today's vintage, compares the last original chart
point with the refreshed value, and atomically writes a dated CSV under
`EEAI_RESULTS/baselines`. Original points before the overlap stay as published
in the survey. New runs retain the history they used in their call record.
The page and download share the same baseline snapshot.

Each question selects a dashboard-local resolver and carries its own versioned rule.
The FRED resolver records the earliest vintage covering every input and each
subsequent vintage that changes the computed value. GDP and TFP compound five annual
rates. Labor productivity uses five nonoverlapping Q4 year-over-year rates,
the quarterly convention that best reproduces the original chart. The three
labor-market rates use January. Employment shares combine the specified January
payroll counts and divide by the January labor force. Labor share scales the
Q1 index to the survey's Q1 2023 percentage. Income uses the chart's income
year and converts each real observation to 2023 dollars using the same vintage's
2023 nominal-to-real ratio. Sources with rounding may introduce small differences.

`resolve` runs just the outcome check. Versioned observations and their evidence live in
`EEAI_RESULTS/resolutions.sqlite`; the build includes them in the page and
`resolutions.json` in the download. Forecasts made before rules were recorded
use version 1. When changing a rule, increment its version and retain its
original definition under the question's `previous_rules["1"]`.

The timeline retains the first-release comparison. The outcomes table also
shows the latest revised value, its date and its signed error. Use
`python3 -m eeai replay gdp 2025 --as-of 2026-11-19 --history` to inspect all
distinct vintages without recording them. The page pins `outcome_snapshot_id`;
the ZIP includes the same observations. New forecast rows pin the hash of the
baseline supplied to the model and retain its values in the call record.

Wealth inequality, life satisfaction, AI-assisted hours, AI electricity, and
the end-of-2030 scenario accept a sourced decision under the survey criteria.
Place reviewed releases in `EEAI_RESULTS/reviewed/*.json` for the scheduled resolver,
or use `python3 -m eeai decide FILE.json` to import a decision explicitly. The JSON fields are `question`,
`horizon` (a year string), `version`, `value`, `period`, `vintage` (ISO source
publication date), `source`, `reviewer`, and `rationale`. Cite the source table
or panel decision and explain how it meets the question wording. For the
scenario, use question `ai_scenario`, horizon `2030`, and a survey scenario ID.
A correction also takes `correction_reason` and the prior stored record as
`previous` (the download row without its question and horizon keys). Concurrent
changes reject a stale correction. To correct a revised release, supply that
specific entry from `revisions` as `previous`. Use distinct `revision_id` values
for separate reviewed releases on the same date. Corrections use the explicit
`decide` command and retain the prior evidence.

The schedule in `packages/ops/jobs.json` requests a daily 15:15 UTC economic
refresh and verified site rebuild (`eeai-economic-data`), followed on Thursdays
by the weekly 16:00 UTC workspace-mode forecast run (`eeai-weekly`). The
refresh job is the automatic ingestion and resolution trigger for EEAI. Each question's rule controls evidence selection
within that job. The forecast runner reads the last completed local baseline
and makes no FRED requests. The refresh uses existing forecast runs and
makes no model calls. If an upstream resolution check fails, the dated
baseline stays at its last completed version. Frozen decisions are retained
as evidence. Production activation follows the shared deployment
guide and requires FRED access from the scheduled runtime. See the
[EEAI operator pilot](../../packages/ops/DASHBOARDS.md#eeai-operator-pilot)
for scheduler diagnostics, verified refresh and recovery.

New builds report the as-of date of the dated FRED file used for the
baseline. This is the source vintage cutoff for the refresh. The survey seed
has no as-of date. The page data and the ZIP's `baseline.json` describe the
same `history.csv` bytes. A frontend-only deploy keeps the previously
published data block and ZIP, so a legacy publication without baseline
provenance displays an unavailable date. The download card links to the
live site's `release.json`.

## Open

- **Beyond the survey.** The design mock-ups also show a quarterly GDP path, 12
  sector forecasts, AI adoption and macro demand scenarios, and attributed
  forecast updates. None is in the survey; each would be a new instrument
  version, and a new series.
- The AI electricity question points to an embedded document the survey's
  respondents could open and the models cannot.

## Human survey forecasts

Economic charts show two survey medians at each horizon and scenario that
humans answered. The bold filled dot shows superforecasters with their
survey weights. The hollow ring shows the full human panel, including
superforecasters, with one vote per eligible respondent. Both use the lower
median at an exact half-weight tie. All marks share the target year’s x-coordinate. Hovering anywhere along that
year shows the model and human estimates together, including respondent counts. The run-history chart gives the original survey
its own labeled position. Forecast details include counts and elicited ranges.
The AI progress probability table uses the same two panels and their respective
weighted and equal-weight means.

The build reads `instruments/human/surveys/2025-10/answers.csv`. The page and the download
use the same rounded values and respondent counts. Git retains the history
of this summary. Building a release needs no warehouse access or runtime
survey import.

To refresh the summary, run the two queries under `instruments/human/warehouse/` against
the EEAI warehouse. Save their results as `economic.csv` and `probabilities.csv`
in a private directory. The queries return weights grouped by response value
and a distinct respondent count per cell. With bq, set the project, use
standard SQL, and pass `--format=csv --max_rows=1000000`. Python checks the
reported extract length, computes the weighted statistics, and rounds values
to the precision shown on the dashboard.

```bash
python3 -m eeai summarize-human "$EXTRACT_DIR" --extracted-on "$EXTRACT_DATE"
```

Review the changed summary values, cohort sizes, and question coverage before
committing the CSV. The dated private runtime snapshots used by earlier releases
are no longer required by the build.
