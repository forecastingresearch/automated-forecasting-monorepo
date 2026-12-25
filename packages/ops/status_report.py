#!/usr/bin/env python3
"""Turn `status` JSON from the deploy gate into a short Markdown report.

    ssh ... status all | python3 packages/ops/status_report.py --since-hours 6

Reads either one dashboard's status object (with `--dashboard NAME`) or the
`{dashboard: status}` object printed by `status all`. Prints Markdown for a
GitHub job summary and exits 1 when something needs a person: a dashboard
whose status could not be read, unhealthy storage, or a run that failed, was missed, was
interrupted or expired within the window. Informational warnings (such as
`ensemble changed`) keep the exit code 0 while still writing a `:warning:`
Slack payload to `--alert FILE`. Actionable alerts exit 1 and write a
`:rotating_light:` Slack payload tagging the on-call operator.
After a deploy or rollback, `--verify-only [--expect-commit SHA]` still lists
those problems but fails only when the status is unreadable or the selected
release's code is not the expected commit. That is the release's `commit`,
which every deploy mode sets to the deployed SHA. The frontend commit is shown
beside it and is older after a `keep-publication` deploy, by design.

Standard library only. The output goes to a public job summary: it prints
names, commits, timestamps and statuses, a run's short stage/reason, and for an
unreadable dashboard the exit code only, never stderr or other error text.
"""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
import re
import sys

BAD = ('failed', 'missed', 'interrupted', 'expired')
SOFT_ALERT_TITLES = frozenset({
    'backup FAILED',
    'ECI trend needs attention',
    'ensemble changed',
    'condition failed',
    'model substituted',
})
WARNING_ALERT_TITLES = frozenset({
    'ensemble changed',
})
GENERIC_FAILURE_TITLES = frozenset({
    'run FAILED',
    'news fetch failed',
    'run interrupted',
    'preflight FAILED',
    'scheduled job expired',
    'scheduled retry expired',
})
SHA = re.compile(r'[0-9a-f]{40}')
RELEASE = re.compile(r'\d{8}T\d{6}-[0-9a-f]{12}')
RETRY_SUFFIX = re.compile(r'-retry-\d+$')
MODEL_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9 ._()+-]{0,63}')
ENSEMBLE_MEMBER = re.compile(r'[A-Za-z0-9][A-Za-z0-9 ._()+-]{0,63}(?: \(\d{1,3}(?:\.\d)?%\))?')
ENV_VAR = re.compile(r'[A-Z][A-Z0-9_]{1,63}')
# Error texts this report may repeat; anything else is server output.
KNOWN_ERROR = re.compile(r'status exited \d{1,3}|status output was not a JSON object')
# On-call Slack mention included on actionable alerts only (never on warning-only notices).
SLACK_ALERT_MENTION = '<@U0BCNDLG9A7>'

SERVICE_UNIT_KEYS = ('fri-forecastd', 'fri-forecast-worker', 'cloudflared')
SERVICE_UNIT_DEFAULTS = {
    'fri-forecastd': 'fri-forecastd.service',
    'fri-forecast-worker': 'fri-forecast-worker.service',
    'cloudflared': 'cloudflared-forecastd.service',
}
ALLOWED_SERVICE_UNITS = frozenset({
    'fri-forecastd.service',
    'fri-forecast-worker.service',
    'cloudflared-forecastd.service',
    'cloudflared.service',
})
ALLOWED_ACTIVE_STATES = frozenset({
    'active', 'inactive', 'failed', 'activating', 'deactivating',
    'reloading', 'maintenance', 'unknown',
})
ALLOWED_LOAD_STATES = frozenset({
    'loaded', 'not-found', 'bad-setting', 'error', 'masked', 'stub', 'unknown',
})
ALLOWED_SUB_STATES = frozenset({
    'dead', 'condition', 'start-pre', 'start', 'start-post', 'running',
    'exited', 'reload', 'reload-signal', 'reload-notify',
    'stop', 'stop-watchdog', 'stop-sigterm', 'stop-sigkill', 'stop-post',
    'final-watchdog', 'final-sigterm', 'final-sigkill', 'failed',
    'dead-before-auto-restart', 'failed-before-auto-restart',
    'dead-resources-pinned', 'auto-restart', 'auto-restart-queued',
    'cleaning', 'unknown',
})
MAX_SERVICE_COUNT = 1_000_000
QUEUE_COUNT_FIELDS = (
    'queued',
    'running',
    'pending_approval',
    'stalled_queued',
    'stalled_running',
    'dead_worker_running',
)
SLACK_MAX_ALERT_LINES = 15
SLACK_MAX_SERVICE_LINES = 6
DEDUPE_STATE_VERSION = 1
DEDUPE_SKEW_MINUTES = 15
DEFAULT_STATE_RETENTION_HOURS = 48.0
MAX_STATE_ENTRIES = 1000
HEX_SHA256 = re.compile(r'[0-9a-f]{64}')
ALLOWED_HEALTH_REASONS = frozenset({
    'ok', 'auth_required', 'degraded', 'access_not_configured',
    'unexpected_status', 'unexpected_response', 'timeout',
    'connection_failed', 'unknown',
})
ALLOWED_QUEUE_REASONS = frozenset({
    'ok', 'missing_db', 'db_corrupt', 'db_locked', 'schema_error',
    'db_error', 'dead_worker_running', 'stalled_queued', 'stalled_running',
    'unknown',
})
ALLOWED_CONFIG_ERRORS = frozenset({
    'missing_config', 'unreadable_config', 'invalid_config', 'check_failed',
})


