"""The bridge that carries the gate's request into a container (dashboardctl_container.py)."""
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

OPS = Path(__file__).parents[1]
SCRIPT = OPS / 'dashboardctl_container.py'
sys.path.insert(0, str(OPS))
import deploy_gate  # noqa: E402

spec = importlib.util.spec_from_file_location('dashboardctl_container', SCRIPT)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)

SHA = 'a' * 40
CONFIG = {'machine': 'box-1', 'user': 'runner', 'launcher': '/home/runner/.local/bin/launch'}
# Every shape of command the gate accepts, as a client would send it.
GATE_COMMANDS = [
    *(f'{verb} {name}' for verb in ('status', 'deploy', 'rollback', 'republish') for name in ('airo', 'eeai', 'rsi')),
    f'deploy airo --commit {SHA}',
    'deploy rsi --publish-data',
    'deploy airo --keep-publication',
    f'deploy rsi --commit {SHA} --keep-publication',
    f'deploy eeai --commit {SHA} --wait',
    f'deploy eeai --wait --publish-data --commit {SHA}',
    'deploy eeai --wait',
    'smoke airo --run-id gate-install',
    'smoke rsi --run-id A_b-9',
    *(f'probe {name}{flag}' for name in ('airo', 'eeai', 'rsi') for flag in ('', ' --dry-run')),
]
REFUSED = [
    [],
    ['airo'],
    ['all', 'status'],
    ['airo', 'tick'],
    ['airo', 'worker', '--lane', 'forecast'],
    ['airo', 'run-dashboard', '--run-id', 'x'],
    ['eeai', 'refresh', '--verify'],
    ['airo', 'configure-forecastbench'],
    ['tick-all'],
    ['airo; id', 'status'],
    ['../airo', 'status'],
    ['airo', 'status', '--config', '/tmp/x'],
    ['airo', 'status', ''],
    ['airo', 'rollback', '--commit', SHA],
    ['airo', 'deploy', '--commit'],
    ['airo', 'deploy', '--commit', 'main'],
    ['airo', 'deploy', '--commit', SHA.upper()],
    ['airo', 'deploy', '--commit', SHA + '\n'],
    ['airo', 'deploy', '--commit', SHA, '--commit', SHA],
    ['airo', 'deploy', '--publish-data', '--keep-publication'],
    ['airo', 'deploy', '--wait'],
    ['airo', 'deploy', '--publish-data', '--commit', SHA],   # not the gate's order
    ['airo', 'deploy', '--concurrent-build'],
    ['airo', 'smoke'],
    ['airo', 'smoke', '--run-id', '-x'],
    ['airo', 'smoke', '--run-id', 'a b'],
    ['airo', 'smoke', '--run-id', 'ok', '--lane', 'forecast'],
    ['airo', 'probe', '--dry-run', '--dry-run'],
    ['airo', 'probe', '--run-id', 'x'],
    ['airo', 'probe', '--check'],
    ['airo', 'probe', 'gemini-4-neon'],
    ['all', 'probe'],
    ['airo', 'status', '--dry-run'],
    ['airo', 'deploy', '--dry-run'],
    ['--machine=other', 'status'],
    ['airo', '--uid=root'],
]


def gate_argv(command):
    verb, targets, options = deploy_gate.parse(command)
    return deploy_gate.argv_for('dashboardctl', verb, targets[0], options)[1:]


def run_main(argv, *, euid, config=None, tmp_path=None):
    """Call main() with execve captured; return (exit code, argv handed to execve, its environment)."""
    seen = []
    path = None
    if config is not None:
        path = tmp_path / 'container.json'
        path.write_text(json.dumps(config))
        path.chmod(0o644)
    real = bridge.settings
    bridge.settings = lambda p=bridge.CONFIG: real(p if path is None else path, trusted_owner=os.getuid())
    try:
        code = bridge.main(argv, euid=euid, execve=lambda file, args, env: seen.append((file, args, env)),
                           this_file='/usr/local/bin/dashboardctl')
    finally:
        bridge.settings = real
    return code, seen


