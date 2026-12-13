#!/usr/bin/env bash
# Trusted admin workstation only. Use existing pinned admin login over IAP.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
repo=forecastingresearch/automated-forecasting-monorepo
remote() {
  [[ ${GCP_PROJECT:-} =~ ^[a-z][a-z0-9-]{4,29}$ && ${GCP_ZONE:-} =~ ^[a-z]+-[a-z0-9]+-[a-z]$ ]] || exit 64
  ssh -oControlPath=none -T -oBatchMode=yes -oForwardAgent=no -oStrictHostKeyChecking=yes \
    -oUpdateHostKeys=no -oHostKeyAlias=forecast-prod -oClearAllForwardings=yes \
    -o"ProxyCommand=gcloud compute start-iap-tunnel forecast-prod 22 --listen-on-stdin --project=$GCP_PROJECT --zone=$GCP_ZONE --quiet" \
    forecast-prod sudo -n /bin/bash -se
}
environments=(production-status production)
case "${1:-}" in
revoke)
  remote <<'END'
set -eu
test "$(hostname -s)" = forecast-prod
test -f /var/lib/forecast-operator/.managed319
for user in forecast-operator forecast-observer; do
  rm -f "/var/lib/$user/.ssh/authorized_keys"
done
rm -f /etc/sudoers.d/forecast-operator /usr/local/sbin/forecast-operator
for user in forecast-observer forecast-operator; do
  if getent passwd "$user" >/dev/null; then userdel "$user"; fi
  if test -d "/var/lib/$user/.ssh"; then rmdir "/var/lib/$user/.ssh"; fi
done
rm -f /var/lib/forecast-operator/.managed319
rmdir /var/lib/forecast-operator /var/lib/forecast-observer
END
  for env in "${environments[@]}"; do
    key=FORECAST_OPERATOR_KEY
    if [[ $env == production-status ]]; then key=FORECAST_OBSERVER_KEY; fi
    names=$(gh secret list -R "$repo" --env "$env" --json name --jq '.[].name')
    if grep -qx "$key" <<<"$names"; then
      gh secret delete "$key" -R "$repo" --env "$env"
    fi
  done
  ;;
install)
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  for env in "${environments[@]}"; do
    key=FORECAST_OPERATOR_KEY
    if [[ $env == production-status ]]; then key=FORECAST_OBSERVER_KEY; fi
    names=$(gh secret list -R "$repo" --env "$env" --json name --jq '.[].name')
    if grep -qx "$key" <<<"$names"; then exit 1; fi
    base="repos/$repo/environments/$env"
    test "$(gh api "$base/deployment-branch-policies" --jq '.total_count == 1 and .branch_policies[0].name == "main" and .branch_policies[0].type == "branch"')" = true
    test "$(gh api "$base" --jq '.deployment_branch_policy.custom_branch_policies and (.name == "production-status" or any(.protection_rules[]; .type == "required_reviewers" and (.reviewers | length) > 0))')" = true
    ssh-keygen -q -t ed25519 -N '' -C "$env" -f "$tmp/$env"
  done
  {
    cat <<'END'
set -eu
umask 077
test "$(hostname -s)" = forecast-prod
test -d /srv/forecasts/jobs
for unit in fri-forecastd fri-forecast-worker; do
  test "$(systemctl show -p User --value "$unit")" = forecast
done
for user in forecast-operator forecast-observer; do
  if getent passwd "$user" >/dev/null || getent group "$user" >/dev/null; then exit 1; fi
done
observer=/var/lib/forecast-observer
home=/var/lib/forecast-operator
bin=/usr/local/sbin/forecast-operator
rule=/etc/sudoers.d/forecast-operator
for path in "$observer" "$home" /var/lib/forecast-evidence "$bin" "$rule"; do test ! -e "$path" && test ! -L "$path" || exit 1; done
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cat > "$tmp/bin" <<'PYTHON'
END
    cat operator319.py
    cat <<'END'
PYTHON
cat > "$tmp/rule" <<'RULE'
forecast-observer ALL=(root) NOPASSWD: /usr/local/sbin/forecast-operator status, /usr/local/sbin/forecast-operator logs
forecast-operator ALL=(root) NOPASSWD: /usr/local/sbin/forecast-operator verify, /usr/local/sbin/forecast-operator preserve, /usr/local/sbin/forecast-operator stop-api, /usr/local/sbin/forecast-operator stop-worker, /usr/local/sbin/forecast-operator start-api, /usr/local/sbin/forecast-operator start-worker, /usr/local/sbin/forecast-operator stop-tunnel, /usr/local/sbin/forecast-operator start-tunnel, /usr/local/sbin/forecast-operator check-restore, /usr/local/sbin/forecast-operator recover, /usr/local/sbin/forecast-operator deploy-service, /usr/local/sbin/forecast-operator rollback-service
RULE
visudo -cf "$tmp/rule"
install -m755 "$tmp/bin" "$tmp/test"
"$tmp/test" status
"$tmp/test" logs
install -d -m755 "$observer" "$observer/.ssh" "$home" "$home/.ssh"
touch "$home/.managed319"
install -d -m700 /var/lib/forecast-evidence
useradd --system --user-group --home-dir "$observer" --no-create-home --shell /bin/sh -p '*' forecast-observer
useradd --system --user-group --home-dir "$home" --no-create-home --shell /bin/sh -p '*' forecast-operator
install -m755 "$tmp/bin" "$bin"
install -m440 "$tmp/rule" "$rule"
cat > "$tmp/keys" <<'KEYS'
END
    printf 'restrict,command="/usr/local/sbin/forecast-operator observe" %s\n' "$(cat "$tmp/production-status.pub")"
    printf 'restrict,command="/usr/local/sbin/forecast-operator operate" %s\n' "$(cat "$tmp/production.pub")"
    cat <<'END'
KEYS
head -1 "$tmp/keys" > "$observer/.ssh/authorized_keys"
tail -1 "$tmp/keys" > "$home/.ssh/authorized_keys"
chmod 644 "$observer/.ssh/authorized_keys" "$home/.ssh/authorized_keys"
if runuser -u forecast-observer -- sudo -n -l "$bin" stop-api >/dev/null 2>&1; then exit 1; fi
runuser -u forecast-observer -- env SSH_ORIGINAL_COMMAND=status "$bin" observe
runuser -u forecast-operator -- env SSH_ORIGINAL_COMMAND=verify "$bin" operate
END
  } | remote
  for env in "${environments[@]}"; do
    key=FORECAST_OPERATOR_KEY
    if [[ $env == production-status ]]; then key=FORECAST_OBSERVER_KEY; fi
    gh secret set "$key" -R "$repo" --env "$env" < "$tmp/$env"
  done
  ;;
*) exit 64 ;;
esac
