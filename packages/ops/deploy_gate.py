#!/usr/bin/env python3
"""Forced-command SSH gate: the only commands a deploy key may run on forecast-prod.

Install it as the `command=` of a dedicated key in the forecasting account's
`authorized_keys` (see HANDOFF.md):

    command="/usr/bin/python3 /path/to/deploy_gate.py",restrict ssh-ed25519 AAAA... dashboard-deploy

sshd then runs this file for every connection made with that key, whatever the
client asked for, and puts the request in `SSH_ORIGINAL_COMMAND`. The gate
parses that string itself. Nothing is ever given to a shell. It accepts only:

    status   <airo|eeai|rsi|all>
    deploy   <airo|eeai|rsi> [--commit <40-hex-sha>] [--publish-data | --keep-publication] [--wait]
    rollback <airo|eeai|rsi>
    republish <airo|eeai|rsi>
    smoke    <airo|eeai|rsi> --run-id <safe-id>
    probe    <airo|eeai|rsi> [--dry-run]

and runs `dashboardctl DASHBOARD COMMAND [OPTIONS]` as an argument list.
`status all` prints one JSON object keyed by dashboard.

The client's log may be public, so only `status` JSON is passed through. For
every other command the launcher's output stays on the server: the client gets
one JSON line with allow-listed fields (exit code, release name, commit; for
`probe`, model names, API ids and reason codes), and
on failure the last lines of the output go to the system log under the tag
`dashboard-gate`. A failed `status` likewise returns its exit code only. The
launcher runs in its own session and writes to a temporary file, so a dropped
connection neither signals it nor breaks its output.

Options of the gate itself come from `authorized_keys`, never from the client:

    --dashboardctl PATH   the launcher to run (default /usr/local/bin/dashboardctl)
    --allow VERB[,VERB]   restrict this key to some verbs, e.g. `--allow status`
                          for a read-only monitoring key
    --dashboards A[,B]    restrict this key to some dashboards

Standard library only, so the system Python can run it without an environment.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import syslog
import tempfile

DASHBOARDS = ('airo', 'eeai', 'rsi')
VERBS = ('status', 'deploy', 'rollback', 'republish', 'smoke', 'probe')
DASHBOARDCTL = '/usr/local/bin/dashboardctl'
MAX_COMMAND = 256
# Everything a permitted command can contain. Quotes, `;`, `|`, `&`, `$`,
# backticks, redirections, `=`, `/`, newlines and non-ASCII are all outside it.
SAFE = re.compile(r'[A-Za-z0-9_-]+( [A-Za-z0-9_-]+)*')
COMMIT = re.compile(r'[0-9a-f]{40}')
RUN_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}')
RELEASE = re.compile(r'\d{8}T\d{6}-[0-9a-f]{12}')
# A probe's summary: Epoch's model names, provider API ids, a date and reason codes.
MODEL_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9 ._()+-]{0,63}')
MODEL_ID = re.compile(r'[a-z0-9][A-Za-z0-9._/-]{0,95}')
SNAPSHOT = re.compile(r'\d{4}-\d{2}-\d{2}')
PROBE_REASONS = ('no_provider', 'list_failed', 'no_match', 'id_taken', 'probe_failed', 'family_seated')
PROBE_ITEMS, UNNAMED = 8, '(unnamed)'
# What a failure leaves in the system log: the end of the launcher's output.
TAIL_LINES, TAIL_WIDTH = 30, 400
MAX_OUTPUT = 1 << 20   # bytes of output read back to find the receipt and the tail
USAGE = 'permitted: status <dashboard|all> | deploy <dashboard> [--commit SHA] ' \
        '[--publish-data | --keep-publication] [--wait] | rollback <dashboard> | ' \
        'republish <dashboard> | smoke <dashboard> --run-id ID | probe <dashboard> [--dry-run]'


class Rejected(ValueError):
    """The request is not one of the permitted commands."""


def parse(command, *, allow=VERBS, dashboards=DASHBOARDS):
    """Return (verb, targets, options) for a permitted command; raise Rejected otherwise.

    `targets` is a list of dashboards (several only for `status all`) and
    `options` the exact extra arguments for dashboardctl, in a fixed order.
    """
    if not command or not command.strip():
        raise Rejected('no command; interactive sessions are not permitted')
    if len(command) > MAX_COMMAND:
        raise Rejected('command too long')
    # One space between tokens and nothing else: no tabs, newlines, quoting or
    # shell syntax can reach the tokenizer, so splitting on spaces is exact.
    if not SAFE.fullmatch(command):
        raise Rejected('unsupported characters or spacing')
    verb, *rest = command.split(' ')
    if verb not in VERBS:
        raise Rejected(f'unknown command {verb!r}')
    if verb not in allow:
        raise Rejected(f'{verb} is not permitted for this key')
    if not rest:
        raise Rejected(f'{verb} needs a dashboard')
    target, *flags = rest
    if target == 'all' and verb == 'status':
        targets = list(dashboards)
    elif target in DASHBOARDS and target in dashboards:
        targets = [target]
    elif target in DASHBOARDS:
        raise Rejected(f'{target} is not permitted for this key')
    else:
        raise Rejected(f'unknown dashboard {target!r}')

    values = {}
    switches = set()
    takes_value = {'deploy': {'--commit'}, 'smoke': {'--run-id'}}.get(verb, set())
    takes_none = {'deploy': {'--publish-data', '--keep-publication', '--wait'}, 'probe': {'--dry-run'}}.get(verb, set())
    position = 0
    while position < len(flags):
        flag = flags[position]
        if flag in values or flag in switches:
            raise Rejected(f'{flag} given twice')
        if flag in takes_value:
            if position + 1 >= len(flags):
                raise Rejected(f'{flag} needs a value')
            values[flag] = flags[position + 1]
            position += 2
        elif flag in takes_none:
            switches.add(flag)
            position += 1
        else:
            raise Rejected(f'unexpected argument {flag!r} for {verb}')

    options = []
    if '--commit' in values:
        if not COMMIT.fullmatch(values['--commit']):
            raise Rejected('--commit takes a full 40-character lowercase hex SHA')
        options += ['--commit', values['--commit']]
    if {'--publish-data', '--keep-publication'} <= switches:
        raise Rejected('--publish-data and --keep-publication are mutually exclusive')
    options += [flag for flag in ('--publish-data', '--keep-publication') if flag in switches]
    if '--wait' in switches:
        if target != 'eeai':
            raise Rejected('--wait applies to EEAI deployment only')
        options.append('--wait')
    if verb == 'smoke':
        if '--run-id' not in values:
            raise Rejected('smoke needs --run-id')
        if not RUN_ID.fullmatch(values['--run-id']):
            raise Rejected('--run-id takes 1-64 letters, digits, "_" or "-", starting with a letter or digit')
        options += ['--run-id', values['--run-id']]
    if '--dry-run' in switches:
        options.append('--dry-run')
    return verb, targets, options


def argv_for(dashboardctl, verb, dashboard, options):
    return [dashboardctl, dashboard, verb, *options]


def audit(message):
    """Record the decision in the system log; never fail the command over logging."""
    try:
        syslog.openlog('dashboard-gate', syslog.LOG_PID, syslog.LOG_AUTH)
        syslog.syslog(syslog.LOG_NOTICE, message)
    except Exception:  # noqa: BLE001 - a missing syslog must not block operations
        pass


def status_all(dashboardctl, targets, run):
    """Print {dashboard: status} and return nonzero if any dashboard failed."""
    report, failed = {}, False
    for name in targets:
        done = run(argv_for(dashboardctl, 'status', name, []), stdin=subprocess.DEVNULL,
                   capture_output=True, text=True)
        try:
            if done.returncode:
                raise ValueError
            report[name] = json.loads(done.stdout)
        except ValueError:
            failed = True
            # The exit code only: stderr holds server paths and stays in the system log.
            report[name] = {'error': f'status exited {done.returncode}'}
            audit_tail(f'status {name}', done.stderr)
    print(json.dumps(report, indent=2))
    return 1 if failed else 0


def audit_tail(label, text):
    """Log the end of a failed command's output, bounded, one line per entry."""
    lines = [line for line in (text or '').splitlines() if line.strip()][-TAIL_LINES:]
    for line in lines:
        audit(f'OUTPUT {label}: {line[:TAIL_WIDTH]}')