def test_same_dashboards_and_commands_as_the_gate():
    assert bridge.DASHBOARDS == deploy_gate.DASHBOARDS and bridge.VERBS == deploy_gate.VERBS
    assert bridge.COMMIT.pattern == deploy_gate.COMMIT.pattern and bridge.RUN_ID.pattern == deploy_gate.RUN_ID.pattern
    # The gate's default launcher path is where HANDOFF.md installs the bridge.
    assert deploy_gate.DASHBOARDCTL == '/usr/local/bin/dashboardctl'


@pytest.mark.parametrize('command', GATE_COMMANDS)
def test_accepts_exactly_what_the_gate_produces(command):
    request = gate_argv(command)
    assert bridge.check(request) == request


def test_status_all_is_the_gate_asking_once_per_dashboard():
    verb, targets, options = deploy_gate.parse('status all')
    for name in targets:
        assert bridge.check([name, verb, *options]) == [name, 'status']


@pytest.mark.parametrize('argv', REFUSED, ids=lambda argv: ' '.join(argv) or 'empty')
def test_refuses_everything_else_without_starting_anything(argv, tmp_path, capsys):
    with pytest.raises(bridge.Refused):
        bridge.check(argv)
    for euid in (0, 1000):
        code, seen = run_main(argv, euid=euid, config=CONFIG, tmp_path=tmp_path)
        assert code == 2 and seen == []
    assert 'dashboardctl: refused' in capsys.readouterr().err


def test_unprivileged_caller_reenters_through_sudo_with_the_checked_request(tmp_path):
    code, seen = run_main(['eeai', 'deploy', '--commit', SHA, '--wait'], euid=1000)
    assert code == 127 and len(seen) == 1
    file, args, env = seen[0]
    assert file == '/usr/bin/sudo'
    assert args == ['/usr/bin/sudo', '-n', '--', '/usr/local/bin/dashboardctl', 'eeai', 'deploy', '--commit', SHA, '--wait']
    assert env == bridge.HOST_ENV


def test_root_starts_the_launcher_in_the_container_as_the_guest_user(tmp_path):
    code, seen = run_main(['airo', 'smoke', '--run-id', 'gate-install'], euid=0, config=CONFIG, tmp_path=tmp_path)
    assert code == 127 and len(seen) == 1
    file, args, env = seen[0]
    assert file == '/usr/bin/systemd-run' == args[0]
    split = args.index('--')
    options, guest = args[1:split], args[split + 1:]
    assert guest == ['/home/runner/.local/bin/launch', 'airo', 'smoke', '--run-id', 'gate-install']
    assert set(options) == {
        '--machine=box-1', '--uid=runner', '--working-directory=/home/runner', '--setenv=HOME=/home/runner',
        '--setenv=PATH=/usr/local/bin:/usr/bin:/bin', '--quiet', '--wait', '--collect', '--pipe',
        '--expand-environment=no', '--service-type=exec'}
    # No terminal in the container, and nothing of the caller's environment.
    assert '--pty' not in args and env == bridge.HOST_ENV
    assert not any('SSH' in key or 'PYTHON' in key for key in env)


def test_request_is_never_given_to_a_shell():
    source = SCRIPT.read_text()
    assert 'shell=True' not in source and 'os.system' not in source and 'subprocess' not in source
    assert '/bin/sh' not in source and '/bin/bash' not in source
    # Isolated mode: no PYTHON* variables or user site directory when run as root.
    assert source.startswith('#!/usr/bin/python3 -I\n')
    imports = set(re.findall(r'^import (\w+)', source, re.M))
    assert imports == {'json', 'os', 're', 'stat', 'sys'}, 'standard library only'


