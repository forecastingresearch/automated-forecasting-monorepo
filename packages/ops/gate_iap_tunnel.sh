#!/usr/bin/env bash
# Manage a background GCP IAP TCP tunnel to forecast-prod's sshd on 127.0.0.1:GATE_PORT.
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
# Reads from the environment, never from arguments:
#   GCP_PROJECT   GCP project ID
#   GCP_ZONE      GCE zone (e.g. us-west1-b)
#   GCP_INSTANCE  GCE instance name (e.g. forecast-prod)
#   GATE_PORT     local tunnel port (default 2222)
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

port=${GATE_PORT:-2222}
nohup gcloud compute start-iap-tunnel "$GCP_INSTANCE" 22 \
    --project="$GCP_PROJECT" \
    --zone="$GCP_ZONE" \
    --local-host-port="127.0.0.1:${port}" \
    --quiet > "$log_file" 2>&1 < /dev/null &
echo "$!" > "$pid_file"
echo "started IAP tunnel"
