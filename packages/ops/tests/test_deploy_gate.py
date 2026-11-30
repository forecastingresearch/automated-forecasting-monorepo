"""Forced-command gate tests: what a deploy key may and may not run. Nothing is executed."""
import importlib.util
import json
from pathlib import Path
import subprocess

import pytest

spec = importlib.util.spec_from_file_location('deploy_gate', Path(__file__).parents[1] / 'deploy_gate.py')
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

SHA = 'a1b2c3d4e5' * 4


class Recorder:
    """Stands in for subprocess.run and records every argv."""

    def __init__(self, returncode=0, stdout='{}', stderr=''):
        self.calls, self.options = [], []
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr

    def __call__(self, argv, **options):
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
        assert not options.get('shell')
        self.calls.append(argv)
        self.options.append(options)
        if hasattr(options.get('stdout'), 'write'):     # the gate's capture file
            options['stdout'].write(self.stdout.encode())
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


@pytest.fixture(autouse=True)
def quiet_audit(monkeypatch):
    lines = []
    monkeypatch.setattr(gate, 'audit', lines.append)
    return lines


def run(command, *argv, **recorder):
    record = Recorder(**recorder)
    env = {'PATH': '/usr/bin', 'SSH_CONNECTION': '203.0.113.9 50000 10.0.0.1 22'}
    if command is not None:
        env['SSH_ORIGINAL_COMMAND'] = command
    return gate.main(list(argv), environ=env, run=record), record


@pytest.mark.parametrize('command, expected', [
    ('status airo', ['airo', 'status']),
    ('status eeai', ['eeai', 'status']),
    ('deploy airo', ['airo', 'deploy']),
    (f'deploy rsi --commit {SHA}', ['rsi', 'deploy', '--commit', SHA]),
    ('deploy airo --publish-data', ['airo', 'deploy', '--publish-data']),
    ('deploy rsi --keep-publication', ['rsi', 'deploy', '--keep-publication']),
    (f'deploy eeai --commit {SHA} --wait', ['eeai', 'deploy', '--commit', SHA, '--wait']),
    # Options are emitted in one fixed order whatever order the client used.
    (f'deploy eeai --wait --publish-data --commit {SHA}', ['eeai', 'deploy', '--commit', SHA, '--publish-data', '--wait']),
    ('rollback eeai', ['eeai', 'rollback']),
    ('republish rsi', ['rsi', 'republish']),
    ('smoke airo --run-id drill-2026_12-01', ['airo', 'smoke', '--run-id', 'drill-2026_12-01']),
    ('probe airo', ['airo', 'probe']),
    ('probe rsi --dry-run', ['rsi', 'probe', '--dry-run']),
])
def test_permitted_commands_reach_dashboardctl_as_an_argument_list(command, expected):
    code, record = run(command)
    assert code == 0
    assert record.calls == [['/usr/local/bin/dashboardctl', *expected]]
    assert 'SSH_ORIGINAL_COMMAND' not in record.options[0]['env']
    assert record.options[0]['stdin'] == subprocess.DEVNULL


def test_exit_status_of_dashboardctl_is_returned():
    assert run('deploy airo', returncode=7)[0] == 7


def test_status_all_reports_every_dashboard_and_fails_if_one_does():
    calls = []

    def each(argv, **options):
        calls.append(argv)
        ok = argv[1] != 'eeai'
        return subprocess.CompletedProcess(argv, 0 if ok else 1, json.dumps({'jobs_enabled': True}) if ok else '', 'boom')

    env = {'SSH_ORIGINAL_COMMAND': 'status all'}
    assert gate.main([], environ=env, run=each) == 1
    assert calls == [['/usr/local/bin/dashboardctl', name, 'status'] for name in ('airo', 'eeai', 'rsi')]


