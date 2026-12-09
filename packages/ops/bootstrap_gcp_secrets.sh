#!/usr/bin/env bash
# 2-minute Mac (or operator workstation) bootstrap for GCP Secret Manager on forecast-prod.
#
# What it does (idempotent, never echoes secret values):
#   1. Enables secretmanager.googleapis.com in the target GCP project.
#   2. Discovers forecast-prod's attached VM service account & checks its OAuth scopes.
#   3. Reads existing forecasting API keys from forecast-prod (or --source-env-file)
#      into an ephemeral 0600 file and uploads/updates per-key secrets (<prefix><KEY>).
#   4. Grants the VM service account minimal per-secret roles/secretmanager.secretAccessor.
#   5. Installs /etc/fri-dashboards/secrets-sync.json on forecast-prod (and optionally
#      fri-secrets-sync.service/.timer) and verifies the sync helper end-to-end.
#
# Usage:
#   packages/ops/bootstrap_gcp_secrets.sh --project <gcp-project> --zone <gcp-zone> [OPTIONS]
#
# Run with --dry-run first to inspect every action without mutating GCP or forecast-prod.
set -euo pipefail
umask 077

PROJECT="${GCP_PROJECT:-}"
ZONE="${GCP_ZONE:-}"
INSTANCE="${GCP_INSTANCE:-forecast-prod}"
PREFIX="fri-forecaster-"
SOURCE_ENV_FILE=""
REMOTE_ENV_FILE=""
AIRO_CONFIG="/etc/fri-dashboards/airo.json"
REMOTE_SYNC_CONFIG="/etc/fri-dashboards/secrets-sync.json"
FORECAST_USER="forecast"
FORECAST_GROUP="forecast"
VM_SA=""
EXTRA_KEYS=""
INSTALL_SYSTEMD=0
SKIP_REMOTE_VERIFY=0
DRY_RUN=0
ASSUME_YES=0

usage() {
    cat <<'EOF'
Usage: bootstrap_gcp_secrets.sh --project <gcp-project> [OPTIONS]

Required:
  --project PROJECT            GCP project ID hosting forecast-prod (or set GCP_PROJECT)

VM options (required unless --source-env-file, --service-account, and --skip-remote-verify are all set):
  --zone ZONE                  GCE zone of forecast-prod (or set GCP_ZONE)
  --instance NAME              GCE instance name (default: forecast-prod)
  --service-account EMAIL      Override VM service account email (default: auto-detected from VM)

Secret options:
  --prefix PREFIX              Secret name prefix (default: fri-forecaster-)
  --source-env-file PATH       Read keys from a local 0600 env file instead of pulling from forecast-prod
  --remote-env-file PATH       Override remote env file path on forecast-prod
                               (default: resolved from /etc/fri-dashboards/airo.json)
  --extra-keys K1,K2,...       Additional optional key names to include in secrets-sync.json
                               (e.g. META_API_KEY) so adding them later in GCP Console syncs automatically

Remote setup options:
  --airo-config PATH           AIRO config path on forecast-prod (default: /etc/fri-dashboards/airo.json)
  --remote-sync-config PATH    Sync config path on forecast-prod (default: /etc/fri-dashboards/secrets-sync.json)
  --forecast-user USER         Forecasting Unix user on forecast-prod (default: forecast)
  --forecast-group GROUP       Forecasting Unix group on forecast-prod (default: forecast)
  --install-systemd            Also install & enable fri-secrets-sync.service + .timer on forecast-prod
  --skip-remote-verify         Only configure GCP Secret Manager + IAM (do not SSH to forecast-prod)

Safety options:
  --dry-run                    Show planned actions without modifying GCP or forecast-prod
  --yes, -y                    Skip interactive confirmation prompt
  --help, -h                   Show this help
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --project) PROJECT="${2:?missing value for --project}"; shift 2 ;;
        --zone) ZONE="${2:?missing value for --zone}"; shift 2 ;;
        --instance) INSTANCE="${2:?missing value for --instance}"; shift 2 ;;
        --prefix) PREFIX="${2:?missing value for --prefix}"; shift 2 ;;
        --source-env-file) SOURCE_ENV_FILE="${2:?missing value for --source-env-file}"; shift 2 ;;
        --remote-env-file) REMOTE_ENV_FILE="${2:?missing value for --remote-env-file}"; shift 2 ;;
        --airo-config) AIRO_CONFIG="${2:?missing value for --airo-config}"; shift 2 ;;
        --remote-sync-config) REMOTE_SYNC_CONFIG="${2:?missing value for --remote-sync-config}"; shift 2 ;;
        --forecast-user) FORECAST_USER="${2:?missing value for --forecast-user}"; shift 2 ;;
        --forecast-group) FORECAST_GROUP="${2:?missing value for --forecast-group}"; shift 2 ;;
        --service-account) VM_SA="${2:?missing value for --service-account}"; shift 2 ;;
        --extra-keys) EXTRA_KEYS="${2:?missing value for --extra-keys}"; shift 2 ;;
        --install-systemd) INSTALL_SYSTEMD=1; shift ;;
        --skip-remote-verify) SKIP_REMOTE_VERIFY=1; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        --yes|-y) ASSUME_YES=1; shift ;;
        --help|-h) usage; exit 0 ;;
        *) echo "ERROR: unknown argument: $1" >&2; usage >&2; exit 64 ;;
    esac