def moment(text):
    try:
        value = datetime.fromisoformat(str(text).replace('Z', '+00:00'))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def short(text, limit=120):
    text = ' '.join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def occurrence_key(key):
    return RETRY_SUFFIX.sub('', key) if isinstance(key, str) else key


def job_name(run, fallback):
    job = run.get('job')
    if isinstance(job, dict):
        return job.get('id') or fallback
    return job or fallback


def problems(status, since):
    """Recent bad runs of one dashboard, newest first, one entry per occurrence."""
    recovered = set()
    for source in ('recent_runs', 'scheduled_runs'):
        for run in status.get(source) or []:
            if not isinstance(run, dict) or run.get('status') != 'succeeded':
                continue
            for field in ('key', 'retry_of'):
                value = run.get(field)
                if isinstance(value, str) and value:
                    occ = occurrence_key(value)
                    if occ:
                        recovered.add(occ)
    found = {}
    for source in ('recent_runs', 'scheduled_runs'):
        for run in status.get(source) or []:
            if not isinstance(run, dict) or run.get('status') not in BAD:
                continue
            at = moment(run.get('finished') or run.get('started') or run.get('scheduled') or '')
            if at is None or at < since:
                continue
            raw_key = run.get('key')
            occ_key = (occurrence_key(raw_key) if isinstance(raw_key, str) and raw_key else '') or f"{job_name(run, '')}@{at.isoformat()}"
            if occ_key in recovered:
                continue
            detail = run.get('stage') or run.get('reason') or run.get('error') or ''
            item = {'job': job_name(run, raw_key or occ_key), 'status': run['status'],
                    'at': at, 'detail': short(detail), 'occ': occ_key}
            existing = found.get(occ_key)
            if existing is None or (at > existing['at'] and (source == 'recent_runs' or run['status'] == 'expired')):
                found[occ_key] = item
    return sorted(found.values(), key=lambda item: item['at'], reverse=True)


def sanitize_ensemble_members(raw):
    """Sanitize a list or comma-separated string of public ensemble member labels/weights."""
    if isinstance(raw, str):
        parts = raw.split(',')
    elif isinstance(raw, list):
        parts = raw
    else:
        return None
    items = []
    for part in parts:
        if not isinstance(part, str):
            return None
        token = ' '.join(part.split())
        if not token:
            continue
        if not ENSEMBLE_MEMBER.fullmatch(token):
            return None
        items.append(token)
        if len(items) > 8:
            return None
    return items or None


def parse_ensemble_change(message):
    """Extract strictly sanitized `was`/`now` member lists from an `ensemble changed` message."""
    if not isinstance(message, str) or not message.strip():
        return None
    was, now_members = None, None
    for raw_line in message.splitlines():
        line = raw_line.strip()
        if line.startswith('Was:'):
            was = sanitize_ensemble_members(line[4:])
        elif line.startswith('Now:'):
            now_members = sanitize_ensemble_members(line[4:])
    if was and now_members:
        return {'was': was, 'now': now_members}
    return None


def is_warning_alert(item):
    """True when a recent alert entry is informational warning-only (not actionable)."""
    return item.get('severity') == 'notice' and item.get('title') in WARNING_ALERT_TITLES


def format_warning_line(name, item, *, multiline=False):
    """Format one warning line (with optional sanitized before -> after ensemble diff)."""
    if item.get('deployment') == 'panel':
        base = f"panel: warning {item['title']} at {item['at']:%Y-%m-%d %H:%M} UTC"
    else:
        prefix = f"{item['deployment']} " if item['deployment'] and item['deployment'] != name else ''
        base = f"{name}: warning {prefix}{item['title']} at {item['at']:%Y-%m-%d %H:%M} UTC"
    was = item.get('was')
    now_members = item.get('now')
    if was and now_members:
        was_str = ', '.join(was)
        now_str = ', '.join(now_members)
        if multiline:
            return f'{base}\n  Was: {was_str}\n  Now: {now_str}'
        return f'{base} (Was: {was_str} -> Now: {now_str})'
    return base