def test_container_details_come_only_from_the_root_owned_file(tmp_path, monkeypatch):
    # Neither arguments nor environment can redirect the bridge.
    monkeypatch.setenv('DASHBOARD_CONFIG_DIR', str(tmp_path))
    monkeypatch.setenv('MACHINE', 'other')
    code, seen = run_main(['rsi', 'status'], euid=0, config=CONFIG, tmp_path=tmp_path)
    assert seen[0][1][1] == '--machine=box-1'
    assert bridge.CONFIG == '/etc/dashboard-gate/container.json'
    source = SCRIPT.read_text()
    assert 'os.environ' not in source and 'getenv' not in source


def write(tmp_path, data, mode=0o644):
    path = tmp_path / 'container.json'
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    path.chmod(mode)
    return path


def test_settings_accepts_a_private_or_world_readable_root_file(tmp_path):
    for mode in (0o600, 0o644, 0o444):
        assert bridge.settings(write(tmp_path, CONFIG, mode), trusted_owner=os.getuid()) == CONFIG


@pytest.mark.parametrize('mode', [0o664, 0o646, 0o666, 0o777])
def test_settings_refuses_a_file_others_can_write(tmp_path, mode):
    with pytest.raises(bridge.Refused, match='owned by root'):
        bridge.settings(write(tmp_path, CONFIG, mode), trusted_owner=os.getuid())


def test_settings_refuses_a_file_that_is_not_roots(tmp_path):
    if os.getuid() == 0:
        pytest.skip('needs a non-root test user')
    with pytest.raises(bridge.Refused, match='owned by root'):
        bridge.settings(write(tmp_path, CONFIG))   # trusted owner is root; the file is the test user's


def test_settings_refuses_a_missing_file_a_directory_and_bad_json(tmp_path):
    with pytest.raises(bridge.Refused, match='cannot read'):
        bridge.settings(tmp_path / 'absent.json', trusted_owner=os.getuid())
    with pytest.raises(bridge.Refused):
        bridge.settings(tmp_path, trusted_owner=os.getuid())
    with pytest.raises(bridge.Refused, match='cannot read'):
        bridge.settings(write(tmp_path, '{not json'), trusted_owner=os.getuid())


@pytest.mark.parametrize('change', [
    {'machine': '--uid=root'}, {'machine': 'a b'}, {'machine': ''}, {'machine': 'a/b'}, {'machine': 'x' * 65},
    {'user': 'root'}, {'user': '0'}, {'user': 'Agent'}, {'user': 'a b'}, {'user': ''},
    {'launcher': 'bin/launch'}, {'launcher': '/home/runner/../root/x'}, {'launcher': '/a/./b'},
    {'launcher': '/a/..'}, {'launcher': '/-x'}, {'launcher': '/a b'}, {'launcher': '/a/%i'}, {'launcher': '/a/$HOME'},
    {'launcher': '/a//b'}, {'launcher': '/a/b/'}, {'launcher': ''},
    {'launcher': ['/bin/sh', '-c']}, {'extra': 'x'},
], ids=str)
def test_settings_refuses_unsafe_values(tmp_path, change):
    with pytest.raises(bridge.Refused):
        bridge.settings(write(tmp_path, {**CONFIG, **change}), trusted_owner=os.getuid())


def test_settings_refuses_a_missing_key_or_another_shape(tmp_path):
    for data in ({'machine': 'box-1', 'user': 'runner'}, [], 'box-1', None):
        with pytest.raises(bridge.Refused):
            bridge.settings(write(tmp_path, data), trusted_owner=os.getuid())


def test_root_without_a_usable_file_starts_nothing(tmp_path, capsys):
    code = bridge.main(['airo', 'status'], euid=0, execve=lambda *a: pytest.fail('started a process'),
                       config_path=str(tmp_path / 'absent.json'))
    assert code == 2 and 'refused' in capsys.readouterr().err


def test_the_file_runs_as_a_program_and_refuses_from_its_shebang():
    if not Path('/usr/bin/python3').exists():
        pytest.skip('no /usr/bin/python3 for the shebang')
    done = subprocess.run([str(SCRIPT), 'airo', 'tick'], capture_output=True, text=True, timeout=30)
    assert done.returncode == 2 and done.stdout == ''
    assert done.stderr == "dashboardctl: refused: unknown command 'tick'\n"