done

die() {
    echo "ERROR: $*" >&2
    exit 1
}

need_cmd() {
    command -v "$1" >/dev/null 2>&1 || die "required command not found on PATH: $1"
}

need_cmd gcloud
need_cmd python3

[ -n "$PROJECT" ] || die "--project (or GCP_PROJECT) is required"
if ! printf '%s' "$PROJECT" | grep -Eq '^[a-z][a-z0-9-]{4,29}$'; then
    die "invalid --project (expected GCP project ID): $PROJECT"
fi
if ! printf '%s' "$PREFIX" | grep -Eq '^[A-Za-z0-9_-]+$'; then
    die "invalid --prefix (allowed characters: A-Z, a-z, 0-9, _, -): $PREFIX"
fi
if ! printf '%s' "$INSTANCE" | grep -Eq '^[a-z][a-z0-9-]{0,62}$'; then
    die "invalid --instance name: $INSTANCE"
fi
if ! printf '%s' "$FORECAST_USER" | grep -Eq '^[a-z_][a-z0-9_-]{0,31}$'; then
    die "invalid --forecast-user: $FORECAST_USER"
fi
if ! printf '%s' "$FORECAST_GROUP" | grep -Eq '^[a-z_][a-z0-9_-]{0,31}$'; then
    die "invalid --forecast-group: $FORECAST_GROUP"
fi

NEEDS_VM=0
if [ -z "$VM_SA" ] || [ -z "$SOURCE_ENV_FILE" ] || [ "$SKIP_REMOTE_VERIFY" -eq 0 ]; then
    NEEDS_VM=1
fi
if [ "$NEEDS_VM" -eq 1 ]; then
    [ -n "$ZONE" ] || die "--zone (or GCP_ZONE) is required to inspect or verify $INSTANCE"
    if ! printf '%s' "$ZONE" | grep -Eq '^[a-z]+-[a-z0-9]+-[a-z]$'; then
        die "invalid --zone (expected e.g. us-central1-a): $ZONE"
    fi
fi

ACTIVE_ACCOUNT="$(gcloud config get-value account 2>/dev/null || true)"
[ -n "$ACTIVE_ACCOUNT" ] || die "no active gcloud account; run 'gcloud auth login' first"

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/fri-gcp-secrets.XXXXXX")"
chmod 700 "$WORK_DIR"
trap 'rm -rf "$WORK_DIR"' EXIT

ENV_WORK_FILE="$WORK_DIR/source.env"
PARSED_JSON="$WORK_DIR/parsed.json"
SYNC_CFG_FILE="$WORK_DIR/secrets-sync.json"

