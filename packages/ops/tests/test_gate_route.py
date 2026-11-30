"""The tailnet route the dashboard workflows take before any gate command."""
import os
import re
import socket
import subprocess
from pathlib import Path

import pytest

OPS = Path(__file__).parents[1]
WORKFLOWS = OPS.parents[1] / '.github' / 'workflows'
NAMES = ('dashboard-deploy.yml', 'dashboard-rollback.yml', 'dashboard-status.yml')
JOIN = re.compile(r'uses: tailscale/github-action@[0-9a-f]{40} # v\d+\.\d+\.\d+\n')


def wait(host, port, seconds='1'):
    env = {'PATH': os.environ['PATH'], 'GATE_HOST': host, 'GATE_PORT': str(port), 'GATE_WAIT_SECONDS': seconds}
    return subprocess.run([str(OPS / 'gate_wait.sh')], env=env, capture_output=True, text=True, timeout=60)


def test_wait_succeeds_when_the_port_accepts_and_does_not_name_the_host():
    with socket.socket() as server:
        server.bind(('127.0.0.1', 0))
        server.listen(1)
        done = wait('svc@127.0.0.1', server.getsockname()[1])
    assert done.returncode == 0
    assert done.stdout.startswith('server reachable after ')
    assert '127.0.0.1' not in done.stdout + done.stderr and 'svc' not in done.stdout + done.stderr


def test_wait_gives_up_without_naming_the_host():
    with socket.socket() as server:
        server.bind(('127.0.0.1', 0))
        port = server.getsockname()[1]  # bound but never listening: connections are refused
        done = wait('svc@127.0.0.1', port, seconds='0')
    assert done.returncode == 69
    assert 'not reachable' in done.stderr
    assert '127.0.0.1' not in done.stdout + done.stderr and 'svc' not in done.stdout + done.stderr


def test_wait_requires_a_host():
    done = subprocess.run([str(OPS / 'gate_wait.sh')], env={'PATH': os.environ['PATH']}, capture_output=True, text=True)
    assert done.returncode != 0


@pytest.mark.parametrize('name', NAMES)
def test_workflow_joins_the_tailnet_before_any_gate_command(name):
    text = (WORKFLOWS / name).read_text()
    joins = JOIN.findall(text)
    assert len(joins) == 1, 'one tailscale/github-action step, pinned by full commit SHA with a version comment'
    step = text[text.index(joins[0]):]
    step = step[:step.index('\n      - ')]
    # Ephemeral OAuth node with the one tag the tailnet policy lets reach the server; no auth key.
    assert 'oauth-client-id: ${{ secrets.TS_OAUTH_CLIENT_ID }}' in step
    assert 'oauth-secret: ${{ secrets.TS_OAUTH_SECRET }}' in step
    assert 'tags: tag:ci-dashboard\n' in step
    assert 'log-mode: quiet' in step
    assert 'authkey' not in text
    # Tailscale SSH would bypass the forced command in authorized_keys.
    assert '--ssh' not in text and 'tailscale ssh' not in text
    join, first_wait, first_gate = text.index(joins[0]), text.index('gate_wait.sh'), text.index('packages/ops/gate_ssh.sh')
    assert join < first_wait < first_gate


def test_scheduled_status_skips_until_the_tailnet_secrets_exist():
    text = (WORKFLOWS / 'dashboard-status.yml').read_text()
    configured = text[text.index('- name: configured?'):text.index('- uses: actions/checkout')]
    assert '$TS_OAUTH_CLIENT_ID' in configured and '$TS_OAUTH_SECRET' in configured
    after = text[text.index('- uses: actions/checkout'):]
    steps = [s for s in after.split('\n      - ') if 'gate_' in s or 'tailscale/github-action' in s]
    assert steps and all("steps.configured.outputs.ready == 'true'" in s for s in steps)
