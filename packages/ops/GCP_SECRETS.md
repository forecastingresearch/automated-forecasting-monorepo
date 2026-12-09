# GCP Secret Manager Sync for `forecast-prod`

`forecast-prod` (a Compute Engine VM) can pull forecasting API keys from GCP
Secret Manager using its attached VM service account via the GCE metadata
server — with **zero static credentials on disk**.

Off-GCP hosts (such as personal/workstation clients) should **not** use this
sync helper; they keep local `0600` files instead of storing a static GCP
service-account JSON key on disk.

## Architecture & Safety Invariants

- **Single local keys file preserved:** Every forecasting workload (AIRO, RSI,
  EEAI, ForecastBench, `fri-forecastd`, `fri-forecast-worker`) continues to read
  one `0600` file: `<airo_root>/home/.config/fri-forecaster/env`.
- **Stdlib-only sync helper:** [`sync_gcp_secrets.py`](sync_gcp_secrets.py)
  (also invoked via `dashboardctl airo sync-secrets`) uses Python's standard
  library only, fetches an OAuth2 token from the GCE metadata server, calls
  Secret Manager REST API v1, and atomically writes the `0600` env file.
- **Per-key secrets & minimal IAM:** Each key lives in its own secret
  `fri-forecaster-<ENV_VAR>` (e.g. `fri-forecaster-ANTHROPIC_API_KEY`,
  `fri-forecaster-META_API_KEY`), and `forecast-prod`'s VM service account receives
  `roles/secretmanager.secretAccessor` only on those specific secrets.
- **Direct lab APIs only:** Disallowed keys (`OPENROUTER_API_KEY`,
  `OPENAI_AUTH_TOKEN`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_OAUTH_TOKEN`,
  `CLAUDE_CODE_OAUTH_TOKEN`) are rejected.
- **Graceful fallback before bootstrap:** Until
  `/etc/fri-dashboards/secrets-sync.json` exists on `forecast-prod`, the sync
  helper exits `0` immediately with zero network calls and leaves the local
  `0600` env file untouched. In `--best-effort` mode (used by systemd), any
  transient GCP or metadata outage preserves the existing local `0600` file so
  scheduled and ad-hoc forecasts keep running.
- **No secret leakage:** Neither `sync_gcp_secrets.py` nor
  `bootstrap_gcp_secrets.sh` ever prints secret values or access tokens to
  stdout, stderr, or CLI arguments.

## Safe Rollout Order

1. **Merge PR to `main` (and pull `main` on your Mac).** Deploying to
   `forecast-prod` before running bootstrap is a safe no-op because
   `/etc/fri-dashboards/secrets-sync.json` does not exist yet; the bootstrap
   script also installs the stdlib-only `sync_gcp_secrets.py` directly to
   `/usr/local/lib/fri-dashboards/sync_gcp_secrets.py` so it works regardless of
   which dashboard release is active on `forecast-prod`.
2. **Run the 2-minute bootstrap from an operator workstation (Mac) with `gcloud`:**

   ```sh
   # Preview every step first (no changes made):
   packages/ops/bootstrap_gcp_secrets.sh \
     --project <gcp-project> \
     --zone <gcp-zone> \
     --extra-keys META_API_KEY \
     --install-systemd \
     --dry-run

   # Execute bootstrap (enables API, auto-detects VM service user/group & env path
   # via sudo, uploads existing keys, grants minimal IAM, installs
   # /usr/local/lib/fri-dashboards/sync_gcp_secrets.py +
   # /etc/fri-dashboards/secrets-sync.json + systemd timer, and verifies):
   packages/ops/bootstrap_gcp_secrets.sh \
     --project <gcp-project> \
     --zone <gcp-zone> \
     --extra-keys META_API_KEY \
     --install-systemd
   ```

   If you prefer to upload from a local `0600` env file instead of pulling the
   current keys from `forecast-prod`, pass `--source-env-file /path/to/env`.

## Rotating or Adding a Key Later (No SSH Required)

Once `fri-secrets-sync.timer` is enabled (syncs every 15 minutes):

- **Rotate an existing key** (e.g. `ANTHROPIC_API_KEY`):
  Add a new version to `fri-forecaster-ANTHROPIC_API_KEY` in GCP Console →
  Secret Manager (or via `gcloud secrets versions add`). Within 15 minutes,
  `forecast-prod` atomically updates its `0600` env file.
- **Add a new key** already listed in `/etc/fri-dashboards/secrets-sync.json`
  (e.g. `META_API_KEY`):
  1. Create secret `fri-forecaster-META_API_KEY` and add its first version in
     GCP Console.
  2. Grant `forecast-prod`'s VM service account **Secret Manager Secret
     Accessor** (`roles/secretmanager.secretAccessor`) on that secret.
  3. Within 15 minutes (or immediately via `sudo systemctl start
     fri-secrets-sync.service`), `META_API_KEY` appears in the `0600` env file.
- **Revoke a key:** Disable or destroy the latest version of its secret in GCP
  Console; the next sync removes that key from the local `0600` env file.

## Systemd Integration

Templates under [`examples/`](examples/):

- [`examples/secrets-sync.json.example`](examples/secrets-sync.json.example) —
  config installed at `/etc/fri-dashboards/secrets-sync.json` (mode `0640`,
  `root:forecast`).
- [`examples/fri-secrets-sync.service`](examples/fri-secrets-sync.service) +
  [`examples/fri-secrets-sync.timer`](examples/fri-secrets-sync.timer) —
  periodic 15-minute sync as `forecast:forecast` (`UMask=0077`).
- [`examples/fri-dashboard-worker@.service`](examples/fri-dashboard-worker@.service)
  and [`examples/fri-forecast-worker.service`](examples/fri-forecast-worker.service)
  include optional `ExecStartPre=-... --best-effort` hooks so workers refresh
  keys on startup without failing if Secret Manager is not configured or
  temporarily unreachable.

## Troubleshooting

- **`SCOPE_INSUFFICIENT` from Secret Manager:** Compute Engine VMs created with
  default OAuth scopes may lack `cloud-platform`. Grant the scope (requires a
  brief VM stop/start):

  ```sh
  gcloud compute instances stop forecast-prod --project <gcp-project> --zone <gcp-zone>
  gcloud compute instances set-service-account forecast-prod \
    --project <gcp-project> --zone <gcp-zone> \
    --service-account <vm-service-account-email> \
    --scopes=cloud-platform
  gcloud compute instances start forecast-prod --project <gcp-project> --zone <gcp-zone>
  ```

- **Dry-run verification on `forecast-prod`:**

  ```sh
  sudo -u forecast /usr/local/bin/dashboardctl airo sync-secrets --dry-run
  ```
