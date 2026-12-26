# Operating the dashboards without the original operator

AIRO, EEAI and RSI can be checked, deployed and rolled back by anyone with
write access to this repository, from the GitHub Actions page or with `gh`.
Nobody needs a shell on the production server or a personal machine. For how
the runtime itself works, see [README.md](README.md) and
[DASHBOARDS.md](DASHBOARDS.md); `forecast-prod` below is the role name used
there for the forecasting server.

| Workflow | What it does | Needs approval |
|---|---|---|
| `dashboard-status` | Read-only status of all three dashboards. The monitor polls the results of each four-hourly check. Slack is optional. | no (`production-status` environment: `main` only, no reviewers) |
| `dashboard-deploy` | Deploys one dashboard at a commit on `main`, then checks status and the public URL. | `production` environment |
| `dashboard-rollback` | Selects one dashboard's previous release, then checks status and the public URL. | `production` environment |
| `dashboard-probe` | Asks whether the next forecast run's model panel can be called, with the server's own provider keys: one short request to any model Epoch's index has newly ranked into it. Changes nothing. | `production` environment |
| `forecast-operator` | Inspects and controls the forecast service units (`fri-forecastd.service`, `fri-forecast-worker.service`, `cloudflared-forecastd.service`) on `forecast-prod`. | no for `status` / `logs` (`production-status`); `production` environment for start/stop/verify and maintenance |

Each dashboard workflow (`dashboard-*`) reaches forecast-prod with an SSH key
that can do exactly one thing: run [`deploy_gate.py`](deploy_gate.py). The gate
accepts six commands (`status`, `deploy`, `rollback`, `republish`, `smoke`,
`probe`) for the three dashboards, with a fixed set of options, and passes them
to `dashboardctl` as an argument list. Anything else is rejected and logged.
Paid forecast runs, configuration changes and shell access are not reachable
through it. `forecast-operator` instead uses its own restricted SSH keys
(`FORECAST_OBSERVER_KEY` / `FORECAST_OPERATOR_KEY`) and the root-owned
`/usr/local/sbin/forecast-operator` helper over GCP IAP only (see
[operator/README.md](operator/README.md)).

The server's `sshd` is not reachable from the internet. A job reaches it by
one of two routes, chosen by which secrets the environment holds:

- **Tailscale** (step 0): `sshd` listens on a private Tailscale network (a
  tailnet). Each job joins it for its own duration as a temporary node tagged
  `tag:ci-dashboard`, which the tailnet policy allows to reach that one port
  and nothing else.
- **GCP IAP** (step 0e, only if the server is a Compute Engine VM): each job
  proves to Google, with a GitHub OIDC token, that it is this repository's
  workflow on `main` in one of the two environments, and opens an
  Identity-Aware Proxy tunnel to that one port. No long-lived route credential
  exists.

If the five `GCP_*` secrets are all set, the IAP route is used; otherwise the
Tailscale one. There is no fallback from one to the other during a run.
Operators do not need a Tailscale or a Google account.

Every credential is a secret of a GitHub environment that only `main` may
use: `production` (approval required) for deploy, rollback and probe,
`production-status` (no approval) for status. The repository itself holds no
secrets, so a workflow on any other branch can reach neither the tailnet nor
the server ("Where the secrets live" below).

### This repository is public: what the workflows show

Anyone on the internet can read the run list, logs and Summaries of these
workflows. They are written to show only:

- per dashboard: the selected release name (a UTC timestamp and short commit),
  its code commit and frontend commit, whether schedules are enabled, free
  disk space, and the job name, status, time and short stage/reason of runs
  that failed, were missed, were interrupted or expired;
- for a deploy or rollback: who ran and approved it, the dashboard, mode and
  commit, success or failure with the exit code, and the HTTP status code of
  the public URL check;
- for a probe: the date of the index, the names of the panel's models (as
  Epoch publishes them), the provider API id of a newly ranked model, and a
  fixed reason when one cannot be run. Never the provider's reply or error.

They do not show server output. The gate keeps the output of `deploy`,
`rollback`, `republish`, `smoke` and `probe` on the server and returns one line (exit
code, release name, commit; for a probe, the checked summary above); a failed `status` returns its exit code only. The
workflows capture whatever comes back in a file on the runner that is never
printed or uploaded, including the raw status JSON. So host names, account
names, server paths, public URLs, tracebacks and receipts stay out of the
logs. Whether disk headroom and failed-run names should be public at all is
the repository owner's decision; if not, make `dashboard-status` report only
"needs attention" and send the detail to Slack.

## Everyday operations

### Check status

Web: **Actions → dashboard-status → Run workflow**. Or:

```sh
gh workflow run dashboard-status.yml
gh run watch "$(gh run list --workflow dashboard-status.yml --limit 1 --json databaseId --jq '.[0].databaseId')"
```

The run's **Summary** shows, per dashboard, the selected release, its code and
frontend commits, whether schedules are enabled, free disk, and any run that
failed, was missed, was interrupted or expired in the last six hours (`since_hours` input to
change the window). A green run means all three were readable and had no such
runs. When `DASHBOARD_OPS_SLACK_WEBHOOK` is set, actionable failures fail the
run and post a `:rotating_light:` Slack alert tagging on-call; informational
warnings (such as an ensemble change, with the before/after model list and
weights) keep the run green and post a `:warning:` Slack message without paging
on-call. Run it from `main`: the `production-status` environment refuses any
other branch before a step starts.

### Deploy

Merging to `main` never changes production. To deploy:

1. Merge the PR and wait for the `test` checks on `main` to pass. The runtime
   refuses a commit whose checks are not green.
2. Web: **Actions → dashboard-deploy → Run workflow**, branch `main`, choose
   the dashboard. Or:

   ```sh
   gh workflow run dashboard-deploy.yml -f dashboard=airo
   gh workflow run dashboard-deploy.yml -f dashboard=eeai -f commit=<40-character SHA>
   ```

3. Approve the `production` deployment when GitHub asks (**Review
   deployments** on the run page), then read the run's Summary. The two
   approvers are the repository owner and one coworker; either may approve,
   including a run they started themselves.

Leave `commit` blank to deploy `main` as it was when you started the run. The
first job (`resolve commit`, no approval) fixes that to a full SHA and shows
it in the run's name and Summary, so the approver sees exactly what will be
deployed; a commit merged while the run waits is not included. The deploy
always passes that SHA to the server and afterwards checks that the selected
release's code commit is that SHA. After `keep-publication` the frontend
commit in the table stays at the earlier one; that is expected.

Leave `mode` on `standard` unless you mean one of the others:

| Mode | Use it when |
|---|---|
| `standard` | Almost always. New frontend and code; the published forecast data and downloads stay byte-identical. |
| `publish-data` | Forecasts completed but publication failed, or a first fresh publication. Rebuilds the site from results already on the server. Makes no forecast calls. |
| `keep-publication` | A migration where the whole existing website must be retained. Frontend changes are **not** published. |

A deploy that fails before the new release is selected leaves the previous
release serving.

Deploys and rollbacks of one dashboard never overlap, but GitHub does not
keep a queue: each dashboard has one running and at most **one** waiting run.
A third request cancels the waiting one, whatever it was. A waiting rollback
can therefore be cancelled by a later deploy request for the same dashboard.
Before requesting, look at the Actions run list; if a rollback is waiting,
let it start first. A cancelled run shows as `cancelled` in the list and has
changed nothing.

### If the connection drops during a deploy or rollback

The workflow holds an SSH session open while the server works. The run loses
it if it is cancelled, hits its time limit (90 minutes for a deploy), or the
network fails for about three minutes. The step then fails with "could not
reach the server, or the connection dropped".

**Run `dashboard-status` before doing anything else.** Do not retry first.

What the code guarantees:

- The selected release is switched by an atomic rename, so the server is
  always on either the old release or the new one, never between.
- A deploy that stops before that switch leaves the previous release
  serving. The partly built candidate stays on the server for diagnosis and
  is not selected.
- Deploy and rollback hold a file lock that the operating system releases
  when the process ends, so a dead deploy cannot block the next one, and a
  retry waits for a deploy that is still running instead of overlapping it.
- The gate starts the server command in its own session with its output in
  a file, so the command is not tied to the connection or to the gate
  process. A test covers this: the launcher finishes after its client has
  gone and the gate has been hung up.

What is **not known**: this has not been tested against a real `sshd` or on
forecast-prod. The expected result is that the server command runs to
completion after the connection is lost, but `production.py` installs no
signal handling of its own, and a command that is killed anyway (a reboot,
or a session cleanup that kills every process of the login) in the short
window between selecting the new release and finishing publication could
leave the new release selected with the public site not yet updated. Treat the outcome as unknown until
`dashboard-status` shows it:

| `dashboard-status` shows | Then |
|---|---|
| Code commit is the one you deployed | It finished. Check the public site. If the site is stale, ask for `republish` (below). Do not deploy again. |
| Code commit is the old one | It may still be running: wait ten minutes and run `dashboard-status` again. If it is still the old commit, deploy again. |
| Status unavailable | The server or route is down; escalate. |

Deploying again while unsure is the thing to avoid: a second deploy of the
same commit makes a second release, and `dashboard-rollback` would then
select the first copy of the same code rather than the release before it.
`journalctl -t dashboard-gate` on the server has the `FINISHED exit N` line
for every command that ended, and the end of the output of any that failed.

### Roll back

**Actions → dashboard-rollback → Run workflow**, or
`gh workflow run dashboard-rollback.yml -f dashboard=airo`. This selects the
previous code and website and keeps accrued forecast data. The Summary shows
the release before and after.
Afterwards, revert or fix the change on `main`; the next deploy goes forward
from `main`, not from the rolled-back release.

### Check that a newly ranked model can be called

