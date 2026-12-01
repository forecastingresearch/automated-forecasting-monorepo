#!/usr/bin/env bash
# Encrypted backup of forecast-prod's accrued state to Cloudflare R2 (fri-backups).
#
#   backup_r2.sh [ENV_FILE]          back up
#   backup_r2.sh [ENV_FILE] --init   create the repository (once), then back up
#
# Nothing schedules this yet: run it by hand, or add a systemd timer on the
# server (HANDOFF.md, "Cloudflare R2"). It is not a job in jobs.json.
#
# Reads credentials from ENV_FILE (default /etc/fri-dashboards/backup.env, chmod 600):
#   AWS_ACCESS_KEY_ID      R2 S3 API access key ID
#   AWS_SECRET_ACCESS_KEY  R2 S3 API secret access key
#   RESTIC_REPOSITORY      s3:https://<account_id>.r2.cloudflarestorage.com/fri-backups/forecast-prod
#   RESTIC_PASSWORD        restic encryption passphrase
#   BACKUP_PATHS           optional: space-separated paths to back up instead of
#                          the default (the three state directories and
#                          /etc/fri-dashboards). Paths with spaces are not supported.
#
# The default leaves out every home directory: /srv/forecast/*/home/.config
# holds provider logins, which do not belong in a third party's storage. Add a
# path to BACKUP_PATHS only after checking what is in it.
#
# The repository is created only by --init. A failed `restic snapshots` (wrong
# password, network error, R2 unavailable) stops the run; it is never taken to
# mean that the repository does not exist.
set -euo pipefail
env_file=/etc/fri-dashboards/backup.env
init=
for arg in "$@"; do
    case "$arg" in
        --init) init=1 ;;
        -*) echo "usage: backup_r2.sh [ENV_FILE] [--init]" >&2; exit 64 ;;
        *) env_file=$arg ;;
    esac
done
[ -r "$env_file" ] || { echo "backup env file not readable: $env_file" >&2; exit 2; }
set -a
# shellcheck disable=SC1090
. "$env_file"
set +a

: "${AWS_ACCESS_KEY_ID:?missing AWS_ACCESS_KEY_ID}"
: "${AWS_SECRET_ACCESS_KEY:?missing AWS_SECRET_ACCESS_KEY}"
: "${RESTIC_REPOSITORY:?missing RESTIC_REPOSITORY}"
: "${RESTIC_PASSWORD:?missing RESTIC_PASSWORD}"

# Collect the paths that exist.
default_paths="/srv/forecast/airo/state /srv/forecast/rsi/state /srv/forecast/eeai/state /etc/fri-dashboards"
paths=()
# shellcheck disable=SC2086
set -f; set -- ${BACKUP_PATHS:-$default_paths}; set +f
for p in "$@"; do
    if [ -e "$p" ]; then paths+=("$p"); else echo "backup path missing, skipped: $p" >&2; fi
done
[ "${#paths[@]}" -gt 0 ] || { echo "no backup paths found" >&2; exit 1; }

if [ -n "$init" ]; then
    restic snapshots --json > /dev/null 2>&1 || restic init
fi
if ! restic snapshots --json > /dev/null 2>&1; then
    echo "cannot read the backup repository; nothing was backed up." >&2
    echo "If it has never been created, run once with --init. Otherwise check the credentials, the passphrase and the network." >&2
    exit 3
fi

restic backup --one-file-system --exclude-caches "${paths[@]}"
restic forget --prune --keep-daily 14 --keep-weekly 8 --keep-monthly 6
