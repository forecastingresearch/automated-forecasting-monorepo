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
- **No short model timeouts:** Per-call timeout defaults to 10800s (3 hours) and
  is overridable upward; all HTTP endpoints return immediately (`202 Accepted`).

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
   - (Optional / Phase 3) Add an **Allow** policy for `@forecastingresearch.org`
     human logins.
   - Copy the application's **Audience (AUD) Tag** and your Access team domain
     (`<team-name>.cloudflareaccess.com`).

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
     approval by the logged-in human submitter behind Cloudflare Access),
     `$500/month` budget cap, `2` max concurrent
     ad-hoc jobs, scopes `["submit", "read_own", "cancel_own", "raw_prompt"]`.

3. Install `/etc/fri-forecaster/service.json` (mode `0640`, `root:forecast`)
   from [`examples/service.json.example`](examples/service.json.example):
   - Fill in `access_team_domain` and `access_aud`.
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