The forecast panel is the top four models of Epoch's index, fetched before
every run, and since 2026-11-13 a run **fails** rather than substitute when
one of them cannot be called. So when Epoch ranks a new model into the top
four, check it before the next scheduled run does:

**Actions → dashboard-probe → Run workflow**, or

```sh
gh workflow run dashboard-probe.yml -f dashboard=airo                  # one short paid call per new model
gh workflow run dashboard-probe.yml -f dashboard=airo -f dry_run=true  # match the API id only; calls no model
```

On the server this fetches today's index into a temporary directory, finds
each panel model that has no registry row yet, matches its name to exactly
one API id in its lab's model list, and sends it the same one-cell request
the scheduled run would (`python -m fri_forecaster.autoreg --check`). The Summary
names the panel, each new model with its API id, and for a model that cannot
be run one of six fixed reasons. A red run means the next forecast run would
stop on that model: give it a hand row (`dashboards/airo/docs/model-set.md`
says where), merge, and deploy.

It changes nothing: no registry row, index snapshot, run receipt or website
is written, so the scheduled run still registers the model and pages the
changed ensemble itself. It takes no lock, so it neither waits for nor delays
a forecast. It does not page. A model that already has a row is listed, not
called again. The Rule B panel is shared, so `airo`, `eeai`, and `rsi` give the
same answer through their own installations. A
probe costs a few cents per new model and can take up to ten minutes each.

