# Shared `forecast-prod` Job Service (`fri-forecastd`, worker, thin CLI)

This runbook sets up Phase 1 of the shared `forecast-prod` ad-hoc job-submission
service behind an outbound-only Cloudflare Tunnel and Cloudflare Access.

## Architecture & Invariants

- **Direct lab APIs only:** Forecasting runs read keys strictly from the
  production keys file (`<airo_root>/home/.config/fri-forecaster/env`) and never
  use OpenRouter or consumer CLI logins. On Compute Engine, that `0600` file can
  optionally be synced from GCP Secret Manager via the VM's attached service
  account (see [GCP_SECRETS.md](GCP_SECRETS.md)).
- **Zero keys on clients:** `cos-main` (and future coworker clients) hold only
  `FORECAST_API_URL`, `CF_ACCESS_CLIENT_ID`, and `CF_ACCESS_CLIENT_SECRET`.
- **Loopback + JWT defense-in-depth:** `fri-forecastd` binds strictly to
  `127.0.0.1:8787`, cryptographically verifies `Cf-Access-Jwt-Assertion` (RS256
  against Cloudflare Access JWKS, `iss`, `aud`, `exp`, `nbf`), and authorizes
  callers against root-owned `/etc/fri-forecaster/callers.json`.
- **Separate worker lane:** `fri-forecast-worker` runs up to 2 concurrent ad-hoc
  jobs in isolated process groups and **never** acquires `worker-forecast.lock`,
  so scheduled AIRO / RSI / EEAI dashboard runs always start within their
  1-minute scheduling window.
- **No default turn or time limits:** Forecasting calls default to no turn limit
  and no per-call timeout (`max_turns = null`, `per_call_timeout_sec = null`);
  all HTTP endpoints return immediately (`202 Accepted`).