def test_status_all_error_carries_the_exit_code_only_and_logs_stderr_on_the_server(capsys, quiet_audit):
    code, _ = run('status all', returncode=1, stdout='', stderr='Traceback\n  File "/srv/private/production.py"\nboom')
    out = capsys.readouterr()
    assert code == 1 and json.loads(out.out) == {name: {'error': 'status exited 1'} for name in gate.DASHBOARDS}
    assert '/srv/private' not in out.out + out.err
    assert 'OUTPUT status airo:   File "/srv/private/production.py"' in quiet_audit


def test_status_all_prints_one_json_object(capsys):
    code, record = run('status all', stdout='{"jobs_enabled": true}')
    assert code == 0
    assert json.loads(capsys.readouterr().out) == {name: {'jobs_enabled': True} for name in gate.DASHBOARDS}
    assert all(options['capture_output'] for options in record.options)


@pytest.mark.parametrize('command', [
    None, '', ' ', 'status', 'deploy', 'bash', 'sh -c id', 'status airo eeai', 'status ALL', 'Status airo',
    'deploy all', 'rollback all', 'smoke all --run-id x', 'status forecastbench', 'status ../etc',
    # Commands dashboardctl has but the gate does not expose.
    'tick airo', 'airo status', 'serve airo', 'worker airo --lane forecast', 'run-dashboard rsi --run-id paid',
    'configure-forecastbench airo', 'prune airo', 'build-release airo', 'refresh eeai --verify', 'tick-all',
    # Shell syntax, quoting and whitespace tricks.
    'status airo; id', 'status airo && id', 'status airo | cat', 'status airo > /tmp/x', 'status $(id)',
    'status `id`', 'status airo\nid', 'status airo\n', 'status\tairo', 'status  airo', ' status airo',
    'status airo ', 'status "airo"', "status 'airo'", 'status airo\x00', 'status a\\iro', 'status airo #',
    'status ${IFS}airo', 'status airo\r', 'status аiro',  # Cyrillic а
    # Options on the wrong verb, unknown options, config/path overrides.
    'status airo --commit ' + SHA, 'rollback airo --commit ' + SHA, 'rollback airo --keep-publication',
    'republish rsi --publish-data', 'status airo --history', 'deploy airo --config /tmp/evil.json',
    'deploy airo --config=/tmp/evil.json', 'deploy airo --release x', 'deploy airo --concurrent-build',
    'deploy airo --upload-prefix gs://x', 'deploy airo --lane forecast', 'deploy airo --retry x',
    'deploy airo --run-id x', 'smoke airo --commit ' + SHA, 'deploy airo extra', 'deploy airo -- --wait',
    # Malformed values.
    'deploy airo --commit', 'deploy airo --commit main', 'deploy airo --commit HEAD', 'deploy airo --commit ' + SHA[:39],
    'deploy airo --commit ' + SHA + 'a', 'deploy airo --commit ' + SHA.upper(), 'deploy airo --commit --wait',
    f'deploy airo --commit {SHA} --commit {SHA}', 'deploy airo --publish-data --publish-data',
    'deploy airo --publish-data --keep-publication', 'deploy airo --wait', 'deploy rsi --wait',
    'smoke airo', 'smoke airo --run-id', 'smoke airo --run-id -x', 'smoke airo --run-id --wait',
    'smoke airo --run-id a/b', 'smoke airo --run-id ../x', 'smoke airo --run-id ' + 'x' * 65,
    'smoke airo --run-id a --run-id b', 'status airo ' + 'x' * 300,
    'probe', 'probe all', 'probe airo --dry-run --dry-run', 'probe airo --run-id x', 'probe airo --model gemini',
    'probe airo --commit ' + SHA, 'probe airo --dry-run extra', 'status airo --dry-run', 'deploy airo --dry-run',
    'smoke airo --run-id x --dry-run',
])
def test_everything_else_is_rejected_without_running_anything(command, capsys, quiet_audit):
    code, record = run(command)
    assert code == 2
    assert record.calls == []
    assert 'rejected' in capsys.readouterr().err
    assert quiet_audit and quiet_audit[0].startswith('REJECTED from 203.0.113.9')


