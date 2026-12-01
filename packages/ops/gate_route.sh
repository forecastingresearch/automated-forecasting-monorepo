# Sourced by gate_wait.sh and gate_ssh.sh: where to connect for the chosen route.
#
# GATE_TRANSPORT (written to $GITHUB_ENV by gate_iap_tunnel.sh; unset = direct):
#   direct  connect to the host in GATE_HOST on GATE_PORT (default 22). This is
#           the Tailscale route: GATE_HOST is user@<tailnet address>.
#   iap     connect to the local end of the IAP tunnel, 127.0.0.1 on
#           GATE_IAP_LOCAL_PORT (default 2222). Only the account name of
#           GATE_HOST is used; its host part is ignored. GATE_PORT is the
#           server's sshd port, which gate_iap_tunnel.sh forwards to, and is
#           never used as the local port. The host key is looked up under the
#           fixed name GATE_IAP_HOST_KEY_ALIAS (default forecast-prod), so the
#           pinned known_hosts line does not depend on the local port.
#
# Sets: gate_transport gate_user gate_connect_host gate_connect_port gate_key_alias
# shellcheck shell=bash
: "${GATE_HOST:?GATE_HOST is not set}"
gate_transport=${GATE_TRANSPORT:-direct}
gate_user=
case "$GATE_HOST" in *@*) gate_user=${GATE_HOST%@*} ;; esac
gate_key_alias=
case "$gate_transport" in
    direct)
        gate_connect_host=${GATE_HOST##*@}
        gate_connect_port=${GATE_PORT:-22}
        ;;
    iap)
        [ -n "$gate_user" ] || { echo "GATE_HOST must be user@host for the IAP route" >&2; exit 64; }
        gate_connect_host=127.0.0.1
        gate_connect_port=${GATE_IAP_LOCAL_PORT:-2222}
        gate_key_alias=${GATE_IAP_HOST_KEY_ALIAS:-forecast-prod}
        ;;
    *)
        echo "unknown GATE_TRANSPORT (expected direct or iap)" >&2
        exit 64
        ;;
esac
case "$gate_connect_port" in
    '' | *[!0-9]*) echo "the gate port must be a number" >&2; exit 64 ;;
esac