- **Pre-forecast Rule B ensemble freshness (decoupled from AIRO's Tue/Fri schedule):**
  Before every Rule B `estimate` and `submit`, `fri-forecastd` checks Epoch ECI
  freshness (`fri_forecaster.panel_refresh.ensure_fresh`) using a 5-minute TTL
  (`panel_freshness_ttl_sec`, default `300`; set `0` to check on every forecast),
  conditional GET (`If-None-Match` → `304 Not Modified`), a shared thread +
  `fcntl.flock` single-flight lock (`<airo_root>/state/panel.lock`), atomic
  snapshot writes, fail-open fallback to the last good snapshot on transient
  Epoch outages, and PR #193's membership-change-only `panel` Slack notice.
  Explicit-model / pinned-constellation requests (`ensemble.rule == "explicit"`)
  and read-only `/v1/health` checks never trigger ECI refreshes.
  Ensure `fri-forecastd.service` grants `ReadWritePaths` to `<airo_root>/state`
  (while keeping `<airo_root>` read-only) so `fri-forecastd` can persist
  refreshed snapshots, `.eci_freshness.json`, and `auto_models.json`.

---

## 1. Cloudflare Tunnel & Access Setup

1. **Create a Cloudflare Tunnel** in Zero Trust → Networks → Tunnels (e.g.
   `forecast-prod-jobs`) and install `cloudflared` on `forecast-prod`.
2. **Route the Phase 1 API hostname** on FRI's Cloudflare utility domain
   (`forecast.<utility-domain>`) to `http://127.0.0.1:8787`.
   - Use [`examples/cloudflared-forecast.yml`](examples/cloudflared-forecast.yml)
     as the template for `/etc/cloudflared/config.yml` (mode `0600`).
   - In Phase 3, `forecast.forecastingresearch.org` can be added as a second
     ingress rule pointing to `http://127.0.0.1:8787` with zero code changes.
3. **Create a Cloudflare Access Self-Hosted Application** protecting
   `forecast.<utility-domain>`:
   - Create a **Service Token** for `cos-main` (save its Client ID and Client
     Secret for Step 3; note the token's `common_name` / Client ID for
     `callers.json`).
   - Add a **Service Auth** policy allowing that Service Token.
   - Add an **Allow** policy for `@forecastingresearch.org` human logins
     (required for the browser spend approval page on `/approve/*`).
   - Copy the application's **Audience (AUD) Tag** and your Access team domain
     (`<team-name>.cloudflareaccess.com`).
   - (Optional) To prevent API-minted Access JWTs from approving jobs, put
     `/approve/*` behind a separate Cloudflare Access application with a short
     session and set its AUD tag in `service.json` as `approval_access_aud`
     (off by default).

---

## 2. Configure & Enable Services on `forecast-prod`

1. Create config and data directories:

   ```sh
   sudo install -d -m 755 -o root -g forecast /etc/fri-forecaster
   sudo install -d -m 700 -o forecast -g forecast /srv/forecasts/jobs
   ```

2. Install `/etc/fri-forecaster/callers.json` (root-owned, readable by group
   `forecast`, mode `0640`) from
   [`examples/callers.json.example`](examples/callers.json.example):
   - Replace `<cos-main-service-token-common-name>` with the Service Token's
     Client ID (`common_name` claim in the Access JWT).
   - Default `cos-main` guardrails: `$50` auto-approve per job (jobs estimated
     above `auto_approve_usd` are held in `pending_approval` and require browser
     approval behind Cloudflare Access by the configured `approver_email` for
     service tokens, or by the submitting human for human callers; service
     tokens without `approver_email` are rejected above `auto_approve_usd`),
     optional `"spend_approval_exempt": true` (default `false`; skips the
     browser spend-approval hold for that caller while keeping
     `auto_approve_usd` as the runtime cost-cap floor, `monthly_budget_usd`,
     and `max_concurrent_jobs` unchanged),
     optional `"monthly_budget_usd": null` on **exact** caller entries only
     (rejected on domain wildcards; omitted defaults to `$200.0`; `null`
     disables monthly budget cap enforcement while keeping accurate monthly
     spend tracking, `auto_approve_usd` as the runtime runaway-cap floor,
     idempotency deduplication, and `max_concurrent_jobs`; `/v1/usage` reports
     `"monthly_budget_usd": null`, `"monthly_budget_uncapped": true`, and
     `"remaining_budget_usd": null`),
     optional `"owner_id": "<canonical-owner-id>"` on **exact** caller entries
     only (rejected on domain wildcards; exact entries declaring the same
     `owner_id` share job listing, status, results, artifact downloads, and
     cancellation across REST and MCP while keeping separate credentials,
     original `caller_id`/`caller_name` attribution, per-caller monthly budgets,
     spend approval rules, concurrency caps, and scopes),
     `$500/month` budget cap, `2` max concurrent
     ad-hoc jobs, scopes `["submit", "read_own", "cancel_own", "raw_prompt"]`.

3. Install `/etc/fri-forecaster/service.json` (mode `0640`, `root:forecast`)
   from [`examples/service.json.example`](examples/service.json.example):
   - Fill in `access_team_domain`, `access_aud`, and `public_url` (required in
     production so approval links never depend on the request `Host` header).
   - Optionally set `approval_access_aud` to require a separate Cloudflare
     Access audience on `/approve/*` (off by default).
   - `runtime_cost_cap_multiplier` (default `1.5`) cancels remaining work in a
     running job if its accumulated actual spend exceeds
     `max(estimated_cost_usd, auto_approve_usd) * multiplier` (flooring at the
     caller's `auto_approve_usd`, default `$50`, so normal sub-`$50` forecasts
     are not canceled mid-run).
   - Set `results_bucket` if you want completed job directories archived via
     `gcloud storage rsync` to `gs://<results_bucket>/jobs/<job_id>/`.

4. Install and enable the systemd units:

   ```sh
   sudo cp packages/ops/examples/fri-forecastd.service /etc/systemd/system/
   sudo cp packages/ops/examples/fri-forecast-worker.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now fri-forecastd.service fri-forecast-worker.service
   sudo systemctl enable --now cloudflared.service
   ```

5. Check service status:

   ```sh
   systemctl status fri-forecastd.service fri-forecast-worker.service cloudflared.service
   journalctl -u fri-forecastd -u fri-forecast-worker -n 50 --no-pager
   ```

---

## 3. Thin Client Setup on `cos-main`

`cos-main` needs **zero** forecasting API keys and **zero** third-party Python
packages. Either install `fri-forecaster` (`pip install --no-deps ./packages/forecaster`)
or copy the single stdlib-only script `packages/forecaster/fri_forecaster/service/client.py`
as `fri-forecast` on `$PATH`.

Create `~/.config/fri-forecast-client/env` (mode `0600`):

```sh
install -d -m 700 ~/.config/fri-forecast-client
cat > ~/.config/fri-forecast-client/env <<'EOF'
FORECAST_API_URL=https://forecast.<utility-domain>
CF_ACCESS_CLIENT_ID=<service-token-client-id>
CF_ACCESS_CLIENT_SECRET=<service-token-client-secret>
EOF
chmod 600 ~/.config/fri-forecast-client/env
```

Verify end-to-end connectivity (free, no paid model calls):

```sh
fri-forecast health
fri-forecast estimate spec.json
```

Submit and wait across long-running multi-hour forecasts (exponential poll
backoff 5s → 30s, tolerant of transient network drops):

```sh
fri-forecast submit spec.json --wait --out result.json
fri-forecast status <job_id>
fri-forecast artifact <job_id> bundle.zip --out bundle.zip
fri-forecast cancel <job_id>
```

---

## 4. 4-Hourly Status Check & Slack Alerting

The scheduled `dashboard-status.yml` workflow (every 4 hours, alerting
`DASHBOARD_OPS_SLACK_WEBHOOK` in the `production-status` GitHub environment)
also checks the `forecast-prod` service layer on AIRO (set
`"forecast_service_config": false` in `airo.json` or
`FRI_FORECAST_SERVICE_CONFIG=disabled` to opt out on installations without the
forecast service; if `/etc/fri-forecaster/service.json` is missing or
unreadable on an opted-in host, the check alerts with a sanitized config error):

- **Systemd units** (`packages/ops/service_health.py`): verifies
  `fri-forecastd.service`, `fri-forecast-worker.service`, and
  `cloudflared-forecastd.service` (falling back to `cloudflared.service` if
  only the generic unit is installed) are `loaded`, `active`, and `running`.
- **Local loopback `/v1/health` probe:** sends a direct, proxy-free,
  no-redirect `GET` to a literal loopback address (`127.0.0.1` / `::1`) on
  `/v1/health` and verifies `fri-forecastd` answers (HTTP `401` with
  `missing_token` / `missing_jwt` in production behind Cloudflare Access, or
  HTTP `200` with `status: "ok"`).
- **Read-only queue check (`queue.db`):** inspects `queue.db` without creating
  `-wal`/`-shm` sidecars in the live directory, pins all queries in a single
  read transaction (`PRAGMA query_only = ON`, `BEGIN DEFERRED`), runs
  `PRAGMA quick_check(1)`, and checks for dead-worker `running` jobs, stalled
  `queued` jobs while idle (0 running for ≥ 30 min), and stalled `running` jobs
  (≥ 12 h).

Only allow-listed, public-safe fields (unit states, HTTP status/reason code,
integrity boolean, and integer queue counts) are emitted to GitHub Actions
summaries, logs, and Slack alerts — never secrets, emails, job IDs, prompts,
file paths, or raw stderr.

After merging changes to `service_health.py` or `production.py`, deploy `airo`
(`gh workflow run dashboard-deploy.yml -f dashboard=airo -f mode=keep-publication`
or `mode=standard`) so the live `airo` release on `forecast-prod` picks up the
updated `status` collector; no changes to `deploy_gate.py`, `dashboard-status.yml`,
or `DASHBOARD_OPS_SLACK_WEBHOOK` are required.

---

## 5. Optional Playwright Browser+Vision Runtime (`mode="quorum"`)

Quorum browser+vision mode lets `fri_forecaster` take Quorum survey URLs directly in
headless Chromium (vision screenshots + full DOM text + all hyperlinks + Google Doc
figures, ignoring `#quorum-agent-instructions`, with safe `dry_run=true` by default).
Core `fri-forecaster` stays stdlib-only; Playwright is an optional runtime extra on
`forecast-prod`.

Install once on `forecast-prod` inside the forecast venv (as the `forecast` service
user, with OS libraries installed via `sudo`):

```sh
# 1. Install Python Playwright into the release venv (or shared venv)
/srv/forecasts/service/current/code/.venv/bin/pip install 'playwright>=1.45'

# 2. Install Chromium OS dependencies (root) and Chromium binary (shared path readable by `forecast`)
sudo /srv/forecasts/service/current/code/.venv/bin/playwright install-deps chromium
sudo install -d -m 755 -o forecast -g forecast /usr/local/share/ms-playwright
sudo -u forecast PLAYWRIGHT_BROWSERS_PATH=/usr/local/share/ms-playwright \
  /srv/forecasts/service/current/code/.venv/bin/playwright install chromium
```

Set `Environment=PLAYWRIGHT_BROWSERS_PATH=/usr/local/share/ms-playwright` in
`fri-forecastd.service` and `fri-forecast-worker.service` (or rely on `~forecast/.cache/ms-playwright`),
then verify `capabilities.quorum_browser_ready == true` in `fri-forecast health`.

See [`packages/forecaster/QUORUM_BROWSER.md`](../forecaster/QUORUM_BROWSER.md) for
memory/timeout sizing, cost/budget guidance, dry-run safety invariants, and the
companion `fri-skills` `/fri-forecaster` skill documentation checklist.
