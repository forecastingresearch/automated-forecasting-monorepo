# Operating the dashboards without the original operator

AIRO, EEAI and RSI can be checked, deployed and rolled back by anyone with
write access to this repository, from the GitHub Actions page or with `gh`.
Nobody needs a shell on the production server or a personal machine. For how
the runtime itself works, see [README.md](README.md) and
[DASHBOARDS.md](DASHBOARDS.md); `forecast-prod` below is the role name used
there for the forecasting server.

| Workflow | What it does | Needs approval |
|---|---|---|
| `dashboard-status` | Read-only status of all three dashboards. Also runs every four hours and alerts Slack on a problem. | no |
| `dashboard-deploy` | Deploys one dashboard at a commit on `main`, then checks status and the public URL. | `production` environment |
| `dashboard-rollback` | Selects one dashboard's previous release, then checks status and the public URL. | `production` environment |

Each workflow reaches forecast-prod with an SSH key that can do exactly one
thing: run [`deploy_gate.py`](deploy_gate.py). The gate accepts five commands
(`status`, `deploy`, `rollback`, `republish`, `smoke`) for the three
dashboards, with a fixed set of options, and passes them to `dashboardctl` as
an argument list. Anything else is rejected and logged. Paid forecast runs,
configuration changes and shell access are not reachable through it.

### This repository is public: what the workflows show

Anyone on the internet can read the run list, logs and Summaries of these
workflows. They are written to show only:

- per dashboard: the selected release name (a UTC timestamp and short commit),
  its code commit and frontend commit, whether schedules are enabled, free
  disk space, and the job name, status, time and short stage/reason of runs
  that failed, were missed, were interrupted or expired;
- for a deploy or rollback: who ran and approved it, the dashboard, mode and
  commit, success or failure with the exit code, and the HTTP status code of
  the public URL check.

They do not show server output. The gate keeps the output of `deploy`,
`rollback`, `republish` and `smoke` on the server and returns one line (exit
code, release name, commit); a failed `status` returns its exit code only. The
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
runs. The scheduled run posts to Slack when it is red.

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

3. Approve the `production` deployment when GitHub asks (if reviewers are
   configured), then read the run's Summary.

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

### When something fails

| What you see | What to do |
|---|---|
| Deploy fails in the `deploy` step with "the server command exited N" | The log gives the exit code only; the reason is on the server (`journalctl -t dashboard-gate`), so ask someone with server access if the cause is not one of the common ones: checks on the commit not green yet (wait, then run again), commit not on `main`, low disk. Run `dashboard-status` to confirm the previous release is still selected, then fix on `main` and deploy again. |
| Deploy or rollback fails with "could not reach the server, or the connection dropped" | See "If the connection drops" above. Run `dashboard-status` before retrying. |
| Deploy succeeds, `status` step fails with "selected release's code is X, expected Y" | The server is not on the commit you deployed. Run `dashboard-status`; if another deploy or a rollback ran in between, that explains it. Otherwise escalate. |
| Deploy succeeds, `status` unreadable or `public URL` step fails | The new release is selected but did not verify. Run `dashboard-status`; if the site is wrong, run `dashboard-rollback`. For AIRO and RSI the public URL check is liveness only (any 200, redirect or 401 passes); only EEAI's deploy verifies that the served site is the new release. |
| Slack alert or red `dashboard-status`: a scheduled run `failed` at `publish FAILED` | Forecasts are saved. Fix the build on `main`, then deploy with mode `publish-data`. Do **not** rerun the paid forecast. |
| A scheduled run `missed`, `expired` or `interrupted` | Nothing is caught up automatically, by design. An interrupted paid run needs someone with server access to inspect it; do not start a replacement run. Record it and escalate (below). |
| `status unavailable` for every dashboard | The server or its SSH route is down, or the key was removed. Nothing in the workflows can fix this; escalate. |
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

### 0. Decide how Actions reaches the server (read this first)

