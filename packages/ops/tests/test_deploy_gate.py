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
])
def test_everything_else_is_rejected_without_running_anything(command, capsys, quiet_audit):
    code, record = run(command)
    assert code == 2
    assert record.calls == []
    assert 'rejected' in capsys.readouterr().err
    assert quiet_audit and quiet_audit[0].startswith('REJECTED from 203.0.113.9')


def test_read_only_key_can_only_ask_for_status():
    assert run('status all', '--allow', 'status')[0] == 0
    for command in ('deploy airo', 'rollback airo', 'republish airo', 'smoke airo --run-id x'):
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
    run('deploy airo', returncode=3)
    assert quiet_audit == ['ACCEPTED from 203.0.113.9: deploy airo', 'FINISHED exit 3: deploy airo']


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