**A server set up before this command existed** rejects it ("the gate
rejected the command") until the release has it and the two root-owned
copies are replaced. Deploy the dashboard first (`dashboard-deploy`), then,
with server access, from a clean checkout of `main` on a trusted machine
(compare `sha256sum` on both sides, as in steps 2 and 2a):

```sh
sudo install -D -o root -g root -m 0755 deploy_gate.py /usr/local/lib/fri-dashboards/deploy_gate.py
sudo install -D -o root -g root -m 0755 dashboardctl_container.py /usr/local/bin/dashboardctl   # container hosts only (2a)
```

The read-only status key (`--allow status`) cannot run a probe.

### Read receipts and logs

- **What was done and by whom:** the Actions run list for each workflow
  (`gh run list --workflow dashboard-deploy.yml`). Each run records who
  started it, who approved it, the inputs, the pinned commit and the
  one-line result. It does not contain the server's output.
- **What the server did:** the status Summary lists the runs from the recent
  receipts (`recent_runs`) and scheduled occurrences (`scheduled_runs`) that
  failed, were missed, were interrupted or expired. The raw status JSON is
  not in any log or Summary: the workflows read it into a file on the runner
  and print only the table. Someone with the status key or server access can
  get it with `status <dashboard>`.
- **Server-side audit and failure output:** every accepted and rejected gate
  command and its exit code are written to the system log on forecast-prod
  under the tag `dashboard-gate` (`journalctl -t dashboard-gate`). When a
  command fails, the last 30 lines of its output are logged there too. This
  is the only place a failed deploy's error message can be read.
- Full job logs (`home/logs/…`) stay on forecast-prod and need a shell there.
  The workflows deliberately cannot read them.

### Forecast service recovery

`dashboard-status` also monitors the `forecast-prod` forecast service layer
(`fri-forecastd.service`, `fri-forecast-worker.service`,
`cloudflared-forecastd.service`, the local `/v1/health` probe, and `queue.db`).
When any component is unhealthy, the status run fails and posts
`forecast-service:` alert lines.

You can inspect and restart these units directly from GitHub Actions using the
**`forecast-operator`** workflow (`.github/workflows/forecast-operator.yml`) on
`main` — no SSH or server shell is required.

1. **Inspect unit state and recent error counts** (read-only, uses
   `production-status` with no approval required):

   Web: **Actions → forecast-operator → Run workflow**, branch `main`, choose
   `operation=status` or `operation=logs` (leave `target` blank). Or:

   ```sh
   gh workflow run forecast-operator.yml --ref main -f operation=status
   gh workflow run forecast-operator.yml --ref main -f operation=logs
   ```

   Read the JSON summary in the run's **Summary** tab. `status` checks all
   three units (`api`, `worker`, and `tunnel`, including
   `cloudflared-forecastd.service`) and reports each unit's `state`,
   `restarts`, active task count, `disabled`, and `reload_pending` flags.
   `logs` covers `api` (`fri-forecastd.service`) and `worker`
   (`fri-forecast-worker.service`) only (not the tunnel), reporting recent
   counts of error categories (`malformed`, `locked`, `traceback`, `http500`,
   etc.) over the last hour.

   If `logs` reports `malformed` or `dashboard-status` reports a `queue`
   integrity error (`db_corrupt`), **do not restart** — stop and escalate per
   [operator/README.md](operator/README.md).

2. **Restart a stopped unit** (uses the `production` environment; approve the
   deployment in **Review deployments** on the run page — any authorized
   reviewer may approve their own run):

   | Unhealthy unit | `forecast-operator` operation | Command |
   |---|---|---|
   | `fri-forecastd.service` | `start-api` | `gh workflow run forecast-operator.yml --ref main -f operation=start-api` |
   | `fri-forecast-worker.service` | `start-worker` | `gh workflow run forecast-operator.yml --ref main -f operation=start-worker` |
   | `cloudflared-forecastd.service` | `start-tunnel` | `gh workflow run forecast-operator.yml --ref main -f operation=start-tunnel` |

   Leave `target` blank for `start-api`, `start-worker`, and `start-tunnel`.
   `start-tunnel` requires `fri-forecastd.service` to be `active` and
   `cloudflared-forecastd.service` to be `inactive` (not `failed`), both with
   `reload_pending: false`.

3. **Verify recovery:**

   - Run `forecast-operator` with `operation=status` (`production-status`,
     read-only, no approval required) to confirm all three units (`api`,
     `worker`, and `tunnel` / `cloudflared-forecastd.service`) report
     `"state": "active"`. Note that `operation=verify` (which requires
     `production` approval) runs `status(inventory=False)` to perform a
     read-only check of the `production` operator key and covers `api` and
     `worker` only, omitting `cloudflared-forecastd.service`.
   - Run `dashboard-status` (`gh workflow run dashboard-status.yml`) and confirm
     the **Forecast service health** table and overall run are green.

For service architecture, configuration, and health-check details, see
[FORECAST_SERVICE.md](FORECAST_SERVICE.md). For full operator controls
(including `stop-*`, release switching, and offline SQLite recovery), see
[operator/README.md](operator/README.md).

### Break-glass SSH access and triage

Use direct SSH to `forecast-prod` only when the GitHub Actions workflows
cannot resolve an issue — for example, when `forecast-operator` `start-*`
fails, a systemd unit stays `failed`, disk space is low, or you need to
inspect raw logs or host configuration.

1. **Connect over GCP IAP** (requires an authorized Google account and SSH key
   on `forecast-prod`; substitute `<gcp-project>`, `<gcp-zone>`, and `<user>`
   from private ops configuration):

   ```sh
   gcloud auth login
   ```

   Add an IAP host entry to `~/.ssh/config` and connect with `ssh forecast-prod`:

   ```
   Host forecast-prod
     User <user>
     ProxyCommand gcloud compute start-iap-tunnel forecast-prod 22 --listen-on-stdin --project=<gcp-project> --zone=<gcp-zone> --quiet
   ```

   Or, if your Google account has GCE instance-admin or OS Login permissions
   (not granted to IAP-only accounts), connect directly with `gcloud compute ssh`:

   ```sh
   gcloud compute ssh <user>@forecast-prod --project=<gcp-project> --zone=<gcp-zone> --tunnel-through-iap
   ```

2. **Run read-only triage commands first:**

   ```sh
   systemctl status fri-forecastd.service fri-forecast-worker.service cloudflared-forecastd.service --no-pager
   systemctl cat <unit>
   journalctl -u <unit> -n 80 --no-pager
   journalctl -t dashboard-gate -n 50 --no-pager
   df -h / /srv
   ```

   Preserve the SQLite safety guardrail: if `queue.db` reports `malformed` or
   `db_corrupt`, **do not restart** the service — stop and follow offline
   recovery in [operator/README.md](operator/README.md).

3. **Standard unit or configuration recovery:**

   After fixing or removing a broken drop-in or configuration file:

   ```sh
   sudo systemctl daemon-reload
   sudo systemctl reset-failed <unit>
   sudo systemctl start <unit>
   systemctl status <unit> --no-pager
   ```

   Then verify end-to-end health from GitHub Actions:

   ```sh
   gh workflow run dashboard-status.yml
   ```

### Finish a run whose provider refused one model

AIRO, RSI and EEAI settle a refused model on their own: it is averaged over the
calls it finished when those answer everything, else dropped and the rest
reweighted (`packages/forecaster/README.md`). A run that failed for this reason before the
rule was deployed can be finished from what it saved, without asking the panel
again: `rsi_dashboard.run --resume RUN_DIRECTORY --saved-only`, or AIRO's
`code/run_unified.py --finish-refused RUN_ID`. Both refuse any other kind of
failure. Run them as the service user in the current release's environment, then
publish with `mode=publish-data`.

### When something fails

| What you see | What to do |
|---|---|
| Deploy fails in the `deploy` step with "the server command exited N" | The log gives the exit code only; the reason is on the server (`journalctl -t dashboard-gate`), so ask someone with server access if the cause is not one of the common ones: checks on the commit not green yet (wait, then run again), commit not on `main`, low disk. Run `dashboard-status` to confirm the previous release is still selected, then fix on `main` and deploy again. |
| Deploy or rollback fails with "could not reach the server, or the connection dropped" | See "If the connection drops" above. Run `dashboard-status` before retrying. |
| Deploy succeeds, `status` step fails with "selected release's code is X, expected Y" | The server is not on the commit you deployed. Run `dashboard-status`; if another deploy or a rollback ran in between, that explains it. Otherwise escalate. |
| Deploy succeeds, `status` unreadable or `public URL` step fails | The new release is selected but did not verify. Run `dashboard-status`; if the site is wrong, run `dashboard-rollback`. For AIRO and RSI the public URL check is liveness only (200 or a redirect passes; 401 and 403 fail, because that is what a broken public site answers); for EEAI, which is access-protected, 401 and 403 pass too. Only EEAI's deploy verifies that the served site is the new release. |
| Slack alert or red `dashboard-status`: `forecast-service:` unit inactive or `/v1/health` unreachable | See [Forecast service recovery](#forecast-service-recovery) above: inspect with `forecast-operator` (`status` / `logs`), then restart the stopped unit (`start-api`, `start-worker`, or `start-tunnel`) and re-run `dashboard-status`. If `logs` shows `malformed` or `queue` reports `db_corrupt`, do not restart; escalate. |
| Slack alert or red `dashboard-status`: a scheduled run `failed` at `publish FAILED` | Forecasts are saved. Fix the build on `main`, then deploy with mode `publish-data`. Do **not** rerun the paid forecast. |
| A scheduled run `missed`, `expired` or `interrupted` | Nothing is caught up automatically, by design. An interrupted paid run needs someone with server access to inspect it; do not start a replacement run. Record it and escalate (below). |
| `status unavailable` for every dashboard, or the step `wait for the server` fails or warns | The server is down, `sshd` is not running, or the key was removed. On the Tailscale route also: its Tailscale node is offline or was removed from the tailnet, or the tailnet policy no longer lets `tag:ci-dashboard` reach it. On the IAP route also: the tunnel did not open (the service account lost its role on the instance, the firewall rule for the IAP range was removed, the instance was renamed or moved to another zone, or `sshd` no longer listens on the VM's internal address). A deploy or rollback that stops at the wait step has changed nothing. Nothing in the workflows can fix this; escalate to someone with server access and a tailnet or GCP project admin. |
| The step `authenticate to GCP` fails | Google refused the job's identity: the workload identity provider, its attribute condition, or the service account binding (step 0e) was changed or deleted, or `GCP_WIF_PROVIDER` / `GCP_SERVICE_ACCOUNT` is wrong. Nothing was changed. A GCP project admin must repair it; the condition is the security boundary, so do not loosen it to make the step pass. |
| The step `open IAP tunnel` fails | `GCP_PROJECT`, `GCP_ZONE` or `GCP_INSTANCE` is missing, or `DASHBOARD_DEPLOY_PORT` is not a number. A tunnel that starts but cannot connect shows up at `wait for the server` instead. Nothing was changed. |
| A gate step fails at once with "could not reach the server" right after switching routes | The host key line for the new route is missing from `DASHBOARD_DEPLOY_KNOWN_HOSTS` (step 0e, "Cutover"). Nothing was changed. |
| The step `join the tailnet` fails | The Tailscale OAuth credential (`TS_OAUTH_CLIENT_ID`, `TS_OAUTH_SECRET`) is missing, revoked or no longer owns `tag:ci-dashboard`, or Tailscale is unavailable. Nothing was changed. Run again once; if it repeats, a tailnet admin must replace the credential ("Rotating or revoking" below). |
| `dashboard-probe` is red: "cannot be run: `MODEL` (…)" | The next forecast run would stop on that model. "did not answer the probe" or "its lab's model list could not be read": the provider's own error is on the server (`journalctl -t dashboard-gate`); run it again once in case the provider was briefly unavailable. "no single API model id spells its name" (the lab's id is not Epoch's name) or "it has no registry row, and another version of it already holds a seat": give it a hand row (`dashboards/airo/docs/model-set.md`), merge and deploy. |
| `dashboard-probe` fails with "the gate rejected the command" | The server's installed gate predates `probe`. See "Check that a newly ranked model can be called". |
| Storage `low` | Escalate; deploys and paid jobs will refuse to start below the free-space floor. |
| A public site was not updated after a transfer failure | `republish` resends the selected site without forecast calls. It is permitted by the gate but has no workflow yet; ask someone with the deploy key or server access to run `republish <dashboard>`. |

Things these workflows cannot do, on purpose: start a paid forecast run,
change schedules without a merged PR (edit `jobs.json`, merge, deploy), read
private logs, change keys or server configuration. Those need server access.

`smoke` makes no provider calls but takes the forecast lane lock while it
runs, so it can briefly delay a scheduled forecast run. Do not run it close
to a scheduled start.

**Escalation contacts:** _fill in before leave: primary, backup, and who holds
server access._

## One-time setup

Done once by someone with admin rights on the repository and a shell on
forecast-prod as the forecasting service account. Nothing here is committed;
keep host names and keys out of git.

### 0. Give the server its own `sshd` on a tailnet (read this first)

The gate only protects production if the key **cannot** get a normal shell.
That is true when the connection is authenticated by the server's own `sshd`
reading the service account's `authorized_keys`, where the `command=` and
`restrict` options live.

forecast-prod is a hosted VM whose normal SSH is terminated by the provider's
gateway. The gateway authenticates account-level keys, never consults
`authorized_keys`, and there is no `sshd` inside the VM by default; a key
registered with the gateway gets an unrestricted shell. So:

- **Do not add the deploy or status key to the provider gateway**, by any of
  its key-management commands.
- **Do not enable Tailscale SSH on the server** (`tailscale up --ssh`,
  `tailscale set --ssh`, or an `ssh` rule in the tailnet policy that names
  it). Tailscale SSH takes over port 22 on the server's tailnet address and
  authenticates with the tailnet policy instead of `authorized_keys`, so the
  forced command would not apply.

The route is: Tailscale on the server with the tag `tag:forecast-prod`;
OpenSSH inside the VM, listening only on the server's tailnet address,
keys only; a tailnet policy that lets `tag:ci-dashboard` reach
`tag:forecast-prod` on TCP 22 and nothing else; and an OAuth credential that
lets the workflows join as a temporary `tag:ci-dashboard` node. The server
commands below assume Debian or Ubuntu with systemd and **have not been run on
forecast-prod**; check each result as described.

**0a. Tailnet policy.** Choose the tailnet (see the leave checklist: it needs
a second admin). In the admin console under **Access controls**, define the
two tags and the one rule:

```jsonc
"tagOwners": {
  "tag:forecast-prod": ["autogroup:admin"],
  "tag:ci-dashboard":  ["autogroup:admin"],
},
"grants": [
  // CI may open the server's sshd port, nothing else.
  {"src": ["tag:ci-dashboard"], "dst": ["tag:forecast-prod"], "ip": ["tcp:22"]},
],
```

The policy denies by default, but a new tailnet starts with a rule that
allows everything to everything. Remove that rule (replace it with whatever
the tailnet's other devices need), or this restriction means nothing. No
other rule may have a destination that includes `tag:forecast-prod` or a
source that includes `tag:ci-dashboard` (`*` includes both), and there must be
no `ssh` rule for the server. If `sshd` will use another port, change `22`
here and set `DASHBOARD_DEPLOY_PORT` in step 6.

**0b. Tailscale on the server.** As an admin of the tailnet:

```sh
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --advertise-tags=tag:forecast-prod --accept-dns=false    # authenticate as a tailnet admin; never add --ssh
sudo tailscale set --ssh=false
tailscale ip -4                                         # the 100.x.y.z address used below
```

`--accept-dns=false` keeps Tailscale from replacing the server's resolver:
without it, joining can rewrite `/etc/resolv.conf` with the tailnet's DNS
settings, which changes name resolution for everything on the server. The
workflows reach the server by address, so nothing here needs the tailnet's
DNS. Compare `cat /etc/resolv.conf` before and after.

Key expiry is disabled by default for tagged devices; confirm in the admin
console (**Machines**) that the server shows the tag and "Expiry disabled",
so it does not drop off the tailnet during the leave.

**0c. `sshd` on the tailnet address only.** Write the configuration before
installing the package, because the package starts `sshd` at once. On a
container host (step 2a) the service account is `dashboard-gate`. Keep the
`AllowUsers` line free of anything but the account name: `sshd` may read a
`#` comment after it as further user patterns.

```sh
TSIP=$(tailscale ip -4)
sudo mkdir -p /etc/ssh/sshd_config.d
sudo tee /etc/ssh/sshd_config.d/00-dashboard-gate.conf > /dev/null <<EOF
ListenAddress $TSIP
PasswordAuthentication no
KbdInteractiveAuthentication no
AuthenticationMethods publickey
PermitRootLogin no
AllowUsers <service account>
EOF
sudo apt-get install -y openssh-server

# Start after Tailscale, and keep retrying if the address is not up yet at boot.
sudo mkdir -p /etc/systemd/system/ssh.service.d
sudo tee /etc/systemd/system/ssh.service.d/tailnet.conf > /dev/null <<'EOF'
[Unit]
After=tailscaled.service
Wants=tailscaled.service
[Service]
Restart=always
RestartSec=5
RestartPreventExitStatus=
EOF
sudo systemctl daemon-reload
sudo systemctl restart ssh
```

Some hosted VM images ship `openssh-server` already installed but switched
off: `systemctl is-enabled ssh.service ssh.socket` prints `masked`, and
`/etc/ssh` has no `ssh_host_*_key` files. `apt-get install` then starts
nothing. After writing the two files above, create the host keys, check the
configuration, and unmask the service only; leave `ssh.socket` masked, because
the socket unit can listen on every address:

```sh
sudo ssh-keygen -A                       # creates the missing host keys, keeps existing ones
sudo sshd -t                             # must print nothing
sudo systemctl unmask ssh.service
# Links left from when the socket unit was enabled; remove them if present.
sudo rm -f /etc/systemd/system/ssh.service.requires/ssh.socket \
           /etc/systemd/system/sockets.target.wants/ssh.socket
sudo systemctl daemon-reload
sudo systemctl enable --now ssh.service
```

The `rm` matters on Ubuntu 24.04. The socket unit declares itself required by
`ssh.service`, and masking it leaves that link in place, so without the `rm`
the last command fails with "Unit ssh.socket is masked". Removing the two
links lets the service run on its own and listen only where `ListenAddress`
says. Do not unmask the socket to get past the error:
`systemctl is-enabled ssh.socket` must still print `masked` afterwards.

Check, and do not continue until all three hold:

```sh
sudo sshd -T | grep -iE '^(listenaddress|passwordauthentication|authenticationmethods|allowusers)'
sudo ss -ltnp | grep ':22 '      # exactly one listener, on the 100.x.y.z address
systemctl is-active ssh.socket   # must not be "active"
```

If `ssh.socket` is active (newer Ubuntu releases start `sshd` from a socket
unit that may listen on every address), run
`sudo systemctl disable --now ssh.socket && sudo systemctl enable --now ssh.service`
and check again. If the host runs a firewall, also allow TCP 22 on the
`tailscale0` interface only (for `ufw`:
`sudo ufw allow in on tailscale0 to any port 22 proto tcp`). The provider
gateway's SSH is untouched and remains the operators' way in.

`sshd` can only bind the tailnet address once Tailscale is up, which is what
the unit override is for. That boot path is the least tested part of this
route: at the next reboot (or a planned one while no job is running), confirm
`ss -ltnp` again and that `dashboard-status` is green.

**0d. OAuth credential for the workflows.** In the Tailscale admin console:
**Settings → Trust credentials → Credential → OAuth**, scope **Auth Keys:
Write** (`auth_keys`) and nothing else, tag `tag:ci-dashboard`, **Generate
credential**. Copy the client ID and secret (the secret is shown once) for
step 6. The credential can only add devices tagged `tag:ci-dashboard`; it
cannot read or change the policy. Note any expiry the console shows for it in
the leave checklist.

The workflows use the official `tailscale/github-action`, pinned to a commit.
Its nodes are ephemeral: the action logs out when the job ends and the
tailnet removes the node; one whose job was killed is removed automatically
after it has been offline for a while (currently 30 to 60 minutes).

### 0e. The other route: GCP IAP (only if forecast-prod is a Compute Engine VM)

Skip this unless the server is a GCE instance. It replaces 0a, 0b and 0d
(Tailscale); the warnings at the top of step 0 and steps 1 to 5 apply
unchanged. The job runs `gcloud compute start-iap-tunnel`, which listens on
`127.0.0.1:2222` on the runner and forwards to the server's `sshd`; the gate
commands then go through that local port.

Two ports are involved and they are separate settings. `DASHBOARD_DEPLOY_PORT`
is the port `sshd` listens on **on the server** (22 unless you changed it),
on both routes. The runner's local port is fixed at 2222 by
`gate_iap_tunnel.sh` and is not configured anywhere in GitHub.

**`sshd` must listen on the VM's internal address.** IAP delivers the
connection to the VM's primary internal IP, from `35.235.240.0/20`. An `sshd`
bound only to a tailnet address (0c as written) never sees it. In
`/etc/ssh/sshd_config.d/00-dashboard-gate.conf`, use the internal address in
place of, or as a second line beside, the tailnet one; everything else in 0c
(keys only, `AllowUsers`, the unit override, disabling the socket unit) stays:

```sh
INTERNAL=$(curl -s -H 'Metadata-Flavor: Google' \
  http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/ip)
# In 00-dashboard-gate.conf:   ListenAddress <that address>
# The After=/Wants=tailscaled lines of the unit override are only needed if a tailnet ListenAddress remains.
sudo sshd -t && sudo systemctl restart ssh && sudo ss -ltnp | grep sshd
```

Never use `ListenAddress 0.0.0.0`. The firewall below is then the only thing
between this `sshd` and the internet, so check it from outside.

**Firewall.** Allow the IAP range to reach that one port on this one
instance, and make sure nothing allows the internet in. A new project's
`default` network has a `default-allow-ssh` rule open to `0.0.0.0/0`: delete
it, or confirm it does not apply to this instance.

```sh
P=<project>; Z=<zone>; I=forecast-prod; PORT=22
gcloud compute instances add-tags "$I" --project "$P" --zone "$Z" --tags dashboard-gate
gcloud compute firewall-rules create allow-iap-to-dashboard-gate --project "$P" --network <network> \
  --direction=INGRESS --action=allow --rules=tcp:$PORT \
  --source-ranges=35.235.240.0/20 --target-tags=dashboard-gate
gcloud compute firewall-rules list --project "$P" --format='table(name,sourceRanges.list(),allowed[].map().firewall_rule().list(),targetTags.list())'
```

From a machine outside Google, `nc -vz <the VM's external address> 22` must
time out.

**Who may open a tunnel: the workload identity provider's condition.** This is
the security boundary of the route. Anyone on GitHub can obtain an OIDC token
from GitHub's issuer; the attribute condition is what admits this
repository's `main`-branch jobs in the two environments and nobody else. A
pool or provider without a condition, or with one that only checks the
organisation, lets other repositories' workflows act as the service account.

```sh
NUM=$(gcloud projects describe "$P" --format='value(projectNumber)')
REPO=forecastingresearch/automated-forecasting-monorepo
gcloud iam workload-identity-pools create github-actions --project "$P" --location global
gcloud iam workload-identity-pools providers create-oidc github --project "$P" --location global \
  --workload-identity-pool github-actions \
  --issuer-uri https://token.actions.githubusercontent.com \
  --attribute-mapping 'google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref,attribute.environment=assertion.environment' \
  --attribute-condition "assertion.repository == '$REPO' && assertion.ref == 'refs/heads/main' && assertion.environment in ['production', 'production-status']"

# The service account the jobs act as. It gets no project-level role.
gcloud iam service-accounts create github-dashboard-gate --project "$P"
SA=github-dashboard-gate@$P.iam.gserviceaccount.com
gcloud iam service-accounts add-iam-policy-binding "$SA" --project "$P" \
  --role roles/iam.workloadIdentityUser \
  --member "principalSet://iam.googleapis.com/projects/$NUM/locations/global/workloadIdentityPools/github-actions/attribute.repository/$REPO"
```

Read the condition back and keep it in the leave checklist:
`gcloud iam workload-identity-pools providers describe github --project "$P" --location global --workload-identity-pool github-actions --format='value(attributeCondition)'`.
All three parts must be there. `assertion.repository_id == '<numeric id>'`
(from `gh api repos/$REPO --jq .id`) may be used in place of the name; it
survives a rename and cannot be claimed by a repository created later under
the same name. The environments' own `main`-only rule (step 6a) still applies
on GitHub's side; the condition repeats it on Google's.

**What the service account may do: one tunnel, to one instance.**

- `roles/iap.tunnelResourceAccessor` **on the instance, not on the project.**
  In the console: **Security → Identity-Aware Proxy → SSH and TCP resources**,
  select the instance only, **Add principal**, the service account, role
  **IAP-secured Tunnel User**. (The API equivalent is `setIamPolicy` on
  `projects/<number>/iap_tunnel/zones/<zone>/instances/<instance>`.) Granted
  on the project, the same role would open a tunnel to every VM in it. Adding
  the condition `destination.port == 22` (your `sshd` port) limits it to that
  port.
- Permission to look the instance up, which `gcloud compute start-iap-tunnel`
  does before connecting: `compute.instances.get` and
  `compute.instances.list`. Put the two in a custom role and grant that; the
  ready-made `roles/compute.viewer` also works but lets the account read the
  whole project's Compute configuration.
- Nothing else. In particular not `roles/compute.osLogin`,
  `roles/compute.instanceAdmin` or `roles/iam.serviceAccountUser`: those are
  for `gcloud compute ssh`, which would add its own key to the VM and bypass
  the forced command. The workflows never run `gcloud compute ssh`.

Check with `gcloud projects get-iam-policy "$P" --flatten='bindings[].members' --filter="bindings.members:$SA" --format='table(bindings.role)'`:
it must show no `iap.` role and nothing broader than the lookup role.

**Host key under IAP.** Through the tunnel the job connects to `127.0.0.1`,
so the key cannot be pinned by address. `gate_ssh.sh` looks it up under the
fixed name `forecast-prod` instead. On the server, from your admin session
(which is how you know the key is the server's), print the line and add it to
`known_hosts.pin` in step 5; the second name covers OpenSSH versions that
include the port in the lookup:

```sh
printf 'forecast-prod,[forecast-prod]:2222 %s\n' "$(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)"
```

`known_hosts.pin` may hold both this line and the tailnet line from step 5.
Under IAP only the account name of `DASHBOARD_DEPLOY_HOST` is used; its host
part is ignored. So an existing `<service account>@<100.x.y.z>` value works
on both routes, and an installation that only ever uses IAP sets
`<service account>@forecast-prod`.

Steps 4 and 5 (prove the gate, pin the key) are done over the route you will
use. For IAP, from a trusted machine signed in to gcloud as a project admin:
`gcloud compute start-iap-tunnel forecast-prod 22 --local-host-port=127.0.0.1:2222 --project "$P" --zone "$Z"`,
then run step 4's commands with `HOST=<service account>@127.0.0.1` and
`-p 2222 -o HostKeyAlias=forecast-prod -o UserKnownHostsFile=known_hosts.pin`.

**Cutover from Tailscale to IAP, in this order.** The route is chosen by
which secrets exist, in all four workflows at once, so each step below leaves
the current route working until the last one:

1. Server and GCP: `sshd` also listens on the internal address (keep the
   tailnet `ListenAddress` for now), firewall rule, provider with its
   condition, service account and its two grants.
2. Append the `forecast-prod` host key line to `DASHBOARD_DEPLOY_KNOWN_HOSTS`
   in **both** environments, keeping the tailnet line. Leave
   `DASHBOARD_DEPLOY_HOST` and `DASHBOARD_DEPLOY_PORT` as they are. Run
   `dashboard-status`: still green over Tailscale.
3. Set the five `GCP_*` secrets in `production-status` only (6b). Run
   `dashboard-status` by hand: it now uses IAP (the steps `authenticate to
   GCP` and `open IAP tunnel` run, `join the tailnet` is skipped). If it
   fails, delete `GCP_WIF_PROVIDER` from that environment and it is back on
   Tailscale.
4. Set the same five in `production`, then run `dashboard-probe` with
   `dry_run` (or a `keep-publication` deploy of the current commit).
5. Only after both have been green for a few days: delete `TS_OAUTH_*` from
   both environments, revoke the Tailscale credential, remove the tailnet
   `ListenAddress` and the tailnet line from the pinned hosts.

To go back at any point before step 5, delete `GCP_WIF_PROVIDER` from the
environment: with any of the five missing, the Tailscale route is used.

### 1. Create the two keys

On a trusted machine, in a temporary directory:

```sh
ssh-keygen -t ed25519 -N '' -C dashboard-deploy -f dashboard-deploy
ssh-keygen -t ed25519 -N '' -C dashboard-status -f dashboard-status
```

### 2. Install the gate on forecast-prod

Copy the gate from the live release to a root-owned path, so that a deploy
cannot change what the key is allowed to do:

```sh
sudo install -D -o root -g root -m 0755 \
  /path/to/airo/root/current/code/packages/ops/deploy_gate.py \
  /usr/local/lib/fri-dashboards/deploy_gate.py
```

Reinstall it the same way after a reviewed change to `deploy_gate.py`. The
installed copy, not the repository, decides what the server sends back: an
older installed gate that streams the launcher's output is still safe to use
with these workflows (they never print what they capture), but only the
current one logs failure output to the system log.

### 2a. If the dashboards run in a container on the server

Skip this step when `dashboardctl` runs directly on the server as the service
account. Use it when the releases, the scheduler and the launcher are inside
a `systemd-nspawn` container on the server (`machinectl list` shows it) and
the server itself has no `/usr/local/bin/dashboardctl`. `sshd` and the gate
then run on the server, outside the container, and
[`dashboardctl_container.py`](dashboardctl_container.py) carries each request
in:

```
sshd (tailnet only) -> dashboard-gate account -> deploy_gate.py -> /usr/local/bin/dashboardctl
  -> sudo (that one path) -> systemd-run --machine=<container> --uid=<guest user> -- <launcher> DASHBOARD COMMAND [OPTIONS]
```

The bridge accepts only what the gate can produce (three dashboards, five
commands, their fixed options) and checks it again as root, because the
sudoers entry allows that one path with any arguments. It passes an argument
list all the way; no shell reads the request on the server or in the
container. The process in the container runs as the unprivileged guest user.

**A dedicated account.** Do not reuse an account whose login shell enters the
container or does anything else on its own: `sshd` runs the forced command
through the account's login shell, so such a shell would run the gate's
command line somewhere the gate was never checked. Create one with a plain
shell, no password and no other rights:

```sh
sudo useradd --system --home-dir /var/lib/dashboard-gate --no-create-home --shell /bin/sh dashboard-gate
sudo usermod -p '*' dashboard-gate        # no password can match; unlike a locked account, key login still works
sudo install -d -o root -g root -m 0755 /var/lib/dashboard-gate /var/lib/dashboard-gate/.ssh
```

The home directory and `.ssh` belong to root, so the account cannot add keys
or change its own forced command.

**The bridge and where the container is.** The release inside the container
is writable by the guest user, so do not install root-run code from it. Copy
`deploy_gate.py` (step 2) and the bridge from a clean checkout of `main` on a
trusted machine, and compare `sha256sum` on both sides:

```sh
sudo install -D -o root -g root -m 0755 dashboardctl_container.py /usr/local/bin/dashboardctl
sudo install -d -o root -g root -m 0755 /etc/dashboard-gate
sudo tee /etc/dashboard-gate/container.json > /dev/null <<'JSON'
{"machine": "<container>", "user": "<guest user>", "launcher": "<absolute path of the launcher inside the container>"}
JSON
sudo chmod 0644 /etc/dashboard-gate/container.json
```

`launcher` is the command the scheduler's account uses inside the container
as `dashboardctl`: it must take `DASHBOARD COMMAND [OPTIONS]` and already set
the private configuration (`DASHBOARD_CONFIG_DIR`, proxy settings). The bridge
refuses to run if the file is not root's, is writable by anyone else, or
holds anything but those three values. They are installation details and stay
out of git.

**One sudo rule.** Write it to a temporary file, check it, then install it:

```sh
echo 'dashboard-gate ALL=(root) NOPASSWD: /usr/local/bin/dashboardctl' > dashboard-gate.sudoers
sudo visudo -cf dashboard-gate.sudoers    # must print "parsed OK"
sudo install -o root -g root -m 0440 dashboard-gate.sudoers /etc/sudoers.d/dashboard-gate
sudo -l -U dashboard-gate                 # must list /usr/local/bin/dashboardctl and nothing else
```

**Check it before any key exists**, from your own shell on the server. Only
`status` is used; it changes nothing:

```sh
sudo -u dashboard-gate /usr/local/bin/dashboardctl airo status | head -5       # JSON
sudo -u dashboard-gate /usr/local/bin/dashboardctl airo tick; echo "exit $?"    # "refused", exit 2
sudo -u dashboard-gate sudo -n /usr/bin/id; echo "exit $?"                      # must fail: a password is required
sudo -u dashboard-gate env SSH_ORIGINAL_COMMAND='status all' \
  /usr/bin/python3 /usr/local/lib/fri-dashboards/deploy_gate.py --allow status | head -5   # JSON for all three
```

In this layout the gate's audit log (`journalctl -t dashboard-gate`) and the
`sudo` log are on the server; job logs and releases are inside the container.
After a reviewed change to either file, reinstall it the same way.

### 3. Authorize the keys

Append two lines to `~/.ssh/authorized_keys` of the forecasting service
account (each is one line; paste the matching `.pub` contents at the end). On
a container host (step 2a) the account is `dashboard-gate` and the file is
`/var/lib/dashboard-gate/.ssh/authorized_keys`, owned by root with mode 0644:

```
command="/usr/bin/python3 /usr/local/lib/fri-dashboards/deploy_gate.py",restrict ssh-ed25519 AAAA… dashboard-deploy
command="/usr/bin/python3 /usr/local/lib/fri-dashboards/deploy_gate.py --allow status",restrict ssh-ed25519 AAAA… dashboard-status
```

`restrict` disables port, agent and X11 forwarding, PTY allocation and
`~/.ssh/rc`. Options after the script path are fixed here and cannot be set
by the client:

- `--dashboardctl PATH` if the launcher is not `/usr/local/bin/dashboardctl`
  (on a container host it is, and is the bridge from step 2a).
  It must be on a path the service account's non-interactive SSH session can
  run, with the same private configuration the scheduler uses
  (`DASHBOARD_CONFIG_DIR`, toolchain `PATH` from each runtime config).
- `--allow status` makes a key read-only.
- `--dashboards eeai,rsi` limits a key to some dashboards, if they ever live
  on separate hosts (then install the gate and a key per host).

### 4. Prove the gate is enforced (go/no-go)

Run these over the tailnet, against the server's own `sshd`, never through the
provider gateway. The trusted machine must be on the tailnet, and the policy
from 0a does not let it reach the server, so add one temporary rule for the
test (your own login as `src`) and remove it in step 5:

```jsonc
{"src": ["<your tailnet login>"], "dst": ["tag:forecast-prod"], "ip": ["tcp:22"]},
```

With `HOST` set to `<service account>@<100.x.y.z>` (`dashboard-gate@…` on a
container host):

```sh
ssh -i dashboard-deploy -o IdentitiesOnly=yes "$HOST" id            # must print "dashboard-gate: rejected"
ssh -i dashboard-deploy -o IdentitiesOnly=yes "$HOST"               # must be rejected, no shell
ssh -i dashboard-deploy -o IdentitiesOnly=yes "$HOST" 'status airo; id'   # must be rejected
ssh -i dashboard-status -o IdentitiesOnly=yes "$HOST" rollback airo # must be rejected (read-only key)
ssh -o IdentitiesOnly=yes -o IdentityAgent=none -o PubkeyAuthentication=no "$HOST" id   # must fail: "Permission denied (publickey)"
ssh -i dashboard-status -o IdentitiesOnly=yes "$HOST" status all    # must print JSON for airo, eeai, rsi
ssh -i dashboard-deploy -o IdentitiesOnly=yes "$HOST" smoke airo --run-id gate-install   # no provider calls
```

If any of the first four runs a command or opens a shell, or the fifth gets
in without a key (Tailscale SSH is answering instead of `sshd`), remove the
lines from `authorized_keys` and go back to step 0. Do not store the keys in
GitHub.

### 5. Pin the host key, then close the test route

On forecast-prod, print the fingerprint: `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`.
From the trusted machine, capture the key over the tailnet and check that the
fingerprint matches before trusting it. Scan the same address that will go in
`DASHBOARD_DEPLOY_HOST`, because the pinned line is matched by it:

```sh
ssh-keyscan -t ed25519 <100.x.y.z> > known_hosts.pin     # add -p <port> if not 22
ssh-keygen -lf known_hosts.pin
```

Now remove the temporary rule from step 4 from the tailnet policy and confirm
the route is closed to everything but CI: from the trusted machine,
`ssh -o ConnectTimeout=10 "$HOST" id` must time out, and from a machine that
is not on the tailnet, port 22 on the server's public address must not reach
this `sshd`.

### 6. Configure GitHub

Two environments hold everything. Nothing is stored as a repository secret:
this repository is public, and a repository secret can be read by a workflow
on any branch that someone with write access pushes.

| Environment | Used by | Branches | Required reviewers | Secrets |
|---|---|---|---|---|
| `production` | `dashboard-deploy`, `dashboard-rollback` | `main` only | owner and one coworker, self-approval allowed | `DASHBOARD_DEPLOY_SSH_KEY`, `DASHBOARD_DEPLOY_HOST`, `DASHBOARD_DEPLOY_KNOWN_HOSTS`, `TS_OAUTH_CLIENT_ID`, `TS_OAUTH_SECRET` |
| `production-status` | `dashboard-status` | `main` only | none, so the four-hourly run is unattended | `DASHBOARD_STATUS_SSH_KEY`, `DASHBOARD_DEPLOY_HOST`, `DASHBOARD_DEPLOY_KNOWN_HOSTS`, `TS_OAUTH_CLIENT_ID`, `TS_OAUTH_SECRET`, `DASHBOARD_OPS_SLACK_WEBHOOK` (optional) |

On the IAP route (0e) each environment holds `GCP_WIF_PROVIDER`,
`GCP_SERVICE_ACCOUNT`, `GCP_PROJECT`, `GCP_ZONE` and `GCP_INSTANCE` in place
of the two `TS_OAUTH_*` secrets.

Do the three parts in this order. **An environment must have its `main`-only
branch rule before it holds a secret**: an environment without the rule hands
its secrets to a job on any branch. **`main` must have its ruleset before
then too**: the environments trust whatever is on `main`, so until direct
pushes are blocked, anyone with write access can put a workflow there.

#### 6a. Protect `main` and create the environments

As a repository admin.

**Protect `main` first.** This ruleset makes a pull request with passing
tests the only way to change `main`. It blocks direct pushes, force pushes
and deleting the branch, and nobody is exempt:

```sh
R=forecastingresearch/automated-forecasting-monorepo

gh api -X POST "repos/$R/rulesets" --input - <<'JSON'
{
  "name": "main",
  "target": "branch",
  "enforcement": "active",
  "bypass_actors": [],
  "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
  "rules": [
    {"type": "deletion"},
    {"type": "non_fast_forward"},
    {
      "type": "pull_request",
      "parameters": {
        "required_approving_review_count": 0,
        "dismiss_stale_reviews_on_push": false,
        "require_code_owner_review": false,
        "require_last_push_approval": false,
        "required_review_thread_resolution": false
      }
    },
    {
      "type": "required_status_checks",
      "parameters": {
        "strict_required_status_checks_policy": false,
        "required_status_checks": [
          {"context": "test (py3.11)", "integration_id": 15368},
          {"context": "test (py3.12)", "integration_id": 15368},
          {"context": "test (py3.13)", "integration_id": 15368},
          {"context": "reproduce", "integration_id": 15368}
        ]
      }
    }
  ]
}
JSON
```

Run the `POST` once; to change the ruleset later, edit it under **Settings →
Rules → Rulesets** or `PUT` the same body to `repos/$R/rulesets/<id>`. Check
it:

```sh
gh api "repos/$R/rules/branches/main" --jq '[.[].type] | sort'
gh api "repos/$R/rulesets" --jq '.[] | {id, name, enforcement}'
```

The first must print exactly `deletion`, `non_fast_forward`, `pull_request`
and `required_status_checks`; it lists only rules that are being enforced on
`main`. The second must show the `main` ruleset with `"enforcement":
"active"`. As a last check, a direct push must be rejected. Use an empty
commit, so that nothing changes if the ruleset turns out not to work and the
push is accepted: on an up-to-date local `main`, run
`git commit --allow-empty -m "ruleset check"`, then `git push origin HEAD:main`,
then `git reset --hard origin/main`.

What this means from then on:

- **Everyone lands changes through a pull request**: people, coding agents
  and repository admins alike. `git push origin main` is refused. Nothing in
  this repository pushes to its own `main`; `publish_public.sh` pushes to a
  different repository.
- The four required checks are the jobs of
  [`test.yml`](../../.github/workflows/test.yml), which runs on every pull
  request. `15368` is the GitHub Actions app, so a status of the same name
  posted by anything else does not count. **If a job in `test.yml` is renamed
  or a Python version is added or dropped, update the ruleset in the same
  change**, or every pull request waits for a check that never reports. A
  test in `packages/ops/tests` compares this list with `test.yml`.
- No approving review is required (`required_approving_review_count` is 0).
  The owner's and the agents' pull requests come from one account, which
  GitHub does not let approve its own pull request, so requiring one would
  stop all merges during a leave. The ruleset therefore guarantees a pull
  request, a public record and green tests, not a second person. Raise the
  count to 1 once two people review regularly.
- Only a repository admin can change or disable the ruleset. That is also the
  way out in an emergency: set its enforcement to **Disabled**, do the fix,
  and set it back to **Active**.

**Then create the environments.** Each `PUT` sets the whole environment
configuration, so the reviewers and the branch policy go in together:

```sh
# production: main only, two reviewers, either may approve their own run.
OWNER_ID=$(gh api users/<owner login> --jq .id)
COWORKER_ID=$(gh api users/<coworker login> --jq .id)
gh api -X PUT "repos/$R/environments/production" --input - <<EOF
{
  "prevent_self_review": false,
  "reviewers": [{"type": "User", "id": $OWNER_ID}, {"type": "User", "id": $COWORKER_ID}],
  "deployment_branch_policy": {"protected_branches": false, "custom_branch_policies": true}
}
EOF
gh api -X POST "repos/$R/environments/production/deployment-branch-policies" -f name=main -f type=branch

# production-status: main only, no reviewers and no wait timer.
gh api -X PUT "repos/$R/environments/production-status" --input - <<'EOF'
{
  "wait_timer": 0,
  "reviewers": [],
  "deployment_branch_policy": {"protected_branches": false, "custom_branch_policies": true}
}
EOF
gh api -X POST "repos/$R/environments/production-status/deployment-branch-policies" -f name=main -f type=branch
```

If a `POST` is refused because `main` is already listed (for instance when
this is repeated), that is fine. Check both environments before going on:

```sh
for E in production production-status; do
  echo "== $E"
  gh api "repos/$R/environments/$E" --jq '.deployment_branch_policy, (.protection_rules[] | {type, prevent_self_review, reviewers: [.reviewers[]?.reviewer.login]})'
  gh api "repos/$R/environments/$E/deployment-branch-policies" --jq '[.branch_policies[].name]'
done
```

Both must show `"custom_branch_policies": true` and exactly `["main"]`.
`production` must also show a `required_reviewers` rule naming the two people
with `prevent_self_review` false. `production-status` must show no
`required_reviewers` and no `wait_timer` rule, or the scheduled run will sit
waiting for a click.

Web, instead: **Settings → Environments → New environment** (or the existing
name). Under **Deployment branches and tags** choose **Selected branches and
tags** and add `main`. For `production` only, tick **Required reviewers**, add
the two people, leave **Prevent self-review** unticked, **Save protection
rules**.

#### 6b. Store the secrets

Each command names its environment with `--env`. Never run `gh secret set` for
these names without it.

```sh
# production: deploy, rollback and probe.
gh secret set DASHBOARD_DEPLOY_SSH_KEY     --repo "$R" --env production < dashboard-deploy
gh secret set DASHBOARD_DEPLOY_HOST        --repo "$R" --env production --body '<service account>@<100.x.y.z>'   # IAP only: '<service account>@forecast-prod' (0e)
gh secret set DASHBOARD_DEPLOY_KNOWN_HOSTS --repo "$R" --env production < known_hosts.pin
# Route option A (GCP IAP + GitHub OIDC, step 0e). Setting all five switches every workflow that
# uses this environment to IAP; read "Cutover" in 0e before setting them on a working installation.
gh secret set GCP_WIF_PROVIDER             --repo "$R" --env production --body 'projects/<num>/locations/global/workloadIdentityPools/github-actions/providers/github'
gh secret set GCP_SERVICE_ACCOUNT          --repo "$R" --env production --body 'github-dashboard-gate@<project>.iam.gserviceaccount.com'
gh secret set GCP_PROJECT                  --repo "$R" --env production --body '<project>'
gh secret set GCP_ZONE                     --repo "$R" --env production --body '<zone>'
gh secret set GCP_INSTANCE                 --repo "$R" --env production --body 'forecast-prod'
# Route option B (Tailscale, steps 0a to 0d):
gh secret set TS_OAUTH_CLIENT_ID           --repo "$R" --env production          # paste the OAuth client ID from 0d when prompted
gh secret set TS_OAUTH_SECRET              --repo "$R" --env production          # paste the OAuth client secret when prompted

# production-status: the read-only check. Same host, host key and route credential; its own SSH key.
gh secret set DASHBOARD_STATUS_SSH_KEY     --repo "$R" --env production-status < dashboard-status
gh secret set DASHBOARD_DEPLOY_HOST        --repo "$R" --env production-status --body '<service account>@<100.x.y.z>'   # IAP only: '<service account>@forecast-prod'
gh secret set DASHBOARD_DEPLOY_KNOWN_HOSTS --repo "$R" --env production-status < known_hosts.pin
# Route option A (GCP IAP + GitHub OIDC, step 0e):
gh secret set GCP_WIF_PROVIDER             --repo "$R" --env production-status --body 'projects/<num>/locations/global/workloadIdentityPools/github-actions/providers/github'
gh secret set GCP_SERVICE_ACCOUNT          --repo "$R" --env production-status --body 'github-dashboard-gate@<project>.iam.gserviceaccount.com'
gh secret set GCP_PROJECT                  --repo "$R" --env production-status --body '<project>'
gh secret set GCP_ZONE                     --repo "$R" --env production-status --body '<zone>'
gh secret set GCP_INSTANCE                 --repo "$R" --env production-status --body 'forecast-prod'
# Route option B (Tailscale):
gh secret set TS_OAUTH_CLIENT_ID           --repo "$R" --env production-status   # same client ID
gh secret set TS_OAUTH_SECRET              --repo "$R" --env production-status   # same client secret
gh secret set DASHBOARD_OPS_SLACK_WEBHOOK  --repo "$R" --env production-status   # optional; paste the webhook URL when prompted

# Check: no DASHBOARD_*, GCP_*, or TS_OAUTH_* secrets at repository level.
gh secret list --repo "$R" --env production
gh secret list --repo "$R" --env production-status
gh secret list --repo "$R"
```

If the last list shows any `DASHBOARD_*`, `GCP_*` or `TS_OAUTH_*` name (left from an
earlier setup), delete it with `gh secret delete NAME --repo "$R"`. An
environment secret takes precedence over a repository secret of the same
name, so a leftover copy changes nothing on `main` but is readable from any
branch.

On the Tailscale route, use the server's tailnet IP in
`DASHBOARD_DEPLOY_HOST` rather than its tailnet name, so the route does not
depend on DNS settings on the runner. On the IAP route only the account name
before the `@` is used: the job always connects to the tunnel's local end, and
the host key is matched under the name `forecast-prod` (0e). The `GCP_*`
values are identifiers, not credentials, but they are kept as environment
secrets so the logs mask them and no other branch can read which project and
instance production is. The
Slack webhook is in `production-status` only, because only `dashboard-status`
posts alerts.

#### 6c. Set the variables

Not secret: the sites are public, and the port is 22 unless changed. They
stay at repository level so all three workflows read one copy.

```sh
gh variable set DASHBOARD_PUBLIC_URL_AIRO --repo "$R" --body 'https://…'
gh variable set DASHBOARD_PUBLIC_URL_EEAI --repo "$R" --body 'https://…'
gh variable set DASHBOARD_PUBLIC_URL_RSI  --repo "$R" --body 'https://…'
gh variable set DASHBOARD_DEPLOY_PORT     --repo "$R" --body '22'   # only if not 22
```

`DASHBOARD_DEPLOY_PORT` is the port `sshd` listens on on the server, on both
routes. It is never the local port of the IAP tunnel.

The public URL check (`public_url_check.sh`) accepts HTTP 200 or a redirect
for AIRO and RSI, and additionally 401 and 403 for EEAI, which is
access-protected. A public dashboard answering 401 or 403 fails the run.
An attempt that gets no answer at all, or a 408, 429 or 5xx, is tried again
(three retries, five seconds apart), so a site that blinks right after a
deploy does not fail the run. If the step still ends `HTTP none`, its log
says why without naming the site: curl's exit code and what it means (DNS
lookup, connect, TLS, timeout, dropped connection), and for each attempt the
seconds until DNS, TCP and TLS were done, where 0 means that stage was never
reached. The deploy itself is finished by then; check the site by hand and
re-run `dashboard-status.yml` rather than deploying again.

#### Before this setup is done

The scheduled and manual checks both fail at `configured?` before connecting
if the status key, host, pinned host key or a complete route (IAP or Tailscale)
is missing. This keeps a loss of credentials visible in Actions. If the
environment does not exist yet, GitHub can create an empty one on first use.

An environment that GitHub created this way has **no branch rule**, and
anyone with write access can cause one to be created by naming it in a
workflow on a branch. That is harmless while it is empty, and it is the reason
6a comes before 6b. Only repository admins can change an environment's rules
or secrets.

A manual `dashboard-deploy` or `dashboard-rollback` before setup fails at the
tailnet step with nothing changed. Before 6a it also starts without waiting
for an approval, because an automatically created `production` has no
reviewers.

#### Monitoring dashboard status

The external Chief of Staff (COS) watcher polls completed `dashboard-status` runs every 15
minutes. It reads the failed `status` step's public report, or the failed
step name if setup prevented a report. It routes unreachable hosts, unhealthy
storage and setup failures to the operations inbox and deduplicates repeated
incidents. A separate watchdog checks for stale runs and polling failures.
No phone push is sent by this workflow.

If the watcher is offline, check **Actions → dashboard-status** directly.
Inspect the failed step for setup errors or the Summary for dashboard problems.
Review intervening failures after an outage, since only the latest run triggers
new work. The optional Slack webhook only covers failures of the status step.

#### The Deployments list

GitHub records a deployment each time a job uses an environment. The
repository's **Deployments** page (and the "Deployments" box on its front
page) therefore gains a `production-status` entry every four hours, about six
a day, plus one for each manual status run, including failed checks. They
are records only: nothing is deployed, and a red status run shows there as a
failed deployment. Real changes are the entries under `production`; filter the
page by environment to see only those. (The workflow syntax has
`deployment: false` to use an environment without a record. It is not used
here because it has not been checked that the branch rule still applies with
it.)

#### Production approvers

The `production` environment has two required reviewers: the repository owner
and one coworker. One approval is enough, and **Prevent self-review is left
off**, so either of them may approve a run they started. This is the owner's
decision: during a leave one person must be able to deploy or roll back
alone. What the approval then adds is that nobody else with write access can
deploy, and that each deploy takes a deliberate second click on a page that
shows the pinned commit. It is not a two-person rule.

Plan: environments, required reviewers and deployment branch rules are
available on public repositories on every GitHub plan, which covers this
repository. If the repository were made private on a Free plan, GitHub would
ignore the protection rules and environment secrets; on a Pro or Team plan it
would keep the branch rules but not the required reviewers. Reviewers need at
least read access; both have write. Repository
admins can bypass the approval by default (**Allow administrators to bypass
configured protection rules**); leave that on unless the owner decides
otherwise, since it is the fallback if both approvers are unavailable.

#### Where the secrets live, and what that risks

No workflow on a branch other than `main` can read any of these secrets, and
neither can a pull request from a fork. A job that names `production` or
`production-status` from another branch is refused by the environment's
branch rule before its first step, so it gets no tailnet credential, no SSH
key, no host address and no webhook.

- `production` secrets are released to a job on `main` after one of the two
  approvers has approved it.
- `production-status` secrets are released to any job on `main` that names
  the environment, with no approval. That is what lets the schedule run, and
  it is why this environment holds the status key, which the server limits to
  `status`, and never the deploy key.

What remains, and who can do it:

- **Anyone with write access** can start `dashboard-status` on `main`. It
  runs the workflow as merged, which prints the status table described at the
  top and nothing else.
- **Anyone who can change the workflows on `main`** can make a `main` job read
  the `production-status` secrets, and with them join the tailnet as a
  `tag:ci-dashboard` device and run `status`. They still cannot deploy, roll
  back or get a shell: `sshd` accepts keys only, the status key is limited to
  `status`, and the deploy key needs an approver. The `main` ruleset from 6a
  is the boundary for the status route: such a change has to arrive as a pull
  request with green tests, where it is public and attributed. The ruleset
  does not require a second person's approval, so it makes this visible
  rather than impossible for someone with write access. Without the ruleset
  there is no boundary at all: a direct push to `main` would do.
- **Repository admins** can change either environment's rules and secrets,
  and the `main` ruleset.
- The same Tailscale credential is in both environments, so the tailnet
  policy in 0a is still what limits it to one TCP port on one server.

The cost of this placement is two copies of the host, host key and tailnet
credential to keep in step ("Rotating or revoking a key" below) and the
deployment records described above.

Finally delete the private keys from the trusted machine
(`shred -u dashboard-deploy dashboard-status`), and run `dashboard-status`
once from the Actions page.

### Rotating or revoking a key

- **SSH key:** remove its line from `authorized_keys` on forecast-prod (access
  ends at once), then repeat steps 1, 3, 4 and the matching `gh secret set`
  from 6b (the deploy key is in `production`, the status key in
  `production-status`).
- **Tailscale credential:** revoke it in the Tailscale admin console
  (**Settings → Trust credentials**), which stops new nodes from joining;
  remove any `tag:ci-dashboard` machine still listed under **Machines**. Then
  repeat 0d and the `gh secret set TS_OAUTH_*` commands in 6b for **both**
  environments; with only one updated, either status or deploy fails at
  `join the tailnet`.
- **GCP IAP route:** there is no stored credential to rotate. To revoke,
  remove the service account's **IAP-secured Tunnel User** grant on the
  instance (access ends at once), or delete the workload identity provider.
  If the instance is renamed, moved to another zone or recreated, set
  `GCP_ZONE` / `GCP_INSTANCE` again in both environments and repeat the
  per-instance grant in 0e; a recreated VM also has a new host key.
- **Host address or host key changed:** set `DASHBOARD_DEPLOY_HOST` and
  `DASHBOARD_DEPLOY_KNOWN_HOSTS` again in both environments (for IAP, the
  `forecast-prod` line from 0e).
- **Cut all workflow access at once:** delete the `tag:ci-dashboard` rule
  from the tailnet policy and the IAP firewall rule
  (`allow-iap-to-dashboard-gate`), or stop `sshd` on forecast-prod
  (`sudo systemctl disable --now ssh`). Operators still have the provider
  gateway.

## Cloudflare R2 hosting and deployment

`publish_r2.py` and the Workers in `cloudflare/` serve the three sites from
Cloudflare R2. `production.py` invokes `publish_r2.py` on every deploy,
rollback, `republish`, EEAI verified refresh, and scheduled site build **only
when R2 publishing is configured** for that dashboard (via `r2_publish` in the
dashboard's runtime JSON, or `R2_ENV_FILE` / `R2_ACCOUNT_ID` +
`R2_ACCESS_KEY_ID` + `R2_SECRET_ACCESS_KEY` in the process environment). Until
credentials and config are provisioned on forecast-prod, R2 publishing is a
safe no-op and existing deploys are unaffected.

- **Buckets.** Create three buckets once in FRI's Cloudflare account:
  - `fri-sites`: public dashboards (`airo`, `rsi`).
  - `fri-sites-private`: private dashboard (`eeai` only; public Workers have no
    binding to it, and `publish_r2.py` refuses to write `eeai` to `fri-sites`).
  - `fri-backups`: encrypted restic backups from `backup_r2.sh`.
- **One Worker per dashboard**, bound to it by `DASHBOARD` in
  `cloudflare/wrangler.toml` (`fri-airo`, `fri-rsi`, `fri-eeai`). A Worker
  refuses any other dashboard's hostname (HTTP 421), so a custom domain
  attached to the wrong Worker serves an error, not another dashboard.
- **Thin Cloudflare-for-SaaS router Worker (`fri-router`).** Because
  `forecastingresearch.org` stays on NS1 (outside Cloudflare), Cloudflare
  Worker Routes reject external custom hostnames such as
  `airo.forecastingresearch.org/*`. Instead, `cloudflare/router.js`
  (`cloudflare/wrangler.router.toml`) sits on a `*/*` route on FRI's SaaS
  utility zone and forwards each known hostname (`airo.`, `rsi.`,
  `eeai.forecastingresearch.org`) via a zero-overhead Cloudflare **Service
  Binding** (`FRI_AIRO`, `FRI_RSI`, `FRI_EEAI`) to its dedicated dashboard
  Worker. `fri-router` holds **no R2 bucket bindings and no secrets**,
  preserving strict 1-Worker-per-dashboard and separate-bucket isolation, and
  returns `404` (`no-store`, `noindex`) for any unknown hostname.
- **Deploying the Workers (order matters).** Deploy the three dashboard
  Workers first so their Service Binding targets exist, then deploy the router:

  ```sh
  cd packages/ops/cloudflare
  npx wrangler deploy --env airo
  npx wrangler deploy --env rsi
  npx wrangler deploy --env eeai
  npx wrangler deploy -c wrangler.router.toml
  ```

  Then, in the Cloudflare Dashboard for the SaaS utility zone:
  1. Add a proxied fallback origin record (e.g., originless
     `AAAA proxy-fallback.<utility-domain> -> 100::`) and set it as the
     **Cloudflare for SaaS → Custom Hostnames** Fallback Origin.
  2. Attach a Worker Route `*/*` → `fri-router` on the utility zone.
     `wrangler.router.toml` intentionally omits `routes` and sets
     `workers_dev = false`, so the utility domain stays outside git and later
     `wrangler deploy -c wrangler.router.toml` runs leave the dashboard route
     intact.
  3. Add `airo.forecastingresearch.org`, `rsi.forecastingresearch.org`, and
     `eeai.forecastingresearch.org` under **Custom Hostnames** to generate DCV
     TXT validation records for NS1.
- **EEAI is private in code**, in the Worker and in the publisher. It always
  requires a Cloudflare Access login (or the preview token), whatever
  `REQUIRE_ACCESS` says, and is never served with a public cache header. It
  lives in its own bucket, `fri-sites-private`, which the public Workers are
  not bound to; the publisher refuses to write it to `fri-sites`.
- **EEAI's Access settings are Worker secrets**, set once with
  `npx wrangler secret put ACCESS_TEAM_DOMAIN --env eeai` and
  `... ACCESS_AUD --env eeai` (and optionally `PREVIEW_BEARER_TOKEN` for
  `workers.dev` preview). `wrangler deploy` replaces plain-text variables with
  those in `wrangler.toml` but leaves secrets alone. Until both are set the
  EEAI Worker answers 403 to everyone.
- **Wiring forecast-prod deploys to R2.** Provision scoped R2 S3 API tokens in
  chmod-600 env files (for example `/etc/fri-dashboards/r2-public.env` scoped
  to `fri-sites`, and `/etc/fri-dashboards/r2-private.env` scoped to
  `fri-sites-private`) and add an `r2_publish` block to each dashboard's
  private `/etc/fri-dashboards/<dashboard>.json`:

  ```json
  {
    "r2_publish": {
      "env_file": "/etc/fri-dashboards/r2-public.env",
      "verify_url": "https://airo.forecastingresearch.org"
    }
  }
  ```

  During pre-cutover preview, keep `public_publisher` alongside `r2_publish`
  and point `r2_publish.verify_url` at the dashboard's `workers.dev` URL (or
  omit `verify_url` while seeding). Once NS1 CNAMEs are switched to the SaaS
  fallback origin, point `verify_url` at the production `forecastingresearch.org`
  hostname and remove the legacy `public_publisher`. Set `"r2_publish": false`
  (or `{"enabled": false}`) to disable R2 publishing explicitly.
- **Publishing EEAI needs a way to read it back.** After switching, the
  publisher checks that an anonymous request is refused (401, 403, or a
  redirect to the Access login, which it does not follow) and then reads the
  site with credentials and compares digests. Create an Access service token,
  allow it in the application with a **Service Auth** policy, and put it in
  the EEAI publisher's env file as `R2_VERIFY_ACCESS_CLIENT_ID` and
  `R2_VERIFY_ACCESS_CLIENT_SECRET`. Without credentials an EEAI publish or
  rollback with `--verify-url` stops before changing anything. The same
  `CF-Access-Client-Id` and `CF-Access-Client-Secret` headers are accepted by
  `eeai_operator.py public --headers-file` for `dashboardctl eeai doctor` and
  verified refreshes.
- **Rollback.** `dashboardctl NAME rollback` (and `dashboard-rollback.yml`)
  re-publishes the previous release's site to R2 automatically, reusing its
  content-addressed blobs. For standalone R2-only rollback,
  `publish_r2.py rollback --dashboard D` goes to the publication that was live
  before the current one, as recorded in the manifest. Only publications that
  passed verification are recorded, so a failed publish can never be rolled
  back to. `publish_r2.py list` shows them; `--to <publication>` selects one.
- **Storage.** Publishing never deletes files. `publish_r2.py gc --dashboard D`
  reports the files no remaining manifest refers to in that dashboard's
  bucket, and deletes them with `--delete`. Run it only while no publish is
  in progress.
- **Backups.** `backup_r2.sh` (restic to the `fri-backups` bucket) is not
  scheduled; run it by hand or from a timer on the server. Create the
  repository once with `--init`. It does not back up the service accounts'
  home directories, which hold provider logins.

`dashboardctl deploy` reads the commit's checks with `gh` when `gh` is logged
in on the server, and otherwise from GitHub's public API without a login.
The second way only works while this repository is public, and is limited to
60 requests an hour per address; a deploy that cannot read the checks stops
with "Required checks could not be read" and changes nothing.

## Before the operator goes on leave

- [ ] One-time setup complete; step 4 passed and its temporary tailnet rule is
      removed; `dashboard-status` green on its schedule for at least two days.
- [ ] The server's `sshd` has come back on the tailnet address after a reboot
      (step 0c), or the next reboot is planned while the operator is here.
- [ ] The tailnet has a second admin who is not on leave. The server shows
      "Expiry disabled" under **Machines**, the OAuth credential does not
      expire during the leave, and the tailnet's plan and billing do not
      depend on a personal account that could lapse.
- [ ] No production schedule depends on a personal machine. On each personal
      or development host, read (do not edit) `crontab -l`,
      `systemctl list-timers --all` and `systemctl --user list-timers --all`.
      Anything that touches the dashboards or forecasts is either retired or
      moved to forecast-prod: as an entry in `jobs.json` if it is a
      scheduled job, as a unit beside the tick timer otherwise. Disable the
      old copy only after the new one has run once.
- [ ] `dashboard-status` shows `Jobs enabled: yes` for every dashboard that
      should be scheduled. Confirm the watcher recorded the latest completed
      run and has no polling errors.
- [ ] The coworker, from their own account, without help:
  - [ ] runs `dashboard-status` and reads the Summary;
  - [ ] runs `dashboard-deploy` for one dashboard in `standard` mode at
        current `main` and sees status and public URL pass;
  - [ ] runs `dashboard-rollback` for that dashboard, then deploys again.
- [ ] The `production` environment lists the owner and the coworker as
      required reviewers with **Prevent self-review** off, and the coworker
      has approved one of their own runs.
- [ ] The `main` ruleset is active: `gh api "repos/$R/rules/branches/main"
      --jq '[.[].type] | sort'` prints `deletion`, `non_fast_forward`,
      `pull_request` and `required_status_checks`, and a direct push to
      `main` has been seen to be rejected.
- [ ] Both environments allow `main` only (the check in 6a), and
      `gh secret list --repo "$R"` shows no `DASHBOARD_*`, `GCP_*` or
      `TS_OAUTH_*` name at repository level.
- [ ] If the IAP route is used (0e): the provider's attribute condition names
      this repository, `refs/heads/main` and the two environments; the
      service account has the tunnel role on the one instance and no
      project-level `iap.` role; no firewall rule opens the `sshd` port to
      `0.0.0.0/0`; and a second GCP project admin is not on leave.
- [ ] Escalation contacts above are filled in, and someone other than the
      operator has shell access to forecast-prod for the cases the workflows
      cannot handle.
- [ ] Provider API keys, the alert channels in `alerts.json`, domain and TLS
      renewals do not expire or bill to a personal account during the leave.