def soft_alerts(status, since, bad_runs=None):
    """Recent soft/exit-0 and unrecovered alerts from status['recent_alerts']."""
    raw_alerts = status.get('recent_alerts')
    if not isinstance(raw_alerts, list) or not raw_alerts:
        return []
    failed_keys = set()
    succeeded_keys = set()
    recovered = set()
    retried_recovered = set()
    for source in ('recent_runs', 'scheduled_runs'):
        for run in status.get(source) or []:
            if not isinstance(run, dict):
                continue
            key = run.get('key')
            run_status = run.get('status')
            if isinstance(key, str) and key:
                occ = occurrence_key(key)
                if run_status in BAD:
                    failed_keys.add(key)
                elif run_status == 'succeeded':
                    succeeded_keys.add(key)
                    recovered.add(occ)
                    if key != occ or int(run.get('attempt') or 0) > 1:
                        retried_recovered.add(occ)
            retry_of = run.get('retry_of')
            if isinstance(retry_of, str) and retry_of and run_status == 'succeeded':
                occ = occurrence_key(retry_of)
                recovered.add(occ)
                retried_recovered.add(occ)
    for key in failed_keys:
        occ = occurrence_key(key)
        if occ in recovered:
            retried_recovered.add(occ)

    bad_by_occ = {}
    bad_times = []
    for item in bad_runs or []:
        if item.get('occ'):
            bad_by_occ[item['occ']] = item
        if item.get('at') is not None:
            bad_times.append(item['at'])

    found = {}
    for entry in raw_alerts:
        if not isinstance(entry, dict):
            continue
        at = moment(entry.get('at') or '')
        if at is None or at < since:
            continue
        severity = entry.get('severity')
        title = entry.get('title')
        if severity not in ('page', 'notice') or not isinstance(title, str) or not title.strip():
            continue
        title = short(title, 120)
        deployment = entry.get('deployment') if isinstance(entry.get('deployment'), str) else ''
        run_key = entry.get('run_key') if isinstance(entry.get('run_key'), str) and entry.get('run_key') else None
        occ = occurrence_key(run_key) if run_key else None

        if occ and title not in SOFT_ALERT_TITLES:
            if occ in retried_recovered and (run_key in failed_keys or run_key not in succeeded_keys):
                continue

        if title not in SOFT_ALERT_TITLES:
            if occ and occ in bad_by_occ:
                bad_detail = bad_by_occ[occ].get('detail') or ''
                if (title in GENERIC_FAILURE_TITLES
                        or title == bad_detail
                        or (bad_detail and title == f'{bad_detail} FAILED')):
                    continue
            elif occ is None and title in GENERIC_FAILURE_TITLES:
                if any(abs((at - bad_at).total_seconds()) <= 300 for bad_at in bad_times):
                    continue

        dedupe_key = (deployment, severity, title, occ)
        existing = found.get(dedupe_key)
        if existing is None or at > existing['at']:
            record = {
                'at': at,
                'deployment': deployment,
                'severity': severity,
                'title': title,
            }
            if title == 'ensemble changed':
                was = sanitize_ensemble_members(entry.get('was'))
                now_members = sanitize_ensemble_members(entry.get('now'))
                if (was is None or now_members is None) and isinstance(entry.get('message'), str):
                    parsed = parse_ensemble_change(entry.get('message'))
                    if parsed:
                        was, now_members = parsed['was'], parsed['now']
                if was and now_members:
                    record['was'] = was
                    record['now'] = now_members
            found[dedupe_key] = record
    return sorted(found.values(), key=lambda item: item['at'], reverse=True)


def commits(status):
    """(release name, code commit, frontend commit) of a status; None where unknown.

    `release` is the release metadata production.py wrote: `commit` is the code
    that is selected, `frontend_commit` the commit whose frontend is published
    (the earlier one after `keep-publication`). `code_commit` is the same field
    under the name `doctor` uses, accepted in case a status ever carries it.
    """
    release = status.get('release') if isinstance(status.get('release'), dict) else {}
    def sha(*values):
        return next((value for value in values if isinstance(value, str) and SHA.fullmatch(value)), None)
    code = sha(release.get('commit'), release.get('code_commit'))
    frontend = sha(release.get('frontend_commit'), status.get('frontend_commit'), release.get('publication_commit'),
                   None if release.get('publication') == 'preserved' else code)
    name = release.get('release')
    return (name if isinstance(name, str) and RELEASE.fullmatch(name) else None), code, frontend