echo "==> Preflight"
echo "    gcloud account : $ACTIVE_ACCOUNT"
echo "    GCP project    : $PROJECT"
if [ "$NEEDS_VM" -eq 1 ]; then
    echo "    GCE instance   : $INSTANCE (zone: $ZONE)"
fi
echo "    Secret prefix  : $PREFIX"
[ "$DRY_RUN" -eq 1 ] && echo "    Mode           : DRY RUN (no changes will be made)"

# 1. Discover VM service account & verify OAuth scopes.
if [ -z "$VM_SA" ]; then
    echo "==> Discovering attached VM service account for $INSTANCE"
    VM_SA="$(gcloud compute instances describe "$INSTANCE" \
        --project "$PROJECT" --zone "$ZONE" \
        --format='value(serviceAccounts[0].email)')"
    [ -n "$VM_SA" ] || die "no attached service account found on $INSTANCE"
fi
echo "    VM service acct: $VM_SA"

if [ "$NEEDS_VM" -eq 1 ]; then
    VM_SCOPES="$(gcloud compute instances describe "$INSTANCE" \
        --project "$PROJECT" --zone "$ZONE" \
        --format='value(serviceAccounts[0].scopes)' 2>/dev/null || true)"
    case "$VM_SCOPES" in
        *cloud-platform*|*secretmanager*)
            echo "    VM OAuth scopes: OK (Secret Manager scope present)"
            ;;
        *)
            echo ""
            echo "WARNING: $INSTANCE does not appear to have the 'cloud-platform' OAuth scope." >&2
            echo "         GCE metadata tokens need cloud-platform scope to call Secret Manager." >&2
            echo "         If verification fails with SCOPE_INSUFFICIENT, update scopes (requires brief VM stop):" >&2
            echo "           gcloud compute instances stop $INSTANCE --project $PROJECT --zone $ZONE" >&2
            echo "           gcloud compute instances set-service-account $INSTANCE --project $PROJECT --zone $ZONE --service-account $VM_SA --scopes=cloud-platform" >&2
            echo "           gcloud compute instances start $INSTANCE --project $PROJECT --zone $ZONE" >&2
            echo ""
            ;;
    esac
fi

# 2. Obtain env file (local file or pulled over IAP SSH into ephemeral 0600 temp file).
if [ -n "$SOURCE_ENV_FILE" ]; then
    [ -r "$SOURCE_ENV_FILE" ] || die "source env file is not readable: $SOURCE_ENV_FILE"
    echo "==> Reading key names from local file: $SOURCE_ENV_FILE"
    cp "$SOURCE_ENV_FILE" "$ENV_WORK_FILE"
    chmod 600 "$ENV_WORK_FILE"
else
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "==> [dry-run] Would pull existing env file from $INSTANCE over IAP SSH into ephemeral 0600 temp file"
        : > "$ENV_WORK_FILE"
        chmod 600 "$ENV_WORK_FILE"
    else
        echo "==> Pulling existing env file from $INSTANCE over IAP SSH (ephemeral 0600 temp file)"
        if [ -n "$REMOTE_ENV_FILE" ]; then
            REMOTE_READ_CMD="sudo cat $(printf '%q' "$REMOTE_ENV_FILE")"
        else
            REMOTE_READ_CMD="ENV_PATH=\$(python3 -c 'import json, pathlib, sys; cfg = json.loads(pathlib.Path(sys.argv[1]).read_text()); print(pathlib.Path(cfg[\"root\"]).expanduser().resolve() / \"home/.config/fri-forecaster/env\")' $(printf '%q' "$AIRO_CONFIG")) && sudo cat \"\$ENV_PATH\""
        fi
        gcloud compute ssh "$INSTANCE" \
            --project "$PROJECT" --zone "$ZONE" \
            --tunnel-through-iap \
            --command "$REMOTE_READ_CMD" > "$ENV_WORK_FILE"
        chmod 600 "$ENV_WORK_FILE"
    fi
fi

# 3. Parse env file safely via Python (never prints values; blocks disallowed keys).
python3 - "$ENV_WORK_FILE" "$PARSED_JSON" "$EXTRA_KEYS" "$PROJECT" "$PREFIX" "$SYNC_CFG_FILE" "$DRY_RUN" <<'PY'
import json
import os
from pathlib import Path
import re
import sys

