# Forecast service operator proposal

Pending approval. No bootstrap or dispatch during the current hold. This path
depends on GitHub Actions, GCP WIF/IAP and sshd. It does not use the API,
inspection connector, DNS, dashboard SSH keys or a persistent COS cloud login.

## One-time grant

Approval covers the reviewed workflow and installation below only. Anyone able
to dispatch from main can request status and counts. Anyone able to use the
reviewed production environment can request the fixed operator commands, subject to its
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
   and the reviewed operator commands. Inspect effective sudo permissions for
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
approve pending stale runs. No command repairs a database in place or submits work.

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

## API outage checks and helper upgrade

The original helper reports API and worker state only. Treat a missing tunnel
or missing inventory fields as unknown. A workflow merge does not upgrade the
root-owned helper. These checks confer no new permission to act.

For an existing installation, after normal PR review, CI, merge and explicit
admin authorization, schedule one reviewed helper and sudo rule replacement during an idle
window. Check for pending operations and releases. From the trusted admin
setup compare the installed regular file, owner, mode and digest with the
previous reviewed revision. Check both roles and sudo rules as at install.
Stop on drift. Retain that verified file for rollback. Stage the reviewed
operator319.py in the same root-controlled directory as the helper, root:root
0755, verify its digest against clean reviewed main and atomically rename
over the helper. Validate the exact two-line RULE block from bootstrap.sh
with visudo -cf, review its diff and atomically install it root:root 0440
over the prior sudo rule only after the helper. Revert the rule first on
failure. Do not repeat bootstrap or change keys. Recheck both roles,
using the read-only bootstrap checks. Verify forbidden routes offline. Check
status and logs via Actions when authorized. On mismatch stop and have the
admin atomically restore the verified prior file and recheck. This procedure
does not start services or authorize a production workflow.

* Status adds tunnel state and reports whether each loaded unit is explicitly
  disabled. Unknown is never evidence of containment. A true reload_pending
  includes unavailable reload information. Check ingress and writers separately.
* For API and worker, airo_path matches the configured systemd executable
  against the AIRO current path in the example units. It does not identify
  running code. Samples are sequential. Missing or false matches, pending
  reloads or drift require private unit verification before relying on AIRO.
  Do not deploy or roll back a dashboard solely to control this service.
* For an independently authorized preserve, the upgraded helper checks the
  final manifest and hashes the final archive again before returning a digest.
  A failure or timeout can leave files even after rename. Hold for private
  verification before any further action. A match says nothing about queue
  integrity, completeness, billing or safe resumption.

## Proposed extension for independent operation during API outages

Requires control-plane owner signoff, independent PR review, CI and a trusted
admin upgrade. No change to environment review, credentials, SSH restrictions
or observer permissions. The six new operator verbs need explicit sudo rule
approval. Old helpers cannot dispatch them. Do not substitute another verb.

For each dispatch on reviewed main verify the operation, full target, actor,
SHA and first attempt against the independent approval. Use the existing
workflow with `-f operation=...` and, where required, `-f target=...`. Never
put paths, credentials, data hashes or personal information into Actions.
Serialize across operators, dashboard releases and admin sessions. The host
lock rejects overlapping operator writes. It cannot exclude external writers.
After failure, disconnect, timeout or stale approval, freeze and inspect
privately. A switch can have succeeded even when the run failed.

* **Ingress.** stop-tunnel stops only the dedicated tunnel. start-tunnel
  requires an active API and inactive tunnel. Independently verify local
  health and access policy first. Neither operation enables a unit. Check
  status after each operation and test the authorized external route after
  opening. Never infer ingress isolation from one unit.
* **Maintenance.** Both release and recovery commands require the API, worker
  and tunnel inactive and disabled with no pending unit reload. Verify writer
  exclusion, no surviving processes, timers, queued starts or paid calls,
  adequate disk space and private backups independently. Keep services
  disabled between approved starts. A blocked or failed unit needs private
  resolution. No automatic restart, migration, replay, retry or spend.

### Service release selection

Bundle setup with the reviewed upgrade. Require a root-controlled local
/srv/forecasts tree with trusted ancestors. Independently build and test
reviewed main commits as an unprivileged builder in their final layout.
Seal each tree at releases/SHA under that root, with SHA the full lowercase
commit. Verify provenance, dependencies, schema compatibility, executable
paths, absolute shebangs and every symlink. Keep the tree immutable to
service and builder accounts. Require root-owned traversable directories and
regular executable .venv/bin/fri-forecastd and .venv/bin/fri-forecast-worker.
Only after independent acceptance, place a root-owned approved-commit file
containing the SHA and newline. Pre-stage the known good fallback too.

Initialize selected as a relative symlink to selections/CURRENT-PREVIOUS,
whose code link points to ../../releases/CURRENT. In a separately approved
maintenance window point both units at the corresponding absolute launchers
under /srv/forecasts/selected/code/.venv/bin and review any ExecStartPre
dependency on dashboard code. Retain unit hardening and config. Confirm the
effective definitions, service_path flags and selected pair without starting
anything. Reverting the integration requires restoring prior unit definitions
under admin review. Dashboard deployment and rollback remain separate.

* deploy-service takes CURRENT-NEXT. It selects an already sealed release by
  atomic symlink replacement and records CURRENT as previous in the same step.
* rollback-service takes CURRENT-PREVIOUS and accepts only the recorded
  predecessor. The helper never fetches, builds or executes release content.
  Check the selected pair via status, validate service health after separately
  authorized starts, and stop on incompatible data. Rollback changes code only.
  New builds still require trusted staging. Do not give the operator write
  access to releases or let dashboard retention manage these directories.

### Whole-tree recovery

Only for a newly authorized restore. No incident investigation or archive
extraction is included. Never mount live storage in the validation guest.

1. A custodian prepares a standalone candidate jobs directory on a sealed
   read-only volume inside a disposable offline guest with no network,
   credentials, host mounts or crash collectors. Use a trusted interpreter,
   resource limits, private output and a non-root account matching file
   ownership. Require private directories and files, no links, nested mounts,
   sidecars or uncheckpointed writes. From that directory run the trusted
   read-only script with `python3 -B /trusted/validate_restore.py
   --offline-staged-copy`. Only a successful exit emits a private tree digest.
   SQLite integrity, foreign keys, table presence and terminal states are
   necessary checks. Separately reconcile schema, artifacts, identities,
   idempotency, approvals, billing and backup provenance before clearance.
2. With independent custodian signoff, stage that exact private copy under
   recovery/ID/jobs on the same local filesystem as jobs. ID is a fresh
   random 64-character lowercase hex label, unrelated to data. Require root
   ownership and mode 0700 for recovery and its slot, forecast ownership and
   0700/0600 for candidate directories/files, no other access, links, mounts,
   open descriptors or concurrent changes. Put the independently verified
   private digest plus newline in a root-only cleared file in the slot.
   Never reuse a slot. Keep the live jobs parent root-controlled.
3. check-restore takes ID. It hashes the staged tree as forecast without
   parsing SQLite on the server and writes a one-use verification receipt
   outside the copy. Independently review success and current containment
   before authorizing recover with the same ID. The latter repeats the hash,
   consumes the slot and atomically exchanges whole directories using Linux
   renameat2. The previous jobs tree remains private under recovery/used-ID/jobs.
   No fallback copy or automatic reversal. Verify ownership, results and
   retained backup privately. Reversal requires a fresh cleared recovery.
4. Keep ingress and both services held until separately authorized. A
   successful exchange does not authorize starting workers or resuming jobs.
   Preserve all receipts and both generations through revocation.