The gate only protects production if the key **cannot** get a normal shell.
That is true when the connection is authenticated by the server's own `sshd`
reading the service account's `authorized_keys`, where the `command=` and
`restrict` options live.

It is **not** true on hosts whose SSH is terminated by a provider gateway that
authenticates account-level keys and never consults `authorized_keys` (exe.dev
VMs work this way: there is no `sshd` listening inside the VM, and a key added
with `ssh exe.dev ssh-key add --vm=…` gets an unrestricted shell). **Do not
register the deploy key with such a gateway.** On that kind of host, first
give the server an `sshd` of its own that Actions can reach, for example:

- run `sshd` inside the VM listening only on a private network interface
  (Tailscale or similar), and have the workflows join that network with an
  ephemeral, tagged, ACL-restricted node before the SSH step; or
- place a small bastion with a normal `sshd` in front, whose forced command
  forwards the same five commands.

Either needs one extra connection step in the three workflows. Step 4 below is
the go/no-go test: if `id` is not rejected, stop and do not store the key in
GitHub.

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

### 3. Authorize the keys

Append two lines to `~/.ssh/authorized_keys` of the forecasting service
account (each is one line; paste the matching `.pub` contents at the end):

```
command="/usr/bin/python3 /usr/local/lib/fri-dashboards/deploy_gate.py",restrict ssh-ed25519 AAAA… dashboard-deploy
command="/usr/bin/python3 /usr/local/lib/fri-dashboards/deploy_gate.py --allow status",restrict ssh-ed25519 AAAA… dashboard-status
```

`restrict` disables port, agent and X11 forwarding, PTY allocation and
`~/.ssh/rc`. Options after the script path are fixed here and cannot be set
by the client:

- `--dashboardctl PATH` if the launcher is not `/usr/local/bin/dashboardctl`.
  It must be on a path the service account's non-interactive SSH session can
  run, with the same private configuration the scheduler uses
  (`DASHBOARD_CONFIG_DIR`, toolchain `PATH` from each runtime config).
- `--allow status` makes a key read-only.
- `--dashboards eeai,rsi` limits a key to some dashboards, if they ever live
  on separate hosts (then install the gate and a key per host).

### 4. Prove the gate is enforced (go/no-go)

From the trusted machine, with `HOST` set to `user@host`:

```sh
ssh -i dashboard-deploy -o IdentitiesOnly=yes "$HOST" id            # must print "dashboard-gate: rejected"
ssh -i dashboard-deploy -o IdentitiesOnly=yes "$HOST"               # must be rejected, no shell
ssh -i dashboard-deploy -o IdentitiesOnly=yes "$HOST" 'status airo; id'   # must be rejected
ssh -i dashboard-status -o IdentitiesOnly=yes "$HOST" rollback airo # must be rejected (read-only key)
ssh -i dashboard-status -o IdentitiesOnly=yes "$HOST" status all    # must print JSON for airo, eeai, rsi
ssh -i dashboard-deploy -o IdentitiesOnly=yes "$HOST" smoke airo --run-id gate-install   # no provider calls
```

If any of the first four runs a command or opens a shell, remove the lines
from `authorized_keys` and go back to step 0.

### 5. Pin the host key

On forecast-prod, print the fingerprint: `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`.
From the trusted machine, capture the key and check that the fingerprint
matches before trusting it:

```sh
ssh-keyscan -t ed25519 <host> > known_hosts.pin     # add -p <port> if not 22
ssh-keygen -lf known_hosts.pin
```

### 6. Configure GitHub

