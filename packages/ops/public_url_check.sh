#!/usr/bin/env bash
# Liveness check of a dashboard's public URL after a deploy or rollback:
#   public_url_check.sh [OUTPUT_FILE]
#
# Used by .github/workflows/dashboard-deploy.yml and dashboard-rollback.yml.
# Prints one line (also written to OUTPUT_FILE) and never the URL: curl's own
# messages would name the host, so they are dropped. Redirects are not followed.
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
code=$(curl -s -o /dev/null -w '%{http_code}' --max-time "${PUBLIC_URL_TIMEOUT:-30}" \
    --retry "${PUBLIC_URL_RETRIES:-3}" --retry-delay 5 "$PUBLIC_URL" 2> /dev/null || true)
case "$code" in '' | 000) code=none ;; esac
echo "Public URL answered HTTP $code" | tee "$out"
case "$healthy" in
    *" $code "*) ;;
    *) echo "::error::public URL check failed (HTTP $code)"; exit 1 ;;
esac
