#!/usr/bin/env python3
"""Turn `status` JSON from the deploy gate into a short Markdown report.

    ssh ... status all | python3 packages/ops/status_report.py --since-hours 6

Reads either one dashboard's status object (with `--dashboard NAME`) or the
`{dashboard: status}` object printed by `status all`. Prints Markdown for a
GitHub job summary and exits 1 when something needs a person: a dashboard
whose status could not be read, unhealthy storage, or a run that failed, was missed, was
interrupted or expired within the window. `--alert FILE` also writes a Slack
webhook payload there when (and only when) something needs attention.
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
import json
import math
import re
import sys

BAD = ('failed', 'missed', 'interrupted', 'expired')
SOFT_ALERT_TITLES = frozenset({
    'backup FAILED',
    'ECI trend needs attention',
    'ensemble changed',
    'condition failed',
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
ENV_VAR = re.compile(r'[A-Z][A-Z0-9_]{1,63}')
# Error texts this report may repeat; anything else is server output.
KNOWN_ERROR = re.compile(r'status exited \d{1,3}|status output was not a JSON object')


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
            found[dedupe_key] = {
                'at': at,
                'deployment': deployment,
                'severity': severity,
                'title': title,
            }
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


def report(statuses, now, since_hours, expect_commit=None):
    """Return (markdown, alert lines, blocking). Alert lines are empty when all is well.

    `blocking` is true when a status was unreadable or the selected release is
    not `expect_commit`: the conditions that fail a deploy's verification.
    """
    blocking = False
    since = now - timedelta(hours=since_hours)
    lines = ['| Dashboard | Release | Code commit | Frontend commit | Jobs enabled | Disk free | Recent problems |',
             '|---|---|---|---|---|---|---|']
    alerts = []
    for name in sorted(statuses):
        status = statuses[name]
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
        for item in soft:
            prefix = f"{item['deployment']} " if item['deployment'] and item['deployment'] != name else ''
            alerts.append(f"{name}: alert [{item['severity']}] {prefix}{item['title']} at {item['at']:%Y-%m-%d %H:%M} UTC")
        missing_keys = missing_ensemble_keys(status)
        for mk in missing_keys:
            eci_part = f", ECI {mk['eci']:.2f}" if mk['eci'] is not None else ''
            need = ' or '.join(mk['env_vars']) if mk['env_vars'] else 'API key'
            alerts.append(f"{name}: missing API key for {mk['model']} (lab {mk['lab']}{eci_part}; need {need})")
        cell_items = [f"{item['job']} **{item['status']}** {item['at']:%m-%d %H:%M}" for item in bad]
        cell_items.extend(
            f"**{item['severity']}** {short(item['title'], 60).replace('|', '/')} {item['at']:%m-%d %H:%M}"
            for item in soft
        )
        cell_items.extend(f"missing key **{mk['model']}** ({mk['lab']})" for mk in missing_keys)
        cell = '<br>'.join(cell_items) or 'none'
        shown = [f'`{value[:12]}`' if value else '?' for value in (code, frontend)]
        lines.append(f"| {name} | {f'`{release}`' if release else '?'} | {shown[0]} | {shown[1]} | "
                     f"{'yes' if status.get('jobs_enabled') else 'no'} | {disk} | {cell} |")
    heading = f'### Dashboard status ({now:%Y-%m-%d %H:%M} UTC, last {since_hours:g} h)'
    verdict = '**Needs attention.**' if alerts else 'All dashboards readable; no failed, missed, interrupted or expired runs.'
    return '\n'.join([heading, '', *lines, '', verdict]) + '\n', alerts, blocking


def main(argv=None, stdin=None, now=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--dashboard', help='stdin is this one dashboard\'s status object')
    parser.add_argument('--since-hours', type=float, default=6)
    parser.add_argument('--expect-commit', help='fail unless the selected release\'s code is this full SHA')
    parser.add_argument('--verify-only', action='store_true',
                        help='after a deploy or rollback: list run problems but exit 1 only for an unreadable '
                             'status or an unexpected code commit')
    parser.add_argument('--alert', help='write a Slack webhook payload here when something needs attention')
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
    markdown, alerts, blocking = report(statuses, now, args.since_hours, args.expect_commit)
    print(markdown, end='')
    for line in alerts:
        print('- ' + line)
    if alerts and args.alert:
        body = ':rotating_light: Dashboard status check\n' + '\n'.join('• ' + line for line in alerts[:15])
        if len(alerts) > 15:
            body += f'\n• … and {len(alerts) - 15} more'
        if args.link:
            body += f'\n<{args.link}|Workflow run> · runbook: packages/ops/HANDOFF.md'
        with open(args.alert, 'w', encoding='utf-8') as handle:
            json.dump({'text': body}, handle)
    return 1 if (blocking if args.verify_only else alerts) else 0


if __name__ == '__main__':
    sys.exit(main())