```sh
R=forecastingresearch/automated-forecasting-monorepo

# The production environment, deployable from main only.
gh api -X PUT "repos/$R/environments/production" \
  -F 'deployment_branch_policy[protected_branches]=false' \
  -F 'deployment_branch_policy[custom_branch_policies]=true'
gh api -X POST "repos/$R/environments/production/deployment-branch-policies" -f name=main -f type=branch

# Deploy key: environment secret, so only approved production jobs see it.
gh secret set DASHBOARD_DEPLOY_SSH_KEY --repo "$R" --env production < dashboard-deploy

# Shared by all three workflows: repository secrets.
gh secret set DASHBOARD_STATUS_SSH_KEY     --repo "$R" < dashboard-status
gh secret set DASHBOARD_DEPLOY_HOST        --repo "$R" --body 'user@host'
gh secret set DASHBOARD_DEPLOY_KNOWN_HOSTS --repo "$R" < known_hosts.pin
gh secret set DASHBOARD_OPS_SLACK_WEBHOOK  --repo "$R"        # optional; paste the webhook URL when prompted

# Public URLs checked after a deploy or rollback (variables, not secrets).
gh variable set DASHBOARD_PUBLIC_URL_AIRO --repo "$R" --body 'https://…'
gh variable set DASHBOARD_PUBLIC_URL_EEAI --repo "$R" --body 'https://…'
gh variable set DASHBOARD_PUBLIC_URL_RSI  --repo "$R" --body 'https://…'
gh variable set DASHBOARD_DEPLOY_PORT     --repo "$R" --body '22'   # only if not 22
```

Then, in **Settings → Environments → production**, add the people who may
approve deployments as required reviewers if the repository's plan offers
them. Without reviewers, anyone with write access can deploy from `main`; the
branch rule above and the gate still apply. The public URL check accepts
HTTP 200 for a public site and 401 or a sign-in redirect for a protected one.

Accepted risk: `DASHBOARD_STATUS_SSH_KEY`, `DASHBOARD_DEPLOY_HOST`,
`DASHBOARD_DEPLOY_KNOWN_HOSTS` and the Slack webhook are repository secrets,
so anyone with write access can read them from a workflow on a branch. The
status key can only run `status`, which is why this is accepted; the deploy
key is an environment secret and is not exposed this way. Such a person could
print the raw status JSON to a public log, so write access is the boundary.

Finally delete the private keys from the trusted machine
(`shred -u dashboard-deploy dashboard-status`), and run `dashboard-status`
once from the Actions page.

### Rotating or revoking a key

Remove its line from `authorized_keys` on forecast-prod (access ends at once),
then repeat steps 1, 3, 4 and the matching `gh secret set`.

## Before the operator goes on leave

- [ ] One-time setup complete; step 4 passed; `dashboard-status` green on its
      schedule for at least two days.
- [ ] No production schedule depends on a personal machine. On each personal
      or development host, read (do not edit) `crontab -l`,
      `systemctl list-timers --all` and `systemctl --user list-timers --all`.
      Anything that touches the dashboards or forecasts is either retired or
      moved to forecast-prod: as an entry in `jobs.json` if it is a
      scheduled job, as a unit beside the tick timer otherwise. Disable the
      old copy only after the new one has run once.
- [ ] `dashboard-status` shows `Jobs enabled: yes` for every dashboard that
      should be scheduled, and the Slack alert has been seen to arrive (run
      `dashboard-status` with a large `since_hours` that includes a known old
      failure, or temporarily point the webhook at a test channel).
- [ ] The coworker, from their own account, without help:
  - [ ] runs `dashboard-status` and reads the Summary;
  - [ ] runs `dashboard-deploy` for one dashboard in `standard` mode at
        current `main` and sees status and public URL pass;
  - [ ] runs `dashboard-rollback` for that dashboard, then deploys again.
- [ ] A second person can approve `production` deployments (if reviewers are
      configured), so the coworker is never the only approver of their own run.
- [ ] Escalation contacts above are filled in, and someone other than the
      operator has shell access to forecast-prod for the cases the workflows
      cannot handle.
- [ ] Provider API keys, the alert channels in `alerts.json`, domain and TLS
      renewals do not expire or bill to a personal account during the leave.
