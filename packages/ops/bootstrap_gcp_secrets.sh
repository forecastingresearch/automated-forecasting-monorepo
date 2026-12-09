#!/usr/bin/env bash
# 2-minute Mac (or operator workstation) bootstrap for GCP Secret Manager on forecast-prod.
#
# What it does (idempotent, never echoes secret values):
#   1. Enables secretmanager.googleapis.com in the target GCP project.
#   2. Discovers forecast-prod's attached VM service account & checks its OAuth scopes.
#   3. Discovers AIRO root, env file path, and service user/group on forecast-prod via sudo.
#   4. Reads existing forecasting API keys from forecast-prod (or --source-env-file)
#      into an ephemeral 0600 file and uploads/updates per-key secrets (<prefix><KEY>).
#   5. Grants the VM service account minimal per-secret roles/secretmanager.secretAccessor.
#   6. Installs /usr/local/lib/fri-dashboards/sync_gcp_secrets.py and
#      /etc/fri-dashboards/secrets-sync.json on forecast-prod (plus optional
#      fri-secrets-sync.service/.timer) and verifies the sync helper end-to-end.
#
# Usage:
#   packages/ops/bootstrap_gcp_secrets.sh --project <gcp-project> --zone <gcp-zone> [OPTIONS]
#
# Compatible with macOS bash 3.2+ and Linux bash.
# Run with --dry-run first to inspect every action without mutating GCP or forecast-prod.
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOCAL_HELPER_PY="$SCRIPT_DIR/sync_gcp_secrets.py"
LOCAL_TIMER_UNIT="$SCRIPT_DIR/examples/fri-secrets-sync.timer"

PROJECT="${GCP_PROJECT:-}"
ZONE="${GCP_ZONE:-}"
INSTANCE="${GCP_INSTANCE:-forecast-prod}"
PREFIX="fri-forecaster-"
SOURCE_ENV_FILE=""
REMOTE_ENV_FILE=""
AIRO_CONFIG="/etc/fri-dashboards/airo.json"
REMOTE_SYNC_CONFIG="/etc/fri-dashboards/secrets-sync.json"
REMOTE_HELPER_PATH="/usr/local/lib/fri-dashboards/sync_gcp_secrets.py"
FORECAST_USER=""
FORECAST_GROUP=""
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
                               (default: resolved with sudo from /etc/fri-dashboards/airo.json)
  --extra-keys K1,K2,...       Additional optional key names to include in secrets-sync.json
                               (e.g. META_API_KEY) so adding them later in GCP Console syncs automatically

Remote setup options:
  --airo-config PATH           AIRO config path on forecast-prod (default: /etc/fri-dashboards/airo.json)
  --remote-sync-config PATH    Sync config path on forecast-prod (default: /etc/fri-dashboards/secrets-sync.json)
  --remote-helper-path PATH    Install path for sync_gcp_secrets.py on forecast-prod
                               (default: /usr/local/lib/fri-dashboards/sync_gcp_secrets.py)
  --forecast-user USER         Override forecasting Unix user on forecast-prod (default: auto-detected)
  --forecast-group GROUP       Override forecasting Unix group on forecast-prod (default: auto-detected)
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
        --remote-helper-path) REMOTE_HELPER_PATH="${2:?missing value for --remote-helper-path}"; shift 2 ;;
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

