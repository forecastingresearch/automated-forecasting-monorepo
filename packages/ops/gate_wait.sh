#!/usr/bin/env bash
# Wait until forecast-prod's sshd accepts a TCP connection: gate_wait.sh
#
# Used by .github/workflows/dashboard-*.yml after the job joins the tailnet.
# A node that has just joined is not reachable at once: the server only
# accepts its packets after the coordination server has told it about the new
# peer. This waits for that, so the first gate command does not fail on a
# route that is seconds from being ready. It opens and closes a connection and
# sends nothing. The host is never printed (the logs are public).
# Reads from the environment:
#   GATE_HOST          ssh destination, user@host (host: tailnet IP or name)
#   GATE_PORT          optional, default 22
#   GATE_WAIT_SECONDS  optional, default 120
set -euo pipefail
: "${GATE_HOST:?GATE_HOST is not set}"
host=${GATE_HOST##*@}
port=${GATE_PORT:-22}
limit=${GATE_WAIT_SECONDS:-120}

SECONDS=0
while :; do
    if timeout 5 bash -c 'exec 3<>"/dev/tcp/$0/$1"' "$host" "$port" 2> /dev/null; then
        echo "server reachable after ${SECONDS}s"
        exit 0
    fi
    if [ "$SECONDS" -ge "$limit" ]; then
        echo "server not reachable over the tailnet after ${SECONDS}s" >&2
        exit 69
    fi
    sleep 3
done