def result(verb, dashboard, returncode, text):
    """The one line a client sees for a command other than status: allow-listed fields only."""
    summary = {'gate': verb, 'dashboard': dashboard, 'ok': returncode == 0, 'exit': returncode}
    if verb == 'probe':
        # A probe that finds a model it cannot call exits 1 and still says which.
        for line in reversed((text or '').splitlines()):
            try:
                report = probe_report(json.loads(line).get('probe'))
            except (ValueError, AttributeError):
                continue
            if report:
                summary['probe'] = report
                break
    elif returncode == 0:
        for line in reversed((text or '').splitlines()):
            try:
                receipt = json.loads(line)
            except ValueError:
                continue
            if not isinstance(receipt, dict):
                continue
            release = receipt.get('deployed') or receipt.get('rolled_back')
            if isinstance(release, str) and RELEASE.fullmatch(release):
                summary['release'] = release
                if isinstance(receipt.get('commit'), str) and COMMIT.fullmatch(receipt['commit']):
                    summary['commit'] = receipt['commit']
                if receipt.get('verified') is True:
                    summary['verified'] = True
                break
    return summary


def probe_report(data):
    """A probe's summary reduced to what a public log may carry: booleans, a
    date, model names and API ids of plain characters, and known reason codes."""
    if not isinstance(data, dict):
        return None

    def names(key):
        items = data.get(key) if isinstance(data.get(key), list) else []
        return [item if isinstance(item, str) and MODEL_NAME.fullmatch(item) else UNNAMED for item in items[:PROBE_ITEMS]]

    def rows(key, field, allowed):
        items = data.get(key) if isinstance(data.get(key), list) else []
        found = []
        for item in items[:PROBE_ITEMS]:
            item = item if isinstance(item, dict) else {}
            model, value = item.get('model'), item.get(field)
            found.append({'model': model if isinstance(model, str) and MODEL_NAME.fullmatch(model) else UNNAMED,
                          field: value if isinstance(value, str) and allowed(value) else 'other'})
        return found

    report = {'ok': data.get('ok') is True, 'dry_run': data.get('dry_run') is True,
              'panel': names('panel'), 'new': rows('new', 'id', MODEL_ID.fullmatch),
              'omitted': names('omitted'), 'errors': rows('errors', 'reason', PROBE_REASONS.__contains__)}
    if isinstance(data.get('snapshot'), str) and SNAPSHOT.fullmatch(data['snapshot']):
        report['snapshot'] = data['snapshot']
    return report