def missing_ensemble_keys(status):
    """Sanitized missing-key entries from `status['ensemble_keys']` (public-safe fields only)."""
    ek = status.get('ensemble_keys')
    if not isinstance(ek, dict) or not isinstance(ek.get('missing'), list):
        return []
    found = []
    for item in ek['missing'][:8]:
        if not isinstance(item, dict):
            continue
        model = item.get('model')
        lab = item.get('lab')
        eci = item.get('eci')
        raw_vars = item.get('env_vars') if isinstance(item.get('env_vars'), list) else []
        model = model if isinstance(model, str) and MODEL_NAME.fullmatch(model) else '(unnamed)'
        lab = lab if isinstance(lab, str) and MODEL_NAME.fullmatch(lab) else 'unknown'
        eci_val = float(eci) if isinstance(eci, (int, float)) and not isinstance(eci, bool) and math.isfinite(eci) else None
        env_vars = [v for v in raw_vars[:4] if isinstance(v, str) and ENV_VAR.fullmatch(v)]
        found.append({'model': model, 'lab': lab, 'eci': eci_val, 'env_vars': env_vars})
    return found


def _non_neg_int(value, default=0, maximum=MAX_SERVICE_COUNT):
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= maximum:
        return value
    return default


def _bounded_queue_count(value, *, marked_capped=False, maximum=MAX_SERVICE_COUNT):
    """Sanitize a queue count into `(bounded_int, is_capped)`.

    Oversized counts (`> maximum`) saturate at `maximum` with `is_capped=True`
    so they render as `<maximum>+` rather than silently collapsing to 0.
    Invalid, boolean, or negative values still default to `(0, False)`.
    """
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        if value > maximum:
            return maximum, True
        return value, bool(marked_capped and value == maximum)
    return 0, False


def extract_service_health(statuses):
    """Split optional `forecast_service` payload from dashboard statuses.

    Accepts either a top-level `statuses['forecast_service']` key or a nested
    `forecast_service` field inside a dashboard status (preferring `airo`).
    """
    dashboards = {k: v for k, v in statuses.items() if k != 'forecast_service'}
    if 'forecast_service' in statuses and statuses['forecast_service'] is not None:
        return statuses['forecast_service'], dashboards
    order = (['airo'] if 'airo' in dashboards else []) + [k for k in sorted(dashboards) if k != 'airo']
    for name in order:
        entry = dashboards.get(name)
        if isinstance(entry, dict) and 'forecast_service' in entry and entry['forecast_service'] is not None:
            return entry['forecast_service'], dashboards
    return None, dashboards


