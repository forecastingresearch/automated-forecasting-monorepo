#!/usr/bin/env python3
"""Print the public one-line result of a gate command from its captured output.

    packages/ops/gate_ssh.sh deploy airo --commit SHA > gate.out 2>&1; code=$?
    python3 packages/ops/gate_result.py --verb deploy --dashboard airo --exit "$code" < gate.out

This repository's Actions logs are public. The captured output is never
printed: this reads the gate's JSON result line and prints only success or
failure, the release name and the short commit, each checked against a strict
pattern. On failure it prints a generic reason chosen by exit code and where
the full output is. Exits with the given exit code (1 if it is not 0-255).

Standard library only.
"""
import argparse
import json
import re
import sys

RELEASE = re.compile(r'\d{8}T\d{6}-[0-9a-f]{12}')
COMMIT = re.compile(r'[0-9a-f]{40}')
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
        return found
    return {}


def reason(code):
    if code == 255:
        return ('could not reach the server, or the connection dropped. The command may still be running or may '
                'have finished: run `dashboard-status` before retrying')
    if code == 2:
        return 'the gate rejected the command'
    return f'the server command exited {code}'


def line(verb, dashboard, code, text):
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
    parser.add_argument('--verb', required=True, choices=('deploy', 'rollback', 'republish', 'smoke'))
    parser.add_argument('--dashboard', required=True, choices=('airo', 'eeai', 'rsi'))
    parser.add_argument('--exit', required=True, type=int, dest='code')
    args = parser.parse_args(argv)
    code = args.code if 0 <= args.code <= 255 else 1
    print(line(args.verb, args.dashboard, code, (stdin or sys.stdin).read()))
    return code


if __name__ == '__main__':
    sys.exit(main())