def csv(choices):
    def convert(text):
        items = tuple(item for item in text.split(',') if item)
        unknown = [item for item in items if item not in choices]
        if unknown or not items:
            raise argparse.ArgumentTypeError(f'expected a comma-separated subset of {", ".join(choices)}')
        return items
    return convert


def main(argv=None, environ=None, run=subprocess.run):
    environ = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--dashboardctl', default=DASHBOARDCTL)
    parser.add_argument('--allow', type=csv(VERBS), default=VERBS)
    parser.add_argument('--dashboards', type=csv(DASHBOARDS), default=DASHBOARDS)
    settings = parser.parse_args(argv)
    command = environ.get('SSH_ORIGINAL_COMMAND', '')
    source = environ.get('SSH_CONNECTION', '').split(' ')[0] or 'unknown'
    try:
        verb, targets, options = parse(command, allow=settings.allow, dashboards=settings.dashboards)
    except Rejected as reason:
        audit(f'REJECTED from {source}: {reason}: {command[:MAX_COMMAND]!r}')
        print(f'dashboard-gate: rejected: {reason}\n{USAGE}', file=sys.stderr)
        return 2
    audit(f'ACCEPTED from {source}: {command}')
    child = {key: value for key, value in environ.items() if key != 'SSH_ORIGINAL_COMMAND'}
    if len(targets) > 1:
        return status_all(settings.dashboardctl, targets, lambda *a, **k: run(*a, env=child, **k))
    argv_ = argv_for(settings.dashboardctl, verb, targets[0], options)
    if verb == 'status':
        # The JSON goes to the client; stderr stays here.
        done = run(argv_, stdin=subprocess.DEVNULL, env=child, stderr=subprocess.PIPE, text=True, errors='replace')
        audit(f'FINISHED exit {done.returncode}: {command}')
        if done.returncode:
            audit_tail(command, done.stderr)
            print(f'dashboard-gate: status failed (exit {done.returncode})', file=sys.stderr)
        return done.returncode
    # Its own session, writing to a file rather than to this process or the
    # connection: losing the SSH session must not signal or block a deploy part-way.
    with tempfile.TemporaryFile() as log:
        done = run(argv_, stdin=subprocess.DEVNULL, env=child, stdout=log, stderr=subprocess.STDOUT,
                   start_new_session=True)
        log.seek(max(0, log.seek(0, os.SEEK_END) - MAX_OUTPUT))
        output = log.read().decode('utf-8', 'replace')
    audit(f'FINISHED exit {done.returncode}: {command}')
    if done.returncode:
        audit_tail(command, output)
    try:
        print(json.dumps(result(verb, targets[0], done.returncode, output)), flush=True)
        if done.returncode:
            print(f'dashboard-gate: {verb} failed (exit {done.returncode}); the output is in the system log '
                  'on the server (journalctl -t dashboard-gate)', file=sys.stderr)
    except OSError:  # the client has gone; the outcome is in the system log
        pass
    return done.returncode


if __name__ == '__main__':
    sys.exit(main())
