#!/usr/bin/env bash
# Encrypted nightly backup of forecast-prod accrued state to Cloudflare R2 (fri-backups).
#
# Reads credentials from --env-file (default /etc/fri-dashboards/backup.env, chmod 600):
#   AWS_ACCESS_KEY_ID      R2 S3 API access key ID
#   AWS_SECRET_ACCESS_KEY  R2 S3 API secret access key
#   RESTIC_REPOSITORY      s3:https://<account_id>.r2.cloudflarestorage.com/fri-backups/forecast-prod
#   RESTIC_PASSWORD        restic encryption passphrase
#   BACKUP_PATHS           space-separated paths to back up (default: /srv/forecast/*/state /srv/forecast/*/home/.config /etc/fri-dashboards)
set -euo pipefail
env_file=${1:-/etc/fri-dashboards/backup.env}
[ -r "$env_file" ] || { echo "backup env file not readable: $env_file" >&2; exit 2; }
set -a
# shellcheck disable=SC1090
. "$env_file"
set +a

: "${AWS_ACCESS_KEY_ID:?missing AWS_ACCESS_KEY_ID}"
: "${AWS_SECRET_ACCESS_KEY:?missing AWS_SECRET_ACCESS_KEY}"
: "${RESTIC_REPOSITORY:?missing RESTIC_REPOSITORY}"
: "${RESTIC_PASSWORD:?missing RESTIC_PASSWORD}"

if ! restic snapshots --json >/dev/null 2>&1; then
    restic init
fi

# Collect existing paths safely.
paths=()
for p in /srv/forecast/airo/state /srv/forecast/airo/home/.config /srv/forecast/rsi/state /srv/forecast/eeai/state /etc/fri-dashboards; do
    [ -e "$p" ] && paths+=("$p")
done
[ "${#paths[@]}" -gt 0 ] || { echo "no backup paths found" >&2; exit 1; }

restic backup --one-file-system --exclude-caches "${paths[@]}"
restic forget --prune --keep-daily 14 --keep-weekly 8 --keep-monthly 6