def test_read_only_key_can_only_ask_for_status():
    assert run('status all', '--allow', 'status')[0] == 0
    # A probe spends money with the production keys, so the monitoring key cannot ask for one.
    for command in ('deploy airo', 'rollback airo', 'republish airo', 'smoke airo --run-id x', 'probe airo',
                    'probe airo --dry-run'):
        code, record = run(command, '--allow', 'status')
        assert (code, record.calls) == (2, [])


def test_key_restricted_to_some_dashboards():
    code, record = run('status all', '--dashboards', 'eeai,rsi')
    assert [call[1] for call in record.calls] == ['eeai', 'rsi']
    code, record = run('deploy airo', '--dashboards', 'eeai,rsi')
    assert (code, record.calls) == (2, [])
    assert run('deploy rsi', '--dashboards', 'eeai,rsi')[1].calls == [['/usr/local/bin/dashboardctl', 'rsi', 'deploy']]


def test_launcher_path_comes_from_authorized_keys_not_the_client():
    code, record = run('rollback airo', '--dashboardctl', '/opt/forecast/bin/forecast-prod')
    assert record.calls == [['/opt/forecast/bin/forecast-prod', 'airo', 'rollback']]
    # The same text in the client's command is an unknown argument.
    assert run('rollback airo --dashboardctl /bin/sh')[0] == 2


def test_gate_options_reject_unknown_verbs_and_dashboards():
    for argv in (['--allow', 'tick'], ['--allow', ''], ['--dashboards', 'forecastbench']):
        with pytest.raises(SystemExit):
            gate.main(argv, environ={'SSH_ORIGINAL_COMMAND': 'status airo'}, run=Recorder())


def test_decisions_are_audited(quiet_audit):
    run('deploy airo', returncode=3, stdout='')
    assert quiet_audit == ['ACCEPTED from 203.0.113.9: deploy airo', 'FINISHED exit 3: deploy airo']


def test_single_status_passes_json_through_but_keeps_stderr_on_the_server(capsys, quiet_audit):
    code, record = run('status airo', returncode=1, stderr='error: /srv/private/root missing')
    assert code == 1 and record.options[0]['stderr'] == subprocess.PIPE and 'stdout' not in record.options[0]
    assert '/srv/private' not in capsys.readouterr().err
    assert 'OUTPUT status airo: error: /srv/private/root missing' in quiet_audit


RELEASE = '20261201T150000-' + SHA[:12]


def test_deploy_output_stays_on_the_server_and_the_client_gets_allow_listed_fields(capsys, quiet_audit):
    receipt = {'deployed': RELEASE, 'commit': SHA, 'verified': True, 'public_url': 'https://private.example',
               'frontend_commit': SHA, 'data_snapshot_sha256': 'f' * 64}
    code, record = run(f'deploy eeai --commit {SHA} --wait',
                       stdout='Cloning into /srv/private/releases/x\n' + json.dumps(receipt) + '\n')
    out = capsys.readouterr()
    assert code == 0 and out.err == ''
    assert json.loads(out.out) == {'gate': 'deploy', 'dashboard': 'eeai', 'ok': True, 'exit': 0,
                                   'release': RELEASE, 'commit': SHA, 'verified': True}
    options = record.options[0]
    assert hasattr(options['stdout'], 'fileno') and options['stderr'] == subprocess.STDOUT   # a file, not a pipe
    assert options['start_new_session'] is True     # a dropped connection does not signal the deploy
    assert not any(line.startswith('OUTPUT') for line in quiet_audit)


def test_rollback_result_names_the_release(capsys):
    run('rollback airo', stdout=json.dumps({'rolled_back': RELEASE}) + '\n')
    assert json.loads(capsys.readouterr().out) == {'gate': 'rollback', 'dashboard': 'airo', 'ok': True, 'exit': 0,
                                                   'release': RELEASE}