def test_gate_reaches_the_bridge_and_gets_its_refusal_as_a_failed_status(tmp_path):
    """End to end without privileges: the gate runs the real file, which stops at sudo or at the check."""
    if not Path('/usr/bin/python3').exists():
        pytest.skip('no /usr/bin/python3 for the shebang')
    seen = []

    def run(argv, **kwargs):
        seen.append(argv)
        # The gate hands over DASHBOARD VERB; make the bridge refuse by asking as if for an unknown verb.
        return subprocess.run([argv[0], argv[1], 'tick'], **{k: v for k, v in kwargs.items() if k != 'env'})

    code = deploy_gate.main(['--dashboardctl', str(SCRIPT), '--allow', 'status'],
                            environ={'SSH_ORIGINAL_COMMAND': 'status rsi'}, run=run)
    assert seen == [[str(SCRIPT), 'rsi', 'status']] and code == 2


def test_runbook_installs_the_bridge_with_one_sudo_rule_and_a_dedicated_account():
    text = (OPS / 'HANDOFF.md').read_text()
    section = text[text.index('### 2a. If the dashboards run in a container'):text.index('### 3. Authorize the keys')]
    assert 'sudo install -D -o root -g root -m 0755 dashboardctl_container.py /usr/local/bin/dashboardctl' in section
    assert "echo 'dashboard-gate ALL=(root) NOPASSWD: /usr/local/bin/dashboardctl' > dashboard-gate.sudoers" in section
    assert section.count('NOPASSWD') == 1 and 'visudo -cf' in section
    assert '--shell /bin/sh dashboard-gate' in section and "usermod -p '*' dashboard-gate" in section
    assert bridge.CONFIG in section
    # Machine names stay out of git: the runbook uses placeholders.
    assert '"machine": "<container>"' in section and '"user": "<guest user>"' in section
    # The pre-key check uses the read-only command only.
    check = section[section.index('**Check it before any key exists**'):]
    commands = re.findall(r'^sudo -u dashboard-gate .*$', check, re.M)
    assert len(commands) == 4 and not any(re.search(r'\b(deploy|rollback|republish|smoke|probe)\b', line) for line in commands)
    # sshd that ships masked: host keys first, and the socket unit stays off.
    step0 = text[text.index('**0c.'):text.index('**0d.')]
    assert step0.index('sudo ssh-keygen -A') < step0.index('sudo systemctl unmask ssh.service')
    assert 'unmask ssh.socket' not in text and 'leave `ssh.socket` masked' in step0
    # The masked socket is still linked as a requirement of the service; the links go before it is started.
    unmask, enable = step0.index('sudo systemctl unmask ssh.service'), step0.index('sudo systemctl enable --now ssh.service')
    for link in ('/etc/systemd/system/ssh.service.requires/ssh.socket', '/etc/systemd/system/sockets.target.wants/ssh.socket'):
        assert unmask < step0.index(link) < step0.index('sudo systemctl daemon-reload', unmask) < enable
    # sshd may read a trailing comment on AllowUsers as more user patterns.
    assert re.search(r'^AllowUsers <service account>$', step0, re.M)
    assert not re.search(r'^AllowUsers .*#', text, re.M)


def test_runbook_joins_the_tailnet_without_taking_over_the_resolver_or_ssh():
    text = (OPS / 'HANDOFF.md').read_text()
    step = text[text.index('**0b.'):text.index('**0c.')]
    ups = re.findall(r'^sudo tailscale up .*$', step, re.M)
    assert len(ups) == 1 and '--accept-dns=false' in ups[0] and '--advertise-tags=tag:forecast-prod' in ups[0]
    assert not re.search(r'--ssh(?!=false)', ups[0].split('#')[0])
    assert 'sudo tailscale set --ssh=false' in step and '/etc/resolv.conf' in step
    # No real addresses in the runbook: tailnet addresses appear only as placeholders.
    assert not re.search(r'\b100\.\d{1,3}\.\d{1,3}\.\d{1,3}\b', text)
