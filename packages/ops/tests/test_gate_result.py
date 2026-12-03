"""What a deploy or rollback step may print to a public Actions log."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import deploy_gate  # noqa: E402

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


PANEL = ['Claude Fable 5.2', 'Gemini 4 Neon', 'GPT-6.2 Astra', 'Gemini 4 Carbon']
REPORT = {'ok': True, 'dry_run': False, 'snapshot': '2026-11-30', 'panel': PANEL,
          'new': [{'model': 'Gemini 4 Neon', 'id': 'gemini/gemini-4-neon'}], 'omitted': [], 'errors': []}


def gate_line(report, code=0):
    return json.dumps({'gate': 'probe', 'dashboard': 'airo', 'ok': code == 0, 'exit': code, 'probe': report}) + '\n'


def test_probe_success_names_the_panel_and_the_model_that_answered():
    code, text = run('Warning: Permanently added host\n' + gate_line(REPORT), verb='probe')
    assert code == 0
    assert text == ('probe airo: **succeeded**; index of 2026-11-30; panel `Claude Fable 5.2`, `Gemini 4 Neon`, '
                    '`GPT-6.2 Astra`, `Gemini 4 Carbon`; new: `Gemini 4 Neon` as `gemini/gemini-4-neon` (answered the probe)\n')


def test_probe_dry_run_says_nothing_was_called_and_a_settled_panel_says_so():
    _, text = run(gate_line({**REPORT, 'dry_run': True}), verb='probe')
    assert '**succeeded** (dry run: nothing was called)' in text and '(matched, not called)' in text
    _, text = run(gate_line({**REPORT, 'new': []}), verb='probe')
    assert text.endswith('no new model: every member already has a row\n')


def test_probe_failure_says_which_model_and_why_in_fixed_words():
    report = {**REPORT, 'ok': False, 'panel': PANEL[:1] + PANEL[2:], 'new': [], 'omitted': ['Grok 5'],
              'errors': [{'model': 'Gemini 4 Neon', 'reason': 'probe_failed'}]}
    code, text = run('BadRequestError: AIza-secret at /srv/private\n' + gate_line(report, code=1), verb='probe', code=1)
    assert code == 1
    assert 'probe airo: **failed**' in text and 'cannot be run: `Gemini 4 Neon` (it did not answer the probe)' in text
    assert 'left out for want of an API key: `Grok 5`' in text and 'journalctl -t dashboard-gate' in text
    assert 'AIza' not in text and '/srv/private' not in text and text.count('\n') == 1


def test_probe_without_a_summary_fails_generically():
    assert run('ssh: connect to host 100.64.0.1 port 22: timed out\n', verb='probe', code=255)[1].startswith(
        'probe airo: **failed** (could not reach the server')
    assert 'the gate rejected the command' in run('dashboard-gate: rejected: unknown command\n', verb='probe', code=2)[1]
    # An older gate, or another verb, cannot make this print a probe summary.
    assert run(json.dumps({'gate': 'deploy', 'probe': REPORT}) + '\n', verb='probe')[1] == 'probe airo: **succeeded**\n'


@pytest.mark.parametrize('value', ['/srv/private/x', 'user@host', 'a`b', '[x](http://e)', 'two\nlines', '<b>', 7])
def test_probe_summary_is_checked_again_here_exactly_as_the_gate_checks_it(value):
    hostile = {'ok': True, 'dry_run': False, 'snapshot': value, 'panel': [value, 'Gemini 4 Neon'], 'omitted': [value],
               'new': [{'model': value, 'id': value}], 'errors': [{'model': value, 'reason': value}]}
    assert result.probe_report(hostile) == deploy_gate.probe_report(hostile)
    assert result.probe_report(REPORT) == deploy_gate.probe_report(REPORT) == REPORT
    _, text = run(gate_line(hostile), verb='probe')
    assert str(value) not in text and '`(unnamed)`' in text and text.count('\n') == 1
    for name in ('MODEL_NAME', 'MODEL_ID', 'SNAPSHOT'):
        assert getattr(result, name).pattern == getattr(deploy_gate, name).pattern
    assert result.PROBE_REASONS == deploy_gate.PROBE_REASONS and set(result.WHY) == {*result.PROBE_REASONS, 'other'}