def test_result_ignores_receipt_values_that_are_not_a_release_name_or_sha(capsys):
    run('deploy airo', stdout=json.dumps({'deployed': '/srv/private/x', 'commit': 'user@host'}) + '\n')
    assert json.loads(capsys.readouterr().out) == {'gate': 'deploy', 'dashboard': 'airo', 'ok': True, 'exit': 0}


def test_failed_deploy_returns_only_the_exit_code_and_logs_a_bounded_tail(capsys, quiet_audit):
    noise = '\n'.join(f'line {n} /srv/private/path ' + 'x' * 1000 for n in range(200))
    code, _ = run('deploy airo', returncode=1, stdout=noise + '\nRuntimeError: Required checks have not passed\n')
    out = capsys.readouterr()
    assert code == 1
    assert json.loads(out.out) == {'gate': 'deploy', 'dashboard': 'airo', 'ok': False, 'exit': 1}
    assert 'journalctl -t dashboard-gate' in out.err
    assert '/srv/private' not in out.out + out.err and 'RuntimeError' not in out.out + out.err
    tail = [line for line in quiet_audit if line.startswith('OUTPUT deploy airo: ')]
    assert len(tail) == gate.TAIL_LINES and tail[-1].endswith('RuntimeError: Required checks have not passed')
    assert all(len(line) <= len('OUTPUT deploy airo: ') + gate.TAIL_WIDTH for line in tail)


def test_a_deploy_outlives_its_connection(tmp_path):
    """The client goes away and the session gets SIGHUP; the launcher still finishes and writes output."""
    import os, signal, time
    done = tmp_path / 'done'
    launcher = tmp_path / 'dashboardctl'
    launcher.write_text('#!/usr/bin/env python3\nimport sys, time\nfrom pathlib import Path\n'
                        'print("started", flush=True)\ntime.sleep(1.5)\nprint("x" * 100000, flush=True)\n'
                        f'print("oops", file=sys.stderr, flush=True)\nPath({str(done)!r}).write_text("finished")\n')
    launcher.chmod(0o755)
    script = str(Path(__file__).parents[1] / 'deploy_gate.py')
    proc = subprocess.Popen(['python3', script, '--dashboardctl', str(launcher)], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True,
                            env={'PATH': '/usr/bin:/bin', 'SSH_ORIGINAL_COMMAND': 'deploy airo'})
    time.sleep(0.7)
    proc.stdout.close(); proc.stderr.close()        # the connection is gone
    os.killpg(proc.pid, signal.SIGHUP)              # and the gate's own session is hung up
    proc.wait(timeout=10)
    deadline = time.monotonic() + 10
    while not done.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert done.read_text() == 'finished'


def test_as_a_forced_command_it_runs_the_real_launcher_without_a_shell(tmp_path):
    """End to end through the real file: a stub launcher records its argv."""
    record = tmp_path / 'argv.json'
    launcher = tmp_path / 'dashboardctl'
    launcher.write_text(f'#!/usr/bin/env python3\nimport json, sys\njson.dump(sys.argv[1:], open({str(record)!r}, "w"))\n')
    launcher.chmod(0o755)
    script = str(Path(__file__).parents[1] / 'deploy_gate.py')
    base = ['python3', script, '--dashboardctl', str(launcher)]
    ok = subprocess.run(base, env={'PATH': '/usr/bin:/bin', 'SSH_ORIGINAL_COMMAND': f'deploy rsi --commit {SHA}'})
    assert ok.returncode == 0
    assert json.loads(record.read_text()) == ['rsi', 'deploy', '--commit', SHA]
    record.unlink()
    marker = tmp_path / 'pwned'
    bad = subprocess.run(base, env={'PATH': '/usr/bin:/bin', 'SSH_ORIGINAL_COMMAND': f'status airo; touch {marker}'},
                         capture_output=True, text=True)
    assert bad.returncode == 2 and 'rejected' in bad.stderr
    assert not record.exists() and not marker.exists()