def sanitize_service_health(raw):
    """Reduce `forecast_service` status to strictly allow-listed public-safe fields."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return {'ok': False, 'config_error': 'invalid_config'}
    if raw.get('config_error'):
        err = raw['config_error']
        safe_err = err if isinstance(err, str) and err in ALLOWED_CONFIG_ERRORS else 'invalid_config'
        return {'ok': False, 'config_error': safe_err}

    raw_units = raw.get('units') if isinstance(raw.get('units'), dict) else {}
    units = {}
    for key in SERVICE_UNIT_KEYS:
        item = raw_units.get(key)
        default_unit = SERVICE_UNIT_DEFAULTS[key]
        if not isinstance(item, dict):
            units[key] = {
                'present': False,
                'unit': default_unit,
                'load_state': 'unknown',
                'active_state': 'unknown',
                'sub_state': 'unknown',
                'restarts': None,
                'ok': False,
            }
            continue
        unit = item.get('unit')
        unit = unit if isinstance(unit, str) and unit in ALLOWED_SERVICE_UNITS else default_unit
        load_state = item.get('load_state')
        load_state = load_state if isinstance(load_state, str) and load_state in ALLOWED_LOAD_STATES else 'unknown'
        active_state = item.get('active_state')
        active_state = active_state if isinstance(active_state, str) and active_state in ALLOWED_ACTIVE_STATES else 'unknown'
        sub_state = item.get('sub_state')
        sub_state = sub_state if isinstance(sub_state, str) and sub_state in ALLOWED_SUB_STATES else 'unknown'
        restarts = _non_neg_int(item.get('restarts'), default=None)
        unit_ok = (
            item.get('ok') is True
            and load_state == 'loaded'
            and active_state == 'active'
            and sub_state == 'running'
        )
        units[key] = {
            'present': True,
            'unit': unit,
            'load_state': load_state,
            'active_state': active_state,
            'sub_state': sub_state,
            'restarts': restarts,
            'ok': unit_ok,
        }

    raw_health = raw.get('health_endpoint')
    if not isinstance(raw_health, dict):
        health_endpoint = {'present': False, 'ok': False, 'http_status': None, 'reason': 'unknown'}
    else:
        code = raw_health.get('http_status')
        http_status = code if isinstance(code, int) and not isinstance(code, bool) and 100 <= code <= 599 else None
        reason = raw_health.get('reason')
        reason = reason if isinstance(reason, str) and reason in ALLOWED_HEALTH_REASONS else 'unknown'
        health_ok = raw_health.get('ok') is True and reason in ('ok', 'auth_required')
        health_endpoint = {
            'present': True,
            'ok': health_ok,
            'http_status': http_status,
            'reason': reason,
        }

    raw_queue = raw.get('queue')
    if not isinstance(raw_queue, dict):
        queue = {
            'present': False, 'ok': False, 'integrity_ok': False, 'reason': 'unknown',
            'queued': 0, 'running': 0, 'pending_approval': 0,
            'stalled_queued': 0, 'stalled_running': 0, 'dead_worker_running': 0,
            'capped_counts': [],
        }
    else:
        integrity_ok = raw_queue.get('integrity_ok') is True
        q_reason = raw_queue.get('reason')
        q_reason = q_reason if isinstance(q_reason, str) and q_reason in ALLOWED_QUEUE_REASONS else 'unknown'
        raw_capped = raw_queue.get('capped_counts')
        declared_capped = {
            f for f in (raw_capped if isinstance(raw_capped, list) else ())
            if isinstance(f, str) and f in QUEUE_COUNT_FIELDS
        }
        q_counts = {}
        q_capped = []
        for field in QUEUE_COUNT_FIELDS:
            val, is_capped = _bounded_queue_count(
                raw_queue.get(field),
                marked_capped=(field in declared_capped),
            )
            q_counts[field] = val
            if is_capped:
                q_capped.append(field)
        queue_ok = (
            raw_queue.get('ok') is True
            and integrity_ok
            and q_reason == 'ok'
            and q_counts['dead_worker_running'] == 0
            and q_counts['stalled_queued'] == 0
            and q_counts['stalled_running'] == 0
        )
        queue = {
            'present': True,
            'ok': queue_ok,
            'integrity_ok': integrity_ok,
            'reason': q_reason,
            'queued': q_counts['queued'],
            'running': q_counts['running'],
            'pending_approval': q_counts['pending_approval'],
            'stalled_queued': q_counts['stalled_queued'],
            'stalled_running': q_counts['stalled_running'],
            'dead_worker_running': q_counts['dead_worker_running'],
            'capped_counts': q_capped,
        }

    overall_ok = (
        raw.get('ok') is True
        and all(u['ok'] for u in units.values())
        and health_endpoint['ok']
        and queue['ok']
    )
    return {
        'ok': overall_ok,
        'units': units,
        'health_endpoint': health_endpoint,
        'queue': queue,
    }


def service_health_section(service_health):
    """Render public-safe Markdown section and alert lines for `forecast_service`."""
    if service_health is None:
        return [], []
    lines = [
        '',
        '#### Forecast service health',
        '',
        '| Component | Status | Detail |',
        '|---|---|---|',
    ]
    alerts = []
    if 'config_error' in service_health:
        err = service_health['config_error']
        lines.append(f'| config | **unhealthy** | {err} |')
        alerts.append(f'forecast-service: alert [page] service health config error ({err})')
        return lines, alerts

    for key in SERVICE_UNIT_KEYS:
        unit = service_health['units'][key]
        if not unit['present']:
            lines.append(f"| {unit['unit']} | **unhealthy** | unit status missing |")
            alerts.append(f"forecast-service: alert [page] {unit['unit']} status missing")
        elif unit['ok']:
            restarts = f", restarts={unit['restarts']}" if unit['restarts'] else ''
            lines.append(f"| {unit['unit']} | ok | {unit['active_state']} ({unit['sub_state']}{restarts}) |")
        else:
            detail = f"{unit['active_state']} (load={unit['load_state']}, sub={unit['sub_state']})"
            lines.append(f"| {unit['unit']} | **unhealthy** | {detail} |")
            alerts.append(f"forecast-service: alert [page] {unit['unit']} {detail}")

    health = service_health['health_endpoint']
    if not health['present']:
        lines.append('| local /v1/health | **unhealthy** | endpoint status missing |')
        alerts.append('forecast-service: alert [page] local /v1/health status missing')
    elif health['ok']:
        detail = f"HTTP {health['http_status']} ({health['reason']})" if health['http_status'] is not None else health['reason']
        lines.append(f'| local /v1/health | ok | {detail} |')
    else:
        if health['http_status'] is not None:
            detail = f"HTTP {health['http_status']} ({health['reason']})"
            alerts.append(f"forecast-service: alert [page] local /v1/health unhealthy (HTTP {health['http_status']}, {health['reason']})")
        else:
            detail = health['reason']
            alerts.append(f"forecast-service: alert [page] local /v1/health unreachable ({health['reason']})")
        lines.append(f'| local /v1/health | **unhealthy** | {detail} |')

    queue = service_health['queue']
    capped = set(queue.get('capped_counts') or ())

    def _fmt_q(field):
        val = queue[field]
        return f'{val}+' if field in capped else str(val)

    if not queue['present']:
        lines.append('| queue | **unhealthy** | queue status missing |')
        alerts.append('forecast-service: alert [page] queue status missing')
    elif queue['ok']:
        detail = (
            f"integrity ok; queued={_fmt_q('queued')}, running={_fmt_q('running')}, "
            f"pending_approval={_fmt_q('pending_approval')}"
        )
        lines.append(f'| queue | ok | {detail} |')
    else:
        faults = [queue['reason']]
        if not queue['integrity_ok'] and queue['reason'] == 'ok':
            faults = ['integrity_failed']
        if queue['dead_worker_running']:
            faults.append(f"dead_worker={_fmt_q('dead_worker_running')}")
        if queue['stalled_queued']:
            faults.append(f"stalled_queued={_fmt_q('stalled_queued')}")
        if queue['stalled_running']:
            faults.append(f"stalled_running={_fmt_q('stalled_running')}")
        counts_parts = [f"queued={_fmt_q('queued')}", f"running={_fmt_q('running')}"]
        if 'pending_approval' in capped:
            counts_parts.append(f"pending_approval={_fmt_q('pending_approval')}")
        faults.append(', '.join(counts_parts))
        detail = '; '.join(faults)
        lines.append(f'| queue | **unhealthy** | {detail} |')
        alerts.append(f'forecast-service: alert [page] queue unhealthy ({detail})')

    if not service_health['ok'] and not alerts:
        alerts.append('forecast-service: alert [page] forecast service unhealthy')
    return lines, alerts


def build_report(statuses, now, since_hours, expect_commit=None):
    """Return (markdown, alert lines, warning lines, blocking).

    `alerts` are actionable problems that fail the check and tag on-call in Slack.
    `warnings` are informational notices (e.g. `ensemble changed`) that keep the
    check green while still posting a `:warning:` Slack message.
    `blocking` is true when a status was unreadable or the selected release is
    not `expect_commit`: the conditions that fail a deploy's verification.
    """
    blocking = False
    since = now - timedelta(hours=since_hours)
    raw_service, dashboard_statuses = extract_service_health(statuses)
    service_health = sanitize_service_health(raw_service)
    lines = ['| Dashboard | Release | Code commit | Frontend commit | Jobs enabled | Disk free | Recent problems |',
             '|---|---|---|---|---|---|---|']
    alerts = []
    warnings = []
    md_warnings = []
    seen_shared_alerts = set()
    seen_shared_warnings = set()
    for name in sorted(dashboard_statuses):
        status = dashboard_statuses[name]
        if not isinstance(status, dict) or 'error' in status:
            reason = str(status.get('error')) if isinstance(status, dict) else ''
            reason = reason if KNOWN_ERROR.fullmatch(reason) else 'unreadable status'
            lines.append(f'| {name} | ? | ? | ? | ? | ? | **status unavailable**: {reason} |')
            alerts.append(f'{name}: status unavailable ({reason})')
            blocking = True
            continue
        release, code, frontend = commits(status)
        if expect_commit and code != expect_commit:
            alerts.append(f"{name}: selected release's code is {(code or '?')[:12]}, expected {expect_commit[:12]}")
            blocking = True
        storage = status.get('storage') or {}
        free = storage.get('free_bytes')
        disk = f'{free / 1024 ** 3:.1f} GiB' if isinstance(free, (int, float)) else '?'
        if storage.get('healthy') is False:
            disk += ' **low**'
            alerts.append(f"{name}: storage unhealthy ({disk.split(' **')[0]} free, "
                          f"{storage.get('used_percent', '?')}% used)")
        bad = problems(status, since)
        for item in bad:
            alerts.append(f"{name}: {item['job']} {item['status']} at {item['at']:%Y-%m-%d %H:%M} UTC"
                          + (f" ({item['detail']})" if item['detail'] else ''))
        soft = soft_alerts(status, since, bad)
        soft_real = [item for item in soft if not is_warning_alert(item)]
        soft_warn = [item for item in soft if is_warning_alert(item)]
        row_soft_real = []
        for item in soft_real:
            if item['deployment'] == 'panel':
                key = (item['severity'], item['title'], item['at'])
                if key not in seen_shared_alerts:
                    seen_shared_alerts.add(key)
                    alerts.append(f"panel: alert [{item['severity']}] {item['title']} at {item['at']:%Y-%m-%d %H:%M} UTC")
                continue
            row_soft_real.append(item)
            prefix = f"{item['deployment']} " if item['deployment'] and item['deployment'] != name else ''
            alerts.append(f"{name}: alert [{item['severity']}] {prefix}{item['title']} at {item['at']:%Y-%m-%d %H:%M} UTC")
        row_soft_warn = []
        for item in soft_warn:
            if item['deployment'] == 'panel':
                key = (item['title'], item['at'], tuple(item.get('was') or ()), tuple(item.get('now') or ()))
                if key not in seen_shared_warnings:
                    seen_shared_warnings.add(key)
                    warnings.append(format_warning_line('panel', item, multiline=True))
                    md_warnings.append(format_warning_line('panel', item, multiline=False))
                continue
            row_soft_warn.append(item)
            warnings.append(format_warning_line(name, item, multiline=True))
            md_warnings.append(format_warning_line(name, item, multiline=False))
        missing_keys = missing_ensemble_keys(status)
        for mk in missing_keys:
            eci_part = f", ECI {mk['eci']:.2f}" if mk['eci'] is not None else ''
            need = ' or '.join(mk['env_vars']) if mk['env_vars'] else 'API key'
            alerts.append(f"{name}: missing API key for {mk['model']} (lab {mk['lab']}{eci_part}; need {need})")
        cell_items = [f"{item['job']} **{item['status']}** {item['at']:%m-%d %H:%M}" for item in bad]
        cell_items.extend(
            f"**{item['severity']}** {short(item['title'], 60).replace('|', '/')} {item['at']:%m-%d %H:%M}"
            for item in row_soft_real
        )
        cell_items.extend(
            f"**warning** {short(item['title'], 60).replace('|', '/')} {item['at']:%m-%d %H:%M}"
            for item in row_soft_warn
        )
        cell_items.extend(f"missing key **{mk['model']}** ({mk['lab']})" for mk in missing_keys)
        cell = '<br>'.join(cell_items) or 'none'
        shown = [f'`{value[:12]}`' if value else '?' for value in (code, frontend)]
        lines.append(f"| {name} | {f'`{release}`' if release else '?'} | {shown[0]} | {shown[1]} | "
                     f"{'yes' if status.get('jobs_enabled') else 'no'} | {disk} | {cell} |")
    service_lines, service_alerts = service_health_section(service_health)
    lines.extend(service_lines)
    alerts.extend(service_alerts)
    if md_warnings:
        lines.extend(['', '#### Warnings', ''])
        lines.extend('- ' + line for line in md_warnings)
    heading = f'### Dashboard status ({now:%Y-%m-%d %H:%M} UTC, last {since_hours:g} h)'
    if alerts:
        verdict = '**Needs attention.**'
    else:
        verdict = 'All dashboards readable; no failed, missed, interrupted or expired runs.'
        if service_health is not None:
            verdict += ' Forecast service healthy.'
        if md_warnings:
            verdict += ' Warnings noted above.'
    return '\n'.join([heading, '', *lines, '', verdict]) + '\n', alerts, warnings, blocking


def report(statuses, now, since_hours, expect_commit=None):
    """Return (markdown, alert lines, blocking). Alert lines are empty when all is well."""
    markdown, alerts, _warnings, blocking = build_report(statuses, now, since_hours, expect_commit)
    return markdown, alerts, blocking


def slack_alert_lines(alerts, *, max_lines=SLACK_MAX_ALERT_LINES, max_service_lines=SLACK_MAX_SERVICE_LINES):
    """Select bounded Slack alert bullets, always reserving leading slots for forecast-service findings."""
    service_alerts = [line for line in alerts if line.startswith('forecast-service:')]
    dashboard_alerts = [line for line in alerts if not line.startswith('forecast-service:')]
    if not service_alerts:
        shown = dashboard_alerts[:max_lines]
        return shown, max(0, len(dashboard_alerts) - len(shown))
    service_cap = min(max_service_lines, max_lines) if dashboard_alerts else max_lines
    shown_service = service_alerts[:service_cap]
    remaining = max(0, max_lines - len(shown_service))
    shown = shown_service + dashboard_alerts[:remaining]
    return shown, max(0, len(alerts) - len(shown))


def slack_item_key(line):
    """Stable opaque digest for a sanitized Slack alert or warning line."""
    return hashlib.sha256(line.encode('utf-8')).hexdigest()


def load_alert_state(path):
    """Load `{digest: posted_at}` from a JSON state file, returning `{}` if missing or corrupt."""
    if not path:
        return {}
    try:
        with open(path, encoding='utf-8') as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict) or raw.get('version') != DEDUPE_STATE_VERSION:
        return {}
    posted = raw.get('posted')
    if not isinstance(posted, dict):
        return {}
    state = {}
    for key, stamp in posted.items():
        if not isinstance(key, str) or not HEX_SHA256.fullmatch(key):
            continue
        at = moment(stamp)
        if at is not None:
            state[key] = at
    return state


def save_alert_state(path, state):
    """Write `{digest: posted_at}` to a JSON state file."""
    ordered = sorted(state.items(), key=lambda kv: kv[1], reverse=True)[:MAX_STATE_ENTRIES]
    payload = {
        'version': DEDUPE_STATE_VERSION,
        'posted': {key: at.isoformat() for key, at in sorted(ordered)},
    }
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write('\n')


def dedupe_slack_items(alerts, warnings, state, now, dedupe_hours, *, retention_hours=DEFAULT_STATE_RETENTION_HOURS):
    """Filter out alerts and warnings already posted within `dedupe_hours`.

    Applies one uniform rule across all Slack items (both actionable alerts and
    informational warnings): an item whose digest was posted within
    `dedupe_hours` is suppressed without refreshing its original timestamp;
    unseen or expired items are kept and recorded with `posted_at = now`.
    """
    ttl = timedelta(hours=max(0.0, float(dedupe_hours)))
    retention = timedelta(hours=max(float(retention_hours), float(dedupe_hours)))
    max_future = timedelta(minutes=DEDUPE_SKEW_MINUTES)

    next_state = {
        key: posted_at
        for key, posted_at in (state or {}).items()
        if -max_future <= (now - posted_at) < retention
    }

    def _is_recent(key):
        if ttl <= timedelta(0):
            return False
        posted_at = next_state.get(key)
        return posted_at is not None and -max_future <= (now - posted_at) < ttl

    def _filter(items):
        fresh = []
        seen_in_run = set()
        for line in items:
            key = slack_item_key(line)
            if key in seen_in_run or _is_recent(key):
                continue
            seen_in_run.add(key)
            fresh.append(line)
            next_state[key] = now
        return fresh

    new_alerts = _filter(alerts)
    new_warnings = _filter(warnings)
    return new_alerts, new_warnings, next_state


def build_slack_payload(alerts, warnings=(), *, link=None, mention=SLACK_ALERT_MENTION):
    """Build Slack webhook text: `:rotating_light:` + mention on real alerts, `:warning:` on warning-only."""
    warnings = list(warnings or ())
    if alerts:
        has_service_alert = any(line.startswith('forecast-service:') for line in alerts)
        title = 'Forecast-prod status check' if has_service_alert else 'Dashboard status check'
        header = f':rotating_light: {title} {mention}' if mention else f':rotating_light: {title}'
        shown, omitted_alerts = slack_alert_lines(alerts)
        remaining = max(0, SLACK_MAX_ALERT_LINES - len(shown))
        shown_warnings = warnings[:remaining]
        bullets = shown + shown_warnings
        omitted = omitted_alerts + max(0, len(warnings) - len(shown_warnings))
    elif warnings:
        header = ':warning: Dashboard status warning'
        bullets = warnings[:SLACK_MAX_ALERT_LINES]
        omitted = max(0, len(warnings) - len(bullets))
    else:
        return None
    body = header + '\n' + '\n'.join('• ' + line for line in bullets)
    if omitted:
        body += f'\n• … and {omitted} more'
    if link:
        body += f'\n<{link}|Workflow run> · runbook: packages/ops/HANDOFF.md'
    return body


def main(argv=None, stdin=None, now=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--dashboard', help='stdin is this one dashboard\'s status object')
    parser.add_argument('--since-hours', type=float, default=6)
    parser.add_argument('--expect-commit', help='fail unless the selected release\'s code is this full SHA')
    parser.add_argument('--verify-only', action='store_true',
                        help='after a deploy or rollback: list run problems but exit 1 only for an unreadable '
                             'status or an unexpected code commit')
    parser.add_argument('--alert', help='write a Slack webhook payload here when something needs attention or warns')
    parser.add_argument('--alert-state',
                        help='JSON file of previously posted Slack item digests for cross-run deduplication')
    parser.add_argument('--alert-state-out',
                        help='write updated deduplication state JSON here after evaluating Slack items')
    parser.add_argument('--dedupe-hours', type=float,
                        help='suppress repeat Slack posts for identical items within this many hours '
                             '(default: since-hours + 0.25)')
    parser.add_argument('--link', help='URL to include in the alert (the workflow run)')
    args = parser.parse_args(argv)
    now = now or datetime.now(timezone.utc)
    text = (stdin or sys.stdin).read()
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        data = {'error': 'status output was not a JSON object'}
        statuses = {args.dashboard or 'all': data}
    else:
        statuses = {args.dashboard: data} if args.dashboard else data
    markdown, alerts, warnings, blocking = build_report(statuses, now, args.since_hours, args.expect_commit)
    print(markdown, end='')
    for line in alerts:
        print('- ' + line)
    slack_alerts, slack_warnings = alerts, warnings
    next_state = None
    if args.alert_state or args.alert_state_out:
        state = load_alert_state(args.alert_state)
        dedupe_hours = (
            args.dedupe_hours
            if args.dedupe_hours is not None
            else args.since_hours + (DEDUPE_SKEW_MINUTES / 60.0)
        )
        slack_alerts, slack_warnings, next_state = dedupe_slack_items(
            alerts, warnings, state, now, dedupe_hours,
        )
    if args.alert:
        body = (
            build_slack_payload(slack_alerts, slack_warnings, link=args.link)
            if (slack_alerts or slack_warnings)
            else None
        )
        if body is not None:
            with open(args.alert, 'w', encoding='utf-8') as handle:
                json.dump({'text': body}, handle)
        elif os.path.exists(args.alert):
            os.unlink(args.alert)
    if args.alert_state_out and next_state is not None:
        save_alert_state(args.alert_state_out, next_state)
    return 1 if (blocking if args.verify_only else alerts) else 0


if __name__ == '__main__':
    sys.exit(main())
