#!/usr/bin/env bash
# Liveness check of a dashboard's public URL after a deploy or rollback:
#   public_url_check.sh [OUTPUT_FILE]
#
# Used by .github/workflows/dashboard-deploy.yml and dashboard-rollback.yml.
# The log is public, so nothing here names the URL, the host or an address:
# curl's own messages would, and are dropped. What is printed instead is the
# HTTP status, or, when no status came back, curl's exit code, what that code
# means, and how far the attempt got (seconds until DNS, TCP and TLS were done;
# 0 means that stage was not reached). Redirects are not followed.
#
# An attempt that gets no answer (DNS, connect, TLS, timeout, reset) or a
# 408, 429 or 5xx is tried again, since a site can blink right after a
# deploy; any other status is final at once. The last attempt decides. The one
# line written to OUTPUT_FILE goes into the run summary.
#
# What counts as healthy depends on the dashboard:
#   airo, rsi  public: 200, or a redirect. 401 and 403 are failures: that is
#              what a broken public site answers (WAF block, missing object,
#              file permissions).
#   eeai       access-protected: also 401, 403 (and a sign-in redirect).
#
# Reads from the environment:
#   DASHBOARD   airo, eeai or rsi
#   PUBLIC_URL  the URL; empty means not configured, and the check is skipped
#   PUBLIC_URL_RETRIES (3), PUBLIC_URL_RETRY_DELAY (5 s), PUBLIC_URL_TIMEOUT
#   (30 s per attempt)  optional; whole numbers
set -euo pipefail
out=${1:-/dev/null}
case "${DASHBOARD:-}" in
    airo | rsi) healthy=' 200 301 302 303 307 308 ' ;;
    eeai) healthy=' 200 301 302 303 307 308 401 403 ' ;;
    *) echo "::error::unknown dashboard"; exit 64 ;;
esac
if [ -z "${PUBLIC_URL:-}" ]; then
    echo "::warning::DASHBOARD_PUBLIC_URL_$DASHBOARD is not set; public check skipped."
    echo "Public URL: not configured (check skipped)" | tee "$out"
    exit 0
fi
retries=${PUBLIC_URL_RETRIES:-3} delay=${PUBLIC_URL_RETRY_DELAY:-5} timeout=${PUBLIC_URL_TIMEOUT:-30}
for number in "$retries" "$delay" "$timeout"; do
    case "$number" in '' | *[!0-9]*) echo "::error::public URL check: retries, delay and timeout must be whole numbers"; exit 64 ;; esac
done

# What a curl exit code means, in words that name no host.
failure() {
    case "$1" in
        5 | 6) echo 'DNS lookup failed' ;;
        7) echo 'could not connect' ;;
        28) echo 'timed out' ;;
        35) echo 'TLS handshake failed' ;;
        51 | 60) echo 'TLS certificate not accepted' ;;
        52) echo 'connected, but the server sent nothing' ;;
        55 | 56) echo 'connection dropped' ;;
        *) echo 'request failed' ;;
    esac
}

# A duration curl reported, printed only if it is one plain number: an address
# is digits and dots too.
seconds() {
    case "$1" in '' | *[!0-9.]* | *.*.*) echo '?' ;; *) echo "${1}s" ;; esac
}

attempts=$((retries + 1)) attempt=0
while :; do
    attempt=$((attempt + 1)) status=0
    answer=$(curl -s -o /dev/null -w '%{http_code} %{time_namelookup} %{time_connect} %{time_appconnect} %{time_total}' \
        --max-time "$timeout" "$PUBLIC_URL" 2> /dev/null) || status=$?
    read -r code dns tcp tls total _ <<< "$answer - - - - -" || true
    case "$code" in [1-9][0-9][0-9]) ;; *) code=none ;; esac
    if [ "$code" = none ]; then
        [ "$status" != 0 ] || status=unknown
        detail="curl exit $status: $(failure "$status")"
        echo "attempt $attempt of $attempts: no HTTP answer ($detail; dns $(seconds "$dns"), connect $(seconds "$tcp"), tls $(seconds "$tls"), total $(seconds "$total"))"
        retry=1
    else
        detail=''
        echo "attempt $attempt of $attempts: HTTP $code"
        case "$code" in 408 | 429 | 5??) retry=1 ;; *) retry=0 ;; esac
    fi
    [ "$retry" = 1 ] && [ "$attempt" -lt "$attempts" ] || break
    sleep "$delay"
done

line="Public URL answered HTTP $code"
[ -z "$detail" ] || line="$line ($detail)"
[ "$attempt" = 1 ] || line="$line, attempt $attempt of $attempts"
echo "$line" | tee "$out"
case "$healthy" in
    *" $code "*) ;;
    *) echo "::error::public URL check failed (HTTP $code${detail:+; $detail})"; exit 1 ;;
esac
