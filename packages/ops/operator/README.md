# Forecast service operator proposal

Pending approval. No bootstrap or dispatch during the current hold. This path
depends on GitHub Actions, GCP WIF/IAP and sshd. It does not use the API,
inspection connector, DNS, dashboard SSH keys or a persistent COS cloud login.

## One-time grant

Approval covers the reviewed workflow and installation below only. Anyone able
to dispatch from main can request status and counts. Anyone able to use the
reviewed production environment can request the five changes, subject to its
reviewers. This trusts repository and environment administrators and all code
allowed to read their secrets. Keep main protection and production review
enabled. Never self-approve. No IAM, firewall, sshd or existing key edits.

1. Review and merge through normal CI. From a trusted admin workstation use
   that clean main revision in this directory. A merge only enables manual
   dispatch. It neither installs access nor selects or restarts a release.
   Check that production reviewers are independent of the dispatcher.
   GitHub may allow self-review or administrator bypass. If policy requires
   enforced separation, stop until the repository owner enables it.
   Ensure FORECAST_OPERATOR_KEY and FORECAST_OBSERVER_KEY are absent at organization and repository
   scope and reserve both environment slots during installation. Never
   stage these keys as repository secrets. Requires gh environment secret
   administration, an existing gcloud IAP login and existing pinned SSH config
   for forecast-prod with noninteractive root sudo. Confirm local authorized
   keys are supported, neither new account can receive other logins or
   additional sudo privileges, sshd honors restrict and forced commands,
   user environment overrides are disabled,
   and the service uses /srv/forecasts/jobs on a private volume. Stop on any
   mismatch. Confirm both environments still restrict to main, production
   requires review, and the existing IAP secrets and host pin are correct.
   Export GCP_PROJECT and GCP_ZONE from private configuration. Check the
   existing SSH alias uses the admin username, identity and pinned key for
   the role on port 22. The script supplies the IAP proxy. Confirm the
   configured database is jobs/queue.db and the archive destination has
   private encrypted storage and sufficient capacity.
2. Run `python3 -B test_local.py` offline on Linux with GNU tools, visudo
   and PyYAML. From the trusted admin workstation, once authorized run
   `bash bootstrap.sh install`. Use private temporary storage.
   It generates two distinct ephemeral local key files, installs restricted
   public keys under separate system accounts, installs the isolated
   Python helper and exact sudo rules, tests both roles locally on the VM,
   and pipes each private key to its environment (FORECAST_OBSERVER_KEY
   in production-status and FORECAST_OPERATOR_KEY in production).
   No keys go to COS. The forecast-observer account has only
   status and logs in sudoers. The forecast-operator account has verify
   and the five reviewed changes. Inspect effective sudo permissions for
   both accounts and confirm there are no additional grants. Installation is non-atomic. On partial
   failure withdraw access before retrying and check both secret slots.
3. COS can then use
   `gh workflow run forecast-operator.yml --ref main -f operation=status`
   and repeat with logs. Check the matching run ID, actor, operation, SHA,
   conclusion and summary. Expect two unit states, task and restart counts,
   then fixed journal signature counts over at most 500 recent entries per
   unit within one hour. Empty counts do not prove health. No raw logs,
   queue contents or job IDs leave the VM. Use verify with production
   review for a read-only test of the other key. Check sudo and
   forecast-operator journal entries against Actions timestamps.

## Operations after separate authorization

Dispatch each operation once with the command above. Inspect results after
timeouts before considering another request. Serialize with releases. Never
approve pending stale runs. The workflow has no repair or submission verb.

* stop-api and stop-worker each stop just one systemd unit. First coordinate
  ingress blocking and check children, timers, other writers and paid calls
  privately. Task counts cannot establish this. Hold if uncertain. Stops do
  not survive reboot or external starts.
* preserve requires both units inactive. Independently confirm writer exclusion,
  expected storage, free space and backup coverage. It archives the entire jobs
  tree as forecast including present sidecars and checkpoints, then hashes it.
  Check the returned digest against the root-only archive and SHA256SUMS under
  /var/lib/forecast-evidence. Inventory backups separately. Partial files are
  unverified. This is a same-host copy, neither an atomic snapshot nor offsite
  backup. Treat archive paths as untrusted. Never extract as root.
* start-api and start-worker require separate recovery and resumption decisions.
  A restart requires separate stop and start reviews. Reconcile idempotency,
  approvals, spend and checkpoints before worker start. Verify status and logs.
* Follow ../HANDOFF.md for approved dashboard releases. Dispatch
  `gh workflow run dashboard-deploy.yml --ref main -f dashboard=airo`
  only for approved AIRO changes. Check reviewed SHA, selected commit, URL
  and a green fresh dashboard-status.yml run. Check actual service unit paths
  before assuming any relationship to AIRO. Selecting a release does not
  reload running processes. For a bad release use reviewed dashboard-rollback.yml
  with the same dashboard, verify the prior commit, URL and status again.
  This never restores queue data. No automatic service restart or data rollback.

## Withdraw

From the same trusted setup run `bash bootstrap.sh revoke`. Verify both accounts,
authorized keys, helper, sudo rule and both environment secrets are absent.
Check for in-flight processes separately. Revocation does not undo prior
actions. Preserve archives and audit records. Retire the workflow by reviewed
PR. If partially installed, inspect the managed marker and remove only the
listed newly created resources. If remote cleanup fails, immediately
delete both managed environment secrets independently. If secret cleanup
fails, remove the remaining managed slots directly and confirm absence.
The root-only evidence directory is intentionally retained. Inspect it
before any future installation, which refuses existing paths. Never remove unrelated accounts or keys.