env_path = Path(sys.argv[1])
parsed_out = Path(sys.argv[2])
extra_raw = sys.argv[3]
project = sys.argv[4]
prefix = sys.argv[5]
sync_cfg_out = Path(sys.argv[6])
dry_run = sys.argv[7] == "1"

KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
DISALLOWED = {
    "OPENROUTER_API_KEY",
    "OPENAI_AUTH_TOKEN",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
}

values = {}
skipped_disallowed = []
skipped_invalid = []

text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
for raw_line in text.splitlines():
    line = raw_line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    if line.startswith("export "):
        line = line[len("export "):]
    k, _, v = line.partition("=")
    k, v = k.strip(), v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    if not k or not v:
        continue
    if k in DISALLOWED:
        skipped_disallowed.append(k)
        continue
    if not KEY_RE.fullmatch(k):
        skipped_invalid.append(k)
        continue
    values[k] = v

if skipped_disallowed:
    print(f"    Skipping disallowed key(s): {', '.join(sorted(skipped_disallowed))}", file=sys.stderr)
if skipped_invalid:
    print(f"    Skipping invalid key name(s): {', '.join(sorted(skipped_invalid))}", file=sys.stderr)

extra_keys = []
for token in extra_raw.split(","):
    token = token.strip()
    if not token:
        continue
    if token in DISALLOWED or not KEY_RE.fullmatch(token):
        raise SystemExit(f"ERROR: invalid or disallowed --extra-keys entry: {token}")
    extra_keys.append(token)

if not values and not dry_run:
    raise SystemExit("ERROR: no valid API keys found in source env file")

fd = os.open(parsed_out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    json.dump(values, fh)

managed_keys = sorted(set(values.keys()) | set(extra_keys))
sync_cfg = {
    "enabled": True,
    "project": project,
    "prefix": prefix,
    "keys": managed_keys if managed_keys else [
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "XAI_API_KEY",
        "META_API_KEY",
        "EXA_API_KEY",
        "TAVILY_API_KEY",
    ],
    "required_keys": [],
    "replace": False,
    "timeout_sec": 10,
}
sync_cfg_out.write_text(json.dumps(sync_cfg, indent=2) + "\n", encoding="utf-8")

if values:
    print(f"    Keys to upload : {', '.join(sorted(values))}")
elif dry_run:
    print("    Keys to upload : (would be discovered from remote env file on forecast-prod)")
if extra_keys:
    print(f"    Extra sync keys: {', '.join(sorted(extra_keys))}")
PY

# 4. Plan summary and confirmation prompt.
echo ""
echo "==> Planned actions"
echo "    1. Enable secretmanager.googleapis.com in project '$PROJECT'"
echo "    2. Create/update per-key secrets '${PREFIX}<KEY>' (values streamed via stdin, never printed)"
echo "    3. Grant 'serviceAccount:${VM_SA}' minimal per-secret 'roles/secretmanager.secretAccessor'"
if [ "$SKIP_REMOTE_VERIFY" -eq 0 ]; then
    echo "    4. Install '${REMOTE_SYNC_CONFIG}' on '${INSTANCE}' (mode 0640, root:${FORECAST_GROUP})"
    if [ "$INSTALL_SYSTEMD" -eq 1 ]; then
        echo "    5. Install & enable fri-secrets-sync.service + fri-secrets-sync.timer on '${INSTANCE}'"
        echo "    6. Verify sync helper on '${INSTANCE}' (--dry-run, then live sync as '${FORECAST_USER}')"
    else
        echo "    5. Verify sync helper on '${INSTANCE}' (--dry-run, then live sync as '${FORECAST_USER}')"
    fi
else
    echo "    4. Skip remote configuration & verification (--skip-remote-verify)"
fi

if [ "$DRY_RUN" -eq 1 ]; then
    echo ""
    echo "==> Dry-run summary (commands that would run):"
    echo "    gcloud services enable secretmanager.googleapis.com --project $PROJECT"
    python3 - "$PARSED_JSON" "$PROJECT" "$PREFIX" "$VM_SA" <<'PY'
import json, sys
from pathlib import Path
values = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
project, prefix, vm_sa = sys.argv[2], sys.argv[3], sys.argv[4]
for key in sorted(values):
    secret = f"{prefix}{key}"
    print(f"    gcloud secrets create {secret} --project {project} --replication-policy=automatic  # if absent")
    print(f"    gcloud secrets versions add {secret} --project {project} --data-file=-             # if changed")
    print(f"    gcloud secrets add-iam-policy-binding {secret} --project {project} --member=serviceAccount:{vm_sa} --role=roles/secretmanager.secretAccessor")
PY
    if [ "$SKIP_REMOTE_VERIFY" -eq 0 ]; then
        echo "    gcloud compute ssh $INSTANCE --project $PROJECT --zone $ZONE --tunnel-through-iap --command 'install $REMOTE_SYNC_CONFIG & verify dashboardctl airo sync-secrets'"
    fi
    echo "Dry run complete; no changes were made."
    exit 0
fi

if [ "$ASSUME_YES" -ne 1 ]; then
    echo ""
    printf "Proceed? [y/N] "
    read -r REPLY
    case "$REPLY" in
        y|Y|yes|YES) ;;
        *) echo "Aborted."; exit 0 ;;
    esac