REPORT = {'ok': True, 'dry_run': False, 'snapshot': '2026-11-30',
          'panel': ['Claude Fable 5.2', 'Gemini 4 Neon', 'GPT-6.2 Astra', 'Gemini 4 Carbon'],
          'new': [{'model': 'Gemini 4 Neon', 'id': 'gemini/gemini-4-neon'}], 'omitted': [], 'errors': []}


def test_probe_returns_its_summary_and_nothing_else_the_launcher_printed(capsys, quiet_audit):
    code, record = run('probe airo', stdout='WARN: /srv/private/data is stale\n' + json.dumps(
        {'probe': {**REPORT, 'key': 'sk-secret', 'host': 'box.internal'}}) + '\n')
    out = capsys.readouterr()
    assert code == 0 and out.err == ''
    assert json.loads(out.out) == {'gate': 'probe', 'dashboard': 'airo', 'ok': True, 'exit': 0, 'probe': REPORT}
    assert record.options[0]['start_new_session'] is True and not any(line.startswith('OUTPUT') for line in quiet_audit)


def test_failed_probe_names_the_model_and_a_reason_code_but_never_the_providers_words(capsys, quiet_audit):
    report = {**REPORT, 'ok': False, 'panel': REPORT['panel'][:1], 'new': [], 'omitted': ['Grok 5'],
              'errors': [{'model': 'Gemini 4 Neon', 'reason': 'probe_failed',
                          'error': 'BadRequestError: key AIza-secret at /srv/private'}]}
    code, _ = run('probe airo', returncode=1,
                  stdout='skipped Gemini 4 Neon: BadRequestError AIza-secret /srv/private\n' + json.dumps({'probe': report}) + '\n')
    out = capsys.readouterr()
    assert code == 1 and 'journalctl -t dashboard-gate' in out.err
    assert json.loads(out.out)['probe']['errors'] == [{'model': 'Gemini 4 Neon', 'reason': 'probe_failed'}]
    assert json.loads(out.out)['probe']['omitted'] == ['Grok 5'] and json.loads(out.out)['ok'] is False
    assert 'AIza' not in out.out + out.err and '/srv/private' not in out.out + out.err
    assert any('AIza-secret' in line for line in quiet_audit)     # the detail is in the server's log


@pytest.mark.parametrize('value', ['/srv/private/x', 'user@host', '100.64.0.1:22', 'a`b', '[x](http://e)', 'x' * 200, 7, None,
                                   'two\nlines', '<b>'])
def test_probe_summary_replaces_anything_that_is_not_a_plain_name_id_or_code(value):
    report = gate.probe_report({'ok': 'yes', 'dry_run': 1, 'snapshot': value, 'panel': [value], 'omitted': [value],
                                'new': [{'model': value, 'id': value}], 'errors': [{'model': value, 'reason': value}, value]})
    assert report == {'ok': False, 'dry_run': False, 'panel': ['(unnamed)'], 'omitted': ['(unnamed)'],
                      'new': [{'model': '(unnamed)', 'id': 'other'}],
                      'errors': [{'model': '(unnamed)', 'reason': 'other'}] * 2}


def test_probe_summary_is_bounded_and_absent_when_the_launcher_printed_none(capsys):
    assert len(gate.probe_report({'panel': ['A'] * 500})['panel']) == gate.PROBE_ITEMS
    assert gate.probe_report(['not', 'a', 'report']) is None
    run('probe airo', returncode=1, stdout='Traceback (most recent call last):\n[1, 2]\n{"probe": "no"}\n')
    assert json.loads(capsys.readouterr().out) == {'gate': 'probe', 'dashboard': 'airo', 'ok': False, 'exit': 1}


def test_only_probe_results_carry_a_probe_summary(capsys):
    run('deploy airo', stdout=json.dumps({'probe': REPORT}) + '\n')
    assert 'probe' not in json.loads(capsys.readouterr().out)
