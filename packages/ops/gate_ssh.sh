#!/usr/bin/env bash
# Run one deploy-gate command on forecast-prod: gate_ssh.sh status all
#
# Used by .github/workflows/dashboard-*.yml. The key is a forced-command key
# (see HANDOFF.md), so the server runs deploy_gate.py whatever is sent here.
# Reads, from the environment, never from arguments:
#   GATE_SSH_KEY      private key text (ed25519)
#   GATE_HOST         ssh destination, user@host (host: the server's tailnet IP or name)
#   GATE_KNOWN_HOSTS  pinned known_hosts line(s) for that host
#   GATE_PORT         optional, default 22
set -euo pipefail
: "${GATE_SSH_KEY:?GATE_SSH_KEY is not set}" "${GATE_HOST:?GATE_HOST is not set}"
: "${GATE_KNOWN_HOSTS:?GATE_KNOWN_HOSTS is not set}"
[ "$#" -ge 1 ] || { echo "usage: gate_ssh.sh COMMAND [ARGUMENT...]" >&2; exit 64; }

dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
umask 077
printf '%s\n' "$GATE_SSH_KEY" > "$dir/key"
printf '%s\n' "$GATE_KNOWN_HOSTS" > "$dir/known_hosts"

# -F none: ignore any client config. The host key must match the pinned one;
# nothing is ever added to known_hosts. No agent, no forwarding, no TTY.
ssh -F none -T -i "$dir/key" -p "${GATE_PORT:-22}" \
    -o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes \
    -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$dir/known_hosts" -o GlobalKnownHostsFile=/dev/null \
    -o UpdateHostKeys=no -o ForwardAgent=no -o ClearAllForwardings=yes \
    -o ConnectTimeout=30 -o ServerAliveInterval=30 -o ServerAliveCountMax=6 \
    -- "$GATE_HOST" "$*"
