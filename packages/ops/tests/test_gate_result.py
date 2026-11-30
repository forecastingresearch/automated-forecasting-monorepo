"""What a deploy or rollback step may print to a public Actions log."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location('gate_result', Path(__file__).parents[1] / 'gate_result.py')
result = importlib.util.module_from_spec(spec)
spec.loader.exec_module(result)

SHA = 'a1b2c3d4e5' * 4
RELEASE = '20261201T150000-' + SHA[:12]


def run(text, verb='deploy', dashboard='airo', code=0):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        status = result.main(['--verb', verb, '--dashboard', dashboard, '--exit', str(code)], stdin=io.StringIO(text))
    return status, out.getvalue()


def test_success_prints_release_and_short_commit_only():
    line = json.dumps({'gate': 'deploy', 'dashboard': 'airo', 'ok': True, 'exit': 0, 'release': RELEASE,
                       'commit': SHA, 'verified': True, 'public_url': 'https://private.example'})
    code, text = run('Warning: Permanently added host\n' + line + '\n')
    assert code == 0
    assert text == f'deploy airo: **succeeded**, release `{RELEASE}`, commit `{SHA[:12]}`, public release verified\n'


def test_raw_server_output_is_never_printed_even_from_a_gate_that_streams_it():
    raw = ('Cloning into /srv/private/releases/x\n'
           + json.dumps({'deployed': RELEASE, 'commit': SHA, 'public_url': 'https://private.example'}) + '\n')
    code, text = run(raw)
    assert (code, text) == (0, 'deploy airo: **succeeded**\n')
    crafted = json.dumps({'gate': 'deploy', 'release': '/srv/private', 'commit': 'operator@host', 'verified': 'yes'})
    assert run(crafted)[1] == 'deploy airo: **succeeded**\n'


def test_failure_prints_a_generic_reason_and_where_the_output_is():
    raw = 'Traceback (most recent call last):\n  File "/srv/private/production.py"\nRuntimeError: operator@host\n'
    code, text = run(raw + json.dumps({'gate': 'deploy', 'ok': False, 'exit': 1}), code=1)
    assert code == 1
    assert text == ('deploy airo: **failed** (the server command exited 1). '
                    'The full output is on the server: `journalctl -t dashboard-gate`.\n')
    code, text = run('dashboard-gate: rejected: unknown dashboard', verb='rollback', dashboard='rsi', code=2)
    assert code == 2 and 'the gate rejected the command' in text and 'unknown dashboard' not in text


def test_a_lost_connection_says_to_check_status_before_retrying():
    code, text = run('ssh: connect to host private.example port 22: Connection timed out', code=255)
    assert code == 255 and 'run `dashboard-status` before retrying' in text and 'private.example' not in text


def test_an_impossible_exit_code_still_fails():
    assert run('', code=-1)[0] == 1 and run('', code=999)[0] == 1