fi

# 5. Enable Secret Manager API.
echo "==> Enabling secretmanager.googleapis.com in $PROJECT"
gcloud services enable secretmanager.googleapis.com --project "$PROJECT" --quiet

# 6. Upload secrets (idempotent via SHA-256 comparison in Python; never prints values) & grant per-secret IAM.
echo "==> Syncing secrets to GCP Secret Manager & granting minimal per-secret IAM"
python3 - "$PARSED_JSON" "$PROJECT" "$PREFIX" "$VM_SA" <<'PY'
import hashlib
import json
from pathlib import Path
import subprocess
import sys

values = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
project, prefix, vm_sa = sys.argv[2], sys.argv[3], sys.argv[4]

def run_gcloud(args, *, stdin_bytes=None, check=True):
    proc = subprocess.run(
        ["gcloud", *args],
        input=stdin_bytes,
        capture_output=True,
        check=False,
    )
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise SystemExit(f"ERROR: gcloud {' '.join(args[:3])} failed (exit {proc.returncode}): {err}")
    return proc

for key in sorted(values):
    secret = f"{prefix}{key}"
    local_bytes = values[key].encode("utf-8")
    local_hash = hashlib.sha256(local_bytes).hexdigest()

    desc = run_gcloud(["secrets", "describe", secret, "--project", project], check=False)
    if desc.returncode != 0:
        run_gcloud([
            "secrets", "create", secret,
            "--project", project,
            "--replication-policy=automatic",
            "--labels=managed-by=fri-ops,service=forecast-prod",
            "--quiet",
        ])
        created_tag = "created"
    else:
        created_tag = "exists"

    existing = run_gcloud(
        ["secrets", "versions", "access", "latest", "--secret", secret, "--project", project],
        check=False,
    )
    if existing.returncode == 0:
        remote_bytes = existing.stdout.rstrip(b"\r\n")
        remote_hash = hashlib.sha256(remote_bytes).hexdigest()
    else:
        remote_hash = None

    if remote_hash == local_hash:
        version_tag = "version unchanged"
    else:
        run_gcloud(
            ["secrets", "versions", "add", secret, "--project", project, "--data-file=-", "--quiet"],
            stdin_bytes=local_bytes,
        )
        version_tag = "new version uploaded"

    run_gcloud([
        "secrets", "add-iam-policy-binding", secret,
        "--project", project,
        "--member", f"serviceAccount:{vm_sa}",
        "--role", "roles/secretmanager.secretAccessor",
        "--quiet",
    ])
    print(f"    {secret}: {created_tag}, {version_tag}, IAM granted")
PY

