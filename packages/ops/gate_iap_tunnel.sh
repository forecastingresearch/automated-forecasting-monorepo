#!/usr/bin/env bash
# Manage a background GCP IAP TCP tunnel from 127.0.0.1 to forecast-prod's sshd.
#
# Usage:
#   packages/ops/gate_iap_tunnel.sh          # start tunnel (default)
#   packages/ops/gate_iap_tunnel.sh start
#   packages/ops/gate_iap_tunnel.sh stop
#
# Used by .github/workflows/dashboard-*.yml when GCP Workload Identity Federation
# is configured instead of Tailscale. All output is captured to a temp file and
# never printed (the repository and its workflow logs are public).
#
# The two ports are separate settings and never stand in for each other:
#   GATE_PORT            the server's sshd port, the remote end (default 22).
#                        Same meaning as on the Tailscale route.
#   GATE_IAP_LOCAL_PORT  the local end on the runner (default 2222).
# On start, GATE_TRANSPORT=iap and GATE_IAP_LOCAL_PORT are written to
# $GITHUB_ENV, so the gate_wait.sh and gate_ssh.sh steps that follow connect to
# the local end (see gate_route.sh).
#
# Reads from the environment, never from arguments:
#   GCP_PROJECT   GCP project ID
#   GCP_ZONE      GCE zone (e.g. us-west1-b)
#   GCP_INSTANCE  GCE instance name (e.g. forecast-prod)
set -euo pipefail
mode=${1:-start}
log_dir=${RUNNER_TEMP:-/tmp}
pid_file="$log_dir/iap-tunnel.pid"
log_file="$log_dir/iap-tunnel.log"

if [ "$mode" = stop ]; then
    if [ -f "$pid_file" ]; then
        read -r pid < "$pid_file" || true
        [ -z "${pid:-}" ] || kill "$pid" 2> /dev/null || true
        rm -f "$pid_file"
    fi
    exit 0
fi

[ "$mode" = start ] || { echo "usage: gate_iap_tunnel.sh [start|stop]" >&2; exit 64; }
: "${GCP_PROJECT:?GCP_PROJECT is not set}"
: "${GCP_ZONE:?GCP_ZONE is not set}"
: "${GCP_INSTANCE:?GCP_INSTANCE is not set}"

remote_port=${GATE_PORT:-22}
local_port=${GATE_IAP_LOCAL_PORT:-2222}
for port in "$remote_port" "$local_port"; do
    case "$port" in
        '' | *[!0-9]*) echo "GATE_PORT and GATE_IAP_LOCAL_PORT must be numbers" >&2; exit 64 ;;
    esac
done

nohup gcloud compute start-iap-tunnel "$GCP_INSTANCE" "$remote_port" \
    --project="$GCP_PROJECT" \
    --zone="$GCP_ZONE" \
    --local-host-port="127.0.0.1:${local_port}" \
    --quiet > "$log_file" 2>&1 < /dev/null &
echo "$!" > "$pid_file"
if [ -n "${GITHUB_ENV:-}" ]; then
    {
        echo "GATE_TRANSPORT=iap"
        echo "GATE_IAP_LOCAL_PORT=${local_port}"
    } >> "$GITHUB_ENV"
fi
echo "started IAP tunnel"
