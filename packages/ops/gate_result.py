#!/usr/bin/env python3
"""Print the public one-line result of a gate command from its captured output.

    packages/ops/gate_ssh.sh deploy airo --commit SHA > gate.out 2>&1; code=$?
    python3 packages/ops/gate_result.py --verb deploy --dashboard airo --exit "$code" < gate.out

This repository's Actions logs are public. The captured output is never
printed: this reads the gate's JSON result line and prints only success or
failure, the release name and the short commit, each checked against a strict
pattern; for a probe, the model names, API ids and reason codes of its summary. On failure it prints a generic reason chosen by exit code and where
the full output is. Exits with the given exit code (1 if it is not 0-255).

Standard library only.
"""
import argparse
import json
import re
import sys

RELEASE = re.compile(r'\d{8}T\d{6}-[0-9a-f]{12}')
COMMIT = re.compile(r'[0-9a-f]{40}')
# A probe's summary: Epoch's model names, provider API ids, a date and reason codes.
MODEL_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9 ._()+-]{0,63}')
MODEL_ID = re.compile(r'[a-z0-9][A-Za-z0-9._/-]{0,95}')
SNAPSHOT = re.compile(r'\d{4}-\d{2}-\d{2}')
PROBE_REASONS = ('no_provider', 'list_failed', 'no_match', 'id_taken', 'probe_failed', 'family_seated')
PROBE_ITEMS, UNNAMED = 8, '(unnamed)'
WHY = {'no_provider': 'its lab has no provider here', 'list_failed': "its lab's model list could not be read",
       'no_match': 'no single API model id spells its name', 'id_taken': 'its API id belongs to another row',
       'probe_failed': 'it did not answer the probe',
       'family_seated': 'it has no registry row, and another version of it already holds a seat', 'other': 'unrecognized reason'}
WHERE = 'The full output is on the server: `journalctl -t dashboard-gate`.'


def parse(text):
    """Allow-listed fields of the gate's result line, or {} if there is none."""
    for line in reversed(text.splitlines()):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if not isinstance(data, dict) or 'gate' not in data:
            continue
        found = {}
        if isinstance(data.get('release'), str) and RELEASE.fullmatch(data['release']):
            found['release'] = data['release']
        if isinstance(data.get('commit'), str) and COMMIT.fullmatch(data['commit']):
            found['commit'] = data['commit']
        if data.get('verified') is True:
            found['verified'] = True
        if data.get('gate') == 'probe' and probe_report(data.get('probe')):
            found['probe'] = probe_report(data['probe'])
        return found
    return {}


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


def quoted(names):
    return ', '.join(f'`{name}`' for name in names) or 'none'


def probe_line(dashboard, code, report):
    """What a probe found, as one line of Markdown built from checked values only."""
    verdict = '**succeeded**' if code == 0 and report['ok'] else '**failed**'
    parts = [f"probe {dashboard}: {verdict}" + (' (dry run: nothing was called)' if report['dry_run'] else ''),
             f"index of {report.get('snapshot', 'today')}", f"panel {quoted(report['panel'])}"]
    how = 'matched, not called' if report['dry_run'] else 'answered the probe'
    parts += [f"new: `{row['model']}` as `{row['id']}` ({how})" for row in report['new']]
    parts += [f"cannot be run: `{row['model']}` ({WHY[row['reason']]})" for row in report['errors']]
    if report['omitted']:
        parts.append(f"left out for want of an API key: {quoted(report['omitted'])}")
    if not report['new'] and not report['errors']:
        parts.append('no new model: every member already has a row')
    return '; '.join(parts) + ('' if verdict == '**succeeded**' else f'. {WHERE}')


def reason(code):
    if code == 255:
        return ('could not reach the server, or the connection dropped. The command may still be running or may '
                'have finished: run `dashboard-status` before retrying')
    if code == 2:
        return 'the gate rejected the command'
    return f'the server command exited {code}'


def line(verb, dashboard, code, text):
    if verb == 'probe' and parse(text).get('probe'):
        return probe_line(dashboard, code, parse(text)['probe'])
    if code:
        return f'{verb} {dashboard}: **failed** ({reason(code)}). {WHERE}'
    found = parse(text)
    parts = [f'{verb} {dashboard}: **succeeded**']
    if 'release' in found:
        parts.append(f"release `{found['release']}`")
    if 'commit' in found:
        parts.append(f"commit `{found['commit'][:12]}`")
    if found.get('verified'):
        parts.append('public release verified')
    return ', '.join(parts)


def main(argv=None, stdin=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--verb', required=True, choices=('deploy', 'rollback', 'republish', 'smoke', 'probe'))
    parser.add_argument('--dashboard', required=True, choices=('airo', 'eeai', 'rsi'))
    parser.add_argument('--exit', required=True, type=int, dest='code')
    args = parser.parse_args(argv)
    code = args.code if 0 <= args.code <= 255 else 1
    print(line(args.verb, args.dashboard, code, (stdin or sys.stdin).read()))
    return code


if __name__ == '__main__':
    sys.exit(main())