if [ "$SKIP_REMOTE_VERIFY" -eq 1 ]; then
    echo "==> Done (GCP Secret Manager + IAM configured; remote verify skipped)."
    exit 0
fi

# 7. Install /etc/fri-dashboards/secrets-sync.json on forecast-prod & verify end-to-end.
echo "==> Installing $REMOTE_SYNC_CONFIG on $INSTANCE"
SYNC_CFG_B64="$(python3 -c 'import base64, pathlib, sys; print(base64.b64encode(pathlib.Path(sys.argv[1]).read_bytes()).decode("ascii"))' "$SYNC_CFG_FILE")"

REMOTE_SETUP_CMD="$(cat <<EOF
set -euo pipefail
sudo install -d -m 755 -o root -g ${FORECAST_GROUP} "$(dirname "$REMOTE_SYNC_CONFIG")"
printf '%s' '${SYNC_CFG_B64}' | base64 -d | sudo tee '${REMOTE_SYNC_CONFIG}.tmp' >/dev/null
sudo chown root:${FORECAST_GROUP} '${REMOTE_SYNC_CONFIG}.tmp'
sudo chmod 0640 '${REMOTE_SYNC_CONFIG}.tmp'
sudo mv '${REMOTE_SYNC_CONFIG}.tmp' '${REMOTE_SYNC_CONFIG}'
EOF
)"

gcloud compute ssh "$INSTANCE" \
    --project "$PROJECT" --zone "$ZONE" \
    --tunnel-through-iap \
    --command "$REMOTE_SETUP_CMD"

if [ "$INSTALL_SYSTEMD" -eq 1 ]; then
    echo "==> Installing & enabling fri-secrets-sync.service + fri-secrets-sync.timer on $INSTANCE"
    REMOTE_SYSTEMD_CMD="$(cat <<EOF
set -euo pipefail
AIRO_ROOT="\$(python3 -c 'import json, pathlib; print(pathlib.Path(json.loads(pathlib.Path("${AIRO_CONFIG}").read_text())["root"]).expanduser().resolve())')"
OPS_EXAMPLES="\$AIRO_ROOT/current/code/packages/ops/examples"
sudo cp "\$OPS_EXAMPLES/fri-secrets-sync.service" /etc/systemd/system/fri-secrets-sync.service
sudo cp "\$OPS_EXAMPLES/fri-secrets-sync.timer" /etc/systemd/system/fri-secrets-sync.timer
sudo systemctl daemon-reload
sudo systemctl enable --now fri-secrets-sync.timer
EOF
)"
    gcloud compute ssh "$INSTANCE" \
        --project "$PROJECT" --zone "$ZONE" \
        --tunnel-through-iap \
        --command "$REMOTE_SYSTEMD_CMD"
fi

echo "==> Verifying sync helper on $INSTANCE (dry-run, then live sync)"
REMOTE_VERIFY_CMD="$(cat <<EOF
set -euo pipefail
sudo -u ${FORECAST_USER} /usr/local/bin/dashboardctl airo sync-secrets --dry-run
sudo -u ${FORECAST_USER} /usr/local/bin/dashboardctl airo sync-secrets
AIRO_ROOT="\$(python3 -c 'import json, pathlib; print(pathlib.Path(json.loads(pathlib.Path("${AIRO_CONFIG}").read_text())["root"]).expanduser().resolve())')"
ENV_FILE="\$AIRO_ROOT/home/.config/fri-forecaster/env"
MODE="\$(stat -c '%a' "\$ENV_FILE")"
echo "Verified env file mode: \$MODE"
[ "\$MODE" = "600" ]
sudo -u ${FORECAST_USER} FORECASTER_ENV_FILE="\$ENV_FILE" "\$AIRO_ROOT/current/code/.venv/bin/python" -m fri_forecaster.keys
EOF
)"

gcloud compute ssh "$INSTANCE" \
    --project "$PROJECT" --zone "$ZONE" \
    --tunnel-through-iap \
    --command "$REMOTE_VERIFY_CMD"

echo ""
echo "==> Bootstrap complete! forecast-prod is now syncing API keys from GCP Secret Manager."
