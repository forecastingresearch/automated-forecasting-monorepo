# Development and production

This is automated-forecasting-monorepo: the engine and the scheduler under
`packages/`, the dashboards (AIRO, EEAI, RSI) under `dashboards/`, and submissions
(ForecastBench) under `submissions/`. See `README.md` for the layout.
For a new dashboard, follow [registration, publication and scheduling](dashboards/AGENTS.md).

Develop and test in the checkout. Production runs from a separate release and
is operated through GitHub Actions — nobody needs direct SSH to the production
server. See [packages/ops/HANDOFF.md](packages/ops/HANDOFF.md) for full runbooks
and [packages/ops/DASHBOARDS.md](packages/ops/DASHBOARDS.md) for the runtime
architecture.

When the user asks to ship or deploy a change:
1. Open a pull request against `main`, wait for all required CI checks to pass,
   and merge to `main` (direct pushes to `main` are blocked, and merging alone
   never changes production).
2. Trigger deployment from `main`:
   `gh workflow run dashboard-deploy.yml -f dashboard=<airo|eeai|rsi>`
   - Default `mode=standard` publishes the new frontend and code while keeping
     published forecast data and downloads byte-identical (no fresh forecasts).
   - `mode=publish-data` explicitly rebuilds site data from results already on
     the server (requires instrument integrity checks; never silently fall back
     after a data check fails).
   - `mode=keep-publication` retains the existing website (code/schedules only).
3. The `production` environment requires reviewer approval on the Actions run
   (**Review deployments** in GitHub). Ask the user to approve the `production`
   deployment; do not approve it yourself unless explicitly told to for this
   specific deploy.
4. Watch the run to completion and verify the run Summary (expected commit SHA,
   public URL check, and `gh workflow run dashboard-status.yml` green) before
   reporting success.

Use `gh workflow run dashboard-rollback.yml -f dashboard=<airo|eeai|rsi>` to
roll back an unhealthy release, and `gh workflow run dashboard-probe.yml -f
dashboard=airo` (`-f dry_run=true` for no paid calls) to check whether a newly
ranked Epoch model can be called.

See `packages/ops/README.md` for schedules, run receipts and recovery. Add or change
scheduled work in `packages/ops/jobs.json`, then merge and deploy. Do not launch paid
forecast jobs merely to test deployment. ForecastBench rounds upload validated sets
automatically; upload failures page and can be retried without rerunning forecasts.
See `submissions/forecastbench/README.md` for the private authentication setup.

Keep machine names, personal paths, production data, credentials and deployment
receipts outside git. Read the cell's private runtime configuration for its
installation details. Never copy the coding-provider login into a forecasting
job's agent directory.

## Privacy

Never commit personally identifiable information (PII) to this repository or
include it in pull requests, issues, dashboard pages, or public downloads.
This includes personal contact details, participant identifiers that can be
linked back to a person, and identifying details in free-text responses.
Use fictional data in examples and test fixtures. Keep raw survey extracts
in private storage. Before sharing human forecast aggregates, check whether
small groups or combinations of attributes could identify a respondent.