validate_safe_path() {
    local label="$1"
    local val="$2"
    [ -n "$val" ] || die "$label cannot be empty"
    case "$val" in
        /*) ;;
        *) die "$label must be an absolute path: $val" ;;
    esac
    if [ "$(printf '%s' "$val" | wc -l | tr -d ' ')" -ne 0 ]; then
        die "$label cannot contain newlines"
    fi
    if ! printf '%s' "$val" | grep -Eq '^/[A-Za-z0-9._/@:+-]+$'; then
        die "$label contains unsupported characters: $val"
    fi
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
if [ -n "$FORECAST_USER" ] && ! printf '%s' "$FORECAST_USER" | grep -Eq '^[a-z_][a-z0-9_-]{0,31}$'; then
    die "invalid --forecast-user: $FORECAST_USER"
fi
if [ -n "$FORECAST_GROUP" ] && ! printf '%s' "$FORECAST_GROUP" | grep -Eq '^[a-z_][a-z0-9_-]{0,31}$'; then
    die "invalid --forecast-group: $FORECAST_GROUP"
fi

validate_safe_path "--airo-config" "$AIRO_CONFIG"
validate_safe_path "--remote-sync-config" "$REMOTE_SYNC_CONFIG"
validate_safe_path "--remote-helper-path" "$REMOTE_HELPER_PATH"
if [ -n "$REMOTE_ENV_FILE" ]; then
    validate_safe_path "--remote-env-file" "$REMOTE_ENV_FILE"
fi

if [ "$SKIP_REMOTE_VERIFY" -eq 0 ]; then
    [ -r "$LOCAL_HELPER_PY" ] || die "local sync helper not found: $LOCAL_HELPER_PY"
    if [ "$INSTALL_SYSTEMD" -eq 1 ]; then
        [ -r "$LOCAL_TIMER_UNIT" ] || die "local timer template not found: $LOCAL_TIMER_UNIT"
    fi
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

WORK_DIR=""
cleanup() {
    if [ -n "${WORK_DIR:-}" ]; then
        rm -rf "$WORK_DIR"
    fi
}
trap cleanup EXIT

TMP_BASE="${TMPDIR:-/tmp}"
TMP_BASE="${TMP_BASE%/}"
WORK_DIR="$(mktemp -d "${TMP_BASE}/fri-gcp-secrets.XXXXXX")"
chmod 700 "$WORK_DIR"

ENV_WORK_FILE="$WORK_DIR/source.env"
PARSED_JSON="$WORK_DIR/parsed.json"
SYNC_CFG_FILE="$WORK_DIR/secrets-sync.json"
REMOTE_META_JSON="$WORK_DIR/remote-meta.json"
REMOTE_APPLY_PY="$WORK_DIR/remote-apply.py"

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

RESOLVED_AIRO_ROOT=""
RESOLVED_REMOTE_ENV_FILE="$REMOTE_ENV_FILE"
EFF_USER="${FORECAST_USER:-forecast}"
EFF_GROUP="${FORECAST_GROUP:-forecast}"

# 2. Discover remote AIRO root, env file, and owning service user/group using sudo (live runs needing VM).
NEEDS_REMOTE_SSH=0
if [ -z "$SOURCE_ENV_FILE" ] || [ "$SKIP_REMOTE_VERIFY" -eq 0 ]; then
    NEEDS_REMOTE_SSH=1
fi

if [ "$NEEDS_REMOTE_SSH" -eq 1 ] && [ "$DRY_RUN" -eq 0 ]; then
    echo "==> Inspecting $INSTANCE layout via sudo over IAP SSH"
    DISCOVER_PY="$WORK_DIR/remote-discover.py"
    python3 - "$AIRO_CONFIG" "$REMOTE_ENV_FILE" "$FORECAST_USER" "$FORECAST_GROUP" "$DISCOVER_PY" <<'PY'
import json
from pathlib import Path
import sys

airo_cfg, remote_env, explicit_user, explicit_group, out_path = sys.argv[1:6]

script = f"""import grp, json, pwd, sys
from pathlib import Path

airo_cfg = Path({airo_cfg!r})
remote_env = {remote_env!r}
explicit_user = {explicit_user!r}
explicit_group = {explicit_group!r}

airo_root = ""
if airo_cfg.is_file():
    cfg = json.loads(airo_cfg.read_text(encoding="utf-8"))
    if cfg.get("root"):
        airo_root = str(Path(cfg["root"]).expanduser().resolve())

if remote_env:
    env_file = str(Path(remote_env).expanduser())
elif airo_root:
    env_file = str(Path(airo_root) / "home" / ".config" / "fri-forecaster" / "env")
else:
    raise SystemExit(f"ERROR: could not resolve env_file from {{airo_cfg}} (pass --remote-env-file)")

owner_user = explicit_user
owner_group = explicit_group
for probe in (Path(env_file), Path(airo_root) if airo_root else None):
    if probe is not None and probe.exists():
        st = probe.stat()
        if not owner_user:
            owner_user = pwd.getpwuid(st.st_uid).pw_name
        if not owner_group:
            owner_group = grp.getgrgid(st.st_gid).gr_name
        break

print(json.dumps({{
    "airo_root": airo_root,
    "env_file": env_file,
    "user": owner_user or "forecast",
    "group": owner_group or "forecast",
}}))
"""
Path(out_path).write_text(script, encoding="utf-8")
PY

    gcloud compute ssh "$INSTANCE" \
        --project "$PROJECT" --zone "$ZONE" \
        --tunnel-through-iap \
        --ssh-flag="-T" \
        --command "sudo python3 -" < "$DISCOVER_PY" > "$REMOTE_META_JSON"

    # Extract discovered metadata cleanly via Python (also validates user/group names).
    META_LINES="$(python3 - "$REMOTE_META_JSON" <<'PY'
import json
from pathlib import Path
import re
import sys

raw = Path(sys.argv[1]).read_text(encoding="utf-8").strip()
data = None
for line in reversed(raw.splitlines()):
    line = line.strip()
    if line.startswith("{") and line.endswith("}"):
        try:
            data = json.loads(line)
            break
        except json.JSONDecodeError:
            pass
if not isinstance(data, dict) or not data.get("env_file"):
    raise SystemExit("ERROR: failed to parse remote layout discovery JSON from forecast-prod")

user = str(data.get("user") or "forecast")
group = str(data.get("group") or "forecast")
if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user):
    raise SystemExit(f"ERROR: unsafe remote user name: {user!r}")
if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", group):
    raise SystemExit(f"ERROR: unsafe remote group name: {group!r}")

print(data.get("airo_root", ""))
print(data["env_file"])
print(user)
print(group)
PY
)"
    RESOLVED_AIRO_ROOT="$(printf '%s\n' "$META_LINES" | sed -n '1p')"
    RESOLVED_REMOTE_ENV_FILE="$(printf '%s\n' "$META_LINES" | sed -n '2p')"
    EFF_USER="$(printf '%s\n' "$META_LINES" | sed -n '3p')"
    EFF_GROUP="$(printf '%s\n' "$META_LINES" | sed -n '4p')"
    echo "    Remote env file: $RESOLVED_REMOTE_ENV_FILE (owner: ${EFF_USER}:${EFF_GROUP})"
fi

# 3. Obtain env file (local file or pulled over IAP SSH with sudo into ephemeral 0600 temp file).
if [ -n "$SOURCE_ENV_FILE" ]; then
    [ -r "$SOURCE_ENV_FILE" ] || die "source env file is not readable: $SOURCE_ENV_FILE"
    echo "==> Reading key names from local file: $SOURCE_ENV_FILE"
    cp "$SOURCE_ENV_FILE" "$ENV_WORK_FILE"
    chmod 600 "$ENV_WORK_FILE"
else
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "==> [dry-run] Would inspect $AIRO_CONFIG and pull existing env file from $INSTANCE via sudo over IAP SSH"
        : > "$ENV_WORK_FILE"
        chmod 600 "$ENV_WORK_FILE"
    else
        echo "==> Pulling existing env file from $INSTANCE via sudo over IAP SSH (ephemeral 0600 temp file)"
        PULL_PY="$WORK_DIR/remote-pull.py"
        python3 - "$RESOLVED_REMOTE_ENV_FILE" "$PULL_PY" <<'PY'
from pathlib import Path
import sys

env_path, out_path = sys.argv[1:3]
script = f"""import sys
from pathlib import Path

p = Path({env_path!r})
if not p.is_file():
    raise SystemExit(f"ERROR: remote env file not found: {{p}}")
sys.stdout.buffer.write(p.read_bytes())
"""
Path(out_path).write_text(script, encoding="utf-8")
PY
        gcloud compute ssh "$INSTANCE" \
            --project "$PROJECT" --zone "$ZONE" \
            --tunnel-through-iap \
            --ssh-flag="-T" \
            --command "sudo python3 -" < "$PULL_PY" > "$ENV_WORK_FILE"
        chmod 600 "$ENV_WORK_FILE"
    fi
fi

# 4. Parse env file safely via Python (never prints values; blocks disallowed keys).
python3 - "$ENV_WORK_FILE" "$PARSED_JSON" "$EXTRA_KEYS" "$PROJECT" "$PREFIX" "$RESOLVED_REMOTE_ENV_FILE" "$SYNC_CFG_FILE" "$DRY_RUN" <<'PY'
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
resolved_remote_env = sys.argv[6]
sync_cfg_out = Path(sys.argv[7])
dry_run = sys.argv[8] == "1"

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
if resolved_remote_env:
    sync_cfg["env_file"] = resolved_remote_env
sync_cfg_out.write_text(json.dumps(sync_cfg, indent=2) + "\n", encoding="utf-8")

if values:
    print(f"    Keys to upload : {', '.join(sorted(values))}")
elif dry_run:
    print("    Keys to upload : (would be discovered from remote env file on forecast-prod)")
if extra_keys:
    print(f"    Extra sync keys: {', '.join(sorted(extra_keys))}")
PY

# 5. Plan summary and confirmation prompt.
echo ""
echo "==> Planned actions"
echo "    1. Enable secretmanager.googleapis.com in project '$PROJECT'"
echo "    2. Create/update per-key secrets '${PREFIX}<KEY>' (values streamed via stdin, never printed)"
echo "    3. Grant 'serviceAccount:${VM_SA}' minimal per-secret 'roles/secretmanager.secretAccessor'"
if [ "$SKIP_REMOTE_VERIFY" -eq 0 ]; then
    echo "    4. Install '${REMOTE_HELPER_PATH}' (0755, root:root) and '${REMOTE_SYNC_CONFIG}' (0640, root:${EFF_GROUP}) on '${INSTANCE}'"
    if [ "$INSTALL_SYSTEMD" -eq 1 ]; then
        echo "    5. Install & enable fri-secrets-sync.service (User=${EFF_USER}, Group=${EFF_GROUP}) + fri-secrets-sync.timer on '${INSTANCE}'"
        echo "    6. Verify sync helper on '${INSTANCE}' (--dry-run, then live sync as '${EFF_USER}')"
    else
        echo "    5. Verify sync helper on '${INSTANCE}' (--dry-run, then live sync as '${EFF_USER}')"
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
        echo "    gcloud compute ssh $INSTANCE --project $PROJECT --zone $ZONE --tunnel-through-iap --command 'sudo python3 -'  # install $REMOTE_HELPER_PATH, $REMOTE_SYNC_CONFIG, optional systemd timer & verify as detected service user"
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

# 6. Enable Secret Manager API.
echo "==> Enabling secretmanager.googleapis.com in $PROJECT"
gcloud services enable secretmanager.googleapis.com --project "$PROJECT" --quiet

# 7. Upload secrets (idempotent via SHA-256 comparison in Python; never prints values) & grant per-secret IAM.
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

# 8. Install sync_gcp_secrets.py, secrets-sync.json, optional systemd timer, and verify end-to-end on forecast-prod.
echo "==> Installing sync helper, config, and verifying end-to-end on $INSTANCE"
python3 - \
    "$LOCAL_HELPER_PY" \
    "$SYNC_CFG_FILE" \
    "$LOCAL_TIMER_UNIT" \
    "$REMOTE_HELPER_PATH" \
    "$REMOTE_SYNC_CONFIG" \
    "$RESOLVED_REMOTE_ENV_FILE" \
    "$RESOLVED_AIRO_ROOT" \
    "$EFF_USER" \
    "$EFF_GROUP" \
    "$INSTALL_SYSTEMD" \
    "$REMOTE_APPLY_PY" <<'PY'
import base64
from pathlib import Path
import sys

(
    local_helper_path,
    local_sync_cfg_path,
    local_timer_path,
    remote_helper_path,
    remote_sync_cfg_path,
    remote_env_file,
    remote_airo_root,
    svc_user,
    svc_group,
    install_systemd_flag,
    out_path,
) = sys.argv[1:12]

install_systemd = install_systemd_flag == "1"
helper_b64 = base64.b64encode(Path(local_helper_path).read_bytes()).decode("ascii")
cfg_b64 = base64.b64encode(Path(local_sync_cfg_path).read_bytes()).decode("ascii")
timer_b64 = (
    base64.b64encode(Path(local_timer_path).read_bytes()).decode("ascii")
    if install_systemd
    else ""
)
service_unit = f"""[Unit]
Description=Sync forecasting API keys from GCP Secret Manager into local 0600 env file
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User={svc_user}
Group={svc_group}
UMask=0077
ExecStart=/usr/bin/python3 {remote_helper_path} --config {remote_sync_cfg_path} --best-effort
NoNewPrivileges=true
PrivateTmp=true
"""
service_b64 = base64.b64encode(service_unit.encode("utf-8")).decode("ascii")

remote_script = f"""import base64
import grp
import os
from pathlib import Path
import pwd
import stat
import subprocess
import sys
import uuid

REMOTE_HELPER = Path({remote_helper_path!r})
REMOTE_SYNC_CFG = Path({remote_sync_cfg_path!r})
REMOTE_ENV_FILE = Path({remote_env_file!r})
REMOTE_AIRO_ROOT = {remote_airo_root!r}
SVC_USER = {svc_user!r}
SVC_GROUP = {svc_group!r}
INSTALL_SYSTEMD = {install_systemd!r}

HELPER_BYTES = base64.b64decode({helper_b64!r})
CFG_BYTES = base64.b64decode({cfg_b64!r})
SERVICE_BYTES = base64.b64decode({service_b64!r})
TIMER_BYTES = base64.b64decode({timer_b64!r}) if INSTALL_SYSTEMD else b""


def atomic_install(path: Path, data: bytes, *, mode: int, uid: int = 0, gid: int = 0, dir_mode: int = 0o755) -> None:
    if not path.parent.exists():
        path.parent.mkdir(parents=True, mode=dir_mode, exist_ok=True)
        os.chmod(path.parent, dir_mode)
    tmp = path.parent / f".{{path.name}}.{{uuid.uuid4().hex}}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        os.fchmod(fd, mode)
        os.fchown(fd, uid, gid)
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp, path)
    finally:
        if fd >= 0:
            os.close(fd)
        tmp.unlink(missing_ok=True)


svc_gid = grp.getgrnam(SVC_GROUP).gr_gid
atomic_install(REMOTE_HELPER, HELPER_BYTES, mode=0o755, uid=0, gid=0)
atomic_install(REMOTE_SYNC_CFG, CFG_BYTES, mode=0o640, uid=0, gid=svc_gid)
print(f"Installed {{REMOTE_HELPER}} (0755) and {{REMOTE_SYNC_CFG}} (0640, root:{{SVC_GROUP}})")

if INSTALL_SYSTEMD:
    atomic_install(Path("/etc/systemd/system/fri-secrets-sync.service"), SERVICE_BYTES, mode=0o644)
    atomic_install(Path("/etc/systemd/system/fri-secrets-sync.timer"), TIMER_BYTES, mode=0o644)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--now", "fri-secrets-sync.timer"], check=True)
    print("Installed and enabled fri-secrets-sync.timer")

print(f"Running dry-run sync as {{SVC_USER}}...")
subprocess.run(
    ["sudo", "-u", SVC_USER, "/usr/bin/python3", str(REMOTE_HELPER), "--config", str(REMOTE_SYNC_CFG), "--dry-run"],
    check=True,
)
print(f"Running live sync as {{SVC_USER}}...")
subprocess.run(
    ["sudo", "-u", SVC_USER, "/usr/bin/python3", str(REMOTE_HELPER), "--config", str(REMOTE_SYNC_CFG)],
    check=True,
)

st = REMOTE_ENV_FILE.lstat()
mode_oct = oct(stat.S_IMODE(st.st_mode))[2:]
owner_name = pwd.getpwuid(st.st_uid).pw_name
group_name = grp.getgrgid(st.st_gid).gr_name
print(f"Verified env file: {{REMOTE_ENV_FILE}} mode={{mode_oct}} owner={{owner_name}}:{{group_name}}")
if stat.S_IMODE(st.st_mode) != 0o600:
    raise SystemExit(f"ERROR: expected env file mode 600, got {{mode_oct}}")
if owner_name != SVC_USER:
    raise SystemExit(f"ERROR: expected env file owner {{SVC_USER}}, got {{owner_name}}")

venv_py = Path(REMOTE_AIRO_ROOT) / "current/code/.venv/bin/python" if REMOTE_AIRO_ROOT else None
if venv_py and venv_py.is_file():
    subprocess.run(
        ["sudo", "-u", SVC_USER, "env", f"FORECASTER_ENV_FILE={{REMOTE_ENV_FILE}}", str(venv_py), "-m", "fri_forecaster.keys"],
        check=True,
    )
"""
Path(out_path).write_text(remote_script, encoding="utf-8")
PY

gcloud compute ssh "$INSTANCE" \
    --project "$PROJECT" --zone "$ZONE" \
    --tunnel-through-iap \
    --ssh-flag="-T" \
    --command "sudo python3 -" < "$REMOTE_APPLY_PY"

echo ""
echo "==> Bootstrap complete! forecast-prod is now syncing API keys from GCP Secret Manager."
