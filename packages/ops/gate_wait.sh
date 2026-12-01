#!/usr/bin/env bash
# Wait until forecast-prod's sshd accepts a TCP connection: gate_wait.sh
#
# Used by .github/workflows/dashboard-*.yml after the job joins the tailnet or
# starts the IAP tunnel. Neither route is ready at once: a node that has just
# joined is only accepted after the coordination server has told the server
# about the new peer, and gcloud tests the tunnel before it listens. This waits
# for that, so the first gate command does not fail on a route that is seconds
# from being ready. It opens and closes a connection and sends nothing. The
# host is never printed (the logs are public).
# Reads from the environment (gate_route.sh has the details):
#   GATE_HOST            ssh destination, user@host (host: tailnet IP or name)
#   GATE_PORT            the server's sshd port; optional, default 22
#   GATE_TRANSPORT       optional: direct (default) or iap
#   GATE_IAP_LOCAL_PORT  iap only: local end of the tunnel, default 2222
#   GATE_WAIT_SECONDS    optional, default 120
set -euo pipefail
# shellcheck source=packages/ops/gate_route.sh
. "$(dirname "${BASH_SOURCE[0]}")/gate_route.sh"
host=$gate_connect_host
port=$gate_connect_port
limit=${GATE_WAIT_SECONDS:-120}

SECONDS=0
while :; do
    if timeout 5 bash -c 'exec 3<>"/dev/tcp/$0/$1"' "$host" "$port" 2> /dev/null; then
        echo "server reachable after ${SECONDS}s"
        exit 0
    fi
    if [ "$SECONDS" -ge "$limit" ]; then
        echo "server not reachable after ${SECONDS}s" >&2
        exit 69
    fi
    sleep 3
done
