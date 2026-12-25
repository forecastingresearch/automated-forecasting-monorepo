# Recursive self-improvement survey

For production releases, protected hosting and paid jobs, use the [dashboard deployment guide](../../packages/ops/DASHBOARDS.md).

The runner and preview read the [version-controlled survey instrument](rsi_dashboard/rsi_forecasting_survey.md) shipped with this package. Each
section includes its definitions, questions, answer formats and resolution
criteria. From this directory build either local view with Python 3.11+.

```sh
PYTHONPATH=../../packages/dashboard python3 -m rsi_dashboard
PYTHONPATH=../../packages/dashboard python3 -m rsi_dashboard --synthetic
```

Open `site/index.html` for the instrument or `site-synthetic/index.html`
for the labeled test answers. The synthetic run checks completeness, units,
quantile ordering and section rationales without a provider. Pass
`--instrument PATH` for a survey file outside the checkout and `--site DIR`
for a different output folder.

## The page's frontend

The page is React + TypeScript in [`web/`](web), built on the shared
[dashboard-ui](../../packages/dashboard-ui/README.md) package. `npm run build`
(from the repository root) writes `rsi_dashboard/web/index.html`, one
self-contained file that is tracked in git. The Python build below splices the
survey data into that file, so previews, deploys and scheduled runs need no
Node. After changing anything under `web/`, rebuild and commit the built file
with it; CI fails if the two disagree. `npm run dev` serves the page with
fixture data.

## Dashboard preview and hydration

From the repository root, reproduce the supplied design at the private preview
root or build the Baseline view in the same served directory:

```sh
.venv/bin/python -m rsi_dashboard --mockup *mockup*.html --site dashboards/rsi/site
.venv/bin/python -m rsi_dashboard --site dashboards/rsi/site/baseline
```

After running the panel, rebuild with completed results:

```sh
.venv/bin/python -m rsi_dashboard --results dashboards/rsi/results --site dashboards/rsi/site/baseline
```

Open `/baseline/` on the preview. Choose `--site dashboards/rsi/site` to
replace the design mockup at the root. The build reads completed runs in
date order, checks their frozen instrument, prompt hashes, model receipts
and ensemble medians, and embeds the public forecasts and section rationales.
The latest run fills the headline cards and question tables. The Q3.2 chart
plots each condition ensemble in gray and the median across those ensembles in green. Hover, tap or focus a date cluster to compare model forecasts by condition. The CSV includes each condition and the overall median. Week-on-week change requires a run
exactly seven days earlier. Unfinished runs have no ensemble file and are
skipped. A completed run that fails validation stops the build before writing.


## Run the ensemble

From the repository root, this command starts paid model calls with web research available.

```sh
PYTHONPATH=dashboards/rsi:packages/forecaster python3 -m rsi_dashboard.run
```

The CLI defaults to `--condition sees-last-forecast`, which is also what the
production RSI job runs. Four panel members (Rule B: top 4 by ECI, at most one
per lab, ECI-weighted with H=5) receive the dated survey with full web access
plus a pinned read-only snapshot of the previous completed ensemble at
`file:///forecasts/prior-ensemble.json` (served via `read_page` through
`fri_forecaster.prior_forecast`), together with a revision prompt asking them to
explain which evidence moved or confirmed their judgments. The previous
completed run is read from `--prior-results` (defaulting to `$RSI_RESULTS` or
`--out`); pass `--allow-no-prior` only when bootstrapping a brand-new empty
results directory.

Once the ensemble validates, the runner synthesizes `weekly_summary.json` from
the panel's section rationales and forecast moves using the top-ranked Rule B
model through `fri_forecaster.harness.run` (direct lab API keys only, no web
search). The dashboard surfaces this weekly synthesis via an expanding button
between the headline cards and the history chart. Pass `--no-summary` to skip
summarization, or run `python3 -m rsi_dashboard.summarize --run RUN_DIRECTORY`
to generate or regenerate `weekly_summary.json` for an existing completed run.

Historical paired runs (`--condition both`, combining `full-web` and
`fri-blocked` where `forecastingresearch.org` was excluded) remain fully
supported when loading and rendering past results; the dashboard combines
paired condition ensembles by taking their median for each forecast field,
while single-condition runs display their ensemble directly. Model forecasts
and rationales retain their condition labels; the CSV has a `web_access`
column. Earlier receipts without recorded access settings are labeled
separately.

Each standing panel member receives the dated survey once per arm through
`fri_forecaster.baseline.run`. New runs require an Epoch snapshot dated today in UTC. The default directory is
`$FORECASTER_ECI_DIR` or `~/.cache/fri-forecaster/eci`. For parity with production,
use AIRO’s dated snapshot together with its automatic model rows. Use `--eci-dir DIR` to select another snapshot
directory. The printed run directory contains the frozen prompt and panel in
`plan.json`, validated model responses with five section rationales, research
evidence and usage in each model's JSON, and the harness attempts. Once all
members validate, `ensemble.json` contains the ECI-weighted mean across models
for each probability and each percentile. A member whose provider's safety
system refuses the call gives its seat, for that run, to its lab's next model by
ECI: the plan's `panel.refusal_alternates`, two at most, fixed before any model
is asked. The substitute makes the whole call in a workspace of its own and is
weighted by its own ECI. The seat's receipt and `ensemble.json` record the
substitution, and the page labels the forecast with both names, as in "Opus 5.5
(for Opus 5.6)". Any other failure still fails the run. Pass `--resume RUN_DIRECTORY` to reuse
validated responses and retry missing members. The preview remains a separate
local build.


### October 29 historical delivery

To include the October 29 run, copy the delivered archive’s `forecasts.json` to
`state/results/2026-10-29-airo-forecasts.json` on forecast-prod and rebuild
with `forecast-prod rsi deploy --publish-data`. The loader checks the exact
delivery checksum. The original Quorum survey has the same 18 question IDs.
Under full web access, each model answered five AIRO prompt variants. Its
reported forecast is the arithmetic mean for each field over the five prompts.
The ensemble is the field-wise median across those four model forecasts.
The CSV retains the historical per-question rationales keyed by prompt.
