"""The route (IAP tunnel or tailnet) the dashboard workflows take before any gate command."""
import http.server
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

OPS = Path(__file__).parents[1]
WORKFLOWS = OPS.parents[1] / '.github' / 'workflows'
NAMES = ('dashboard-deploy.yml', 'dashboard-rollback.yml', 'dashboard-status.yml', 'dashboard-probe.yml')
JOIN = re.compile(r'uses: tailscale/github-action@[0-9a-f]{40} # v\d+\.\d+\.\d+\n')
GCP_AUTH = re.compile(r'uses: google-github-actions/auth@[0-9a-f]{40} # v\d+\.\d+\.\d+\n')
GCP_GCLOUD = re.compile(r'uses: google-github-actions/setup-gcloud@[0-9a-f]{40} # v\d+\.\d+\.\d+\n')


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
    # GCP IAP + OIDC path is also pinned by full commit SHA and starts the tunnel before gate_wait.sh.
    auths = GCP_AUTH.findall(text)
    gclouds = GCP_GCLOUD.findall(text)
    assert len(auths) == 1 and len(gclouds) == 1
    assert 'workload_identity_provider: ${{ secrets.GCP_WIF_PROVIDER }}' in text
    assert 'service_account: ${{ secrets.GCP_SERVICE_ACCOUNT }}' in text
    assert 'packages/ops/gate_iap_tunnel.sh' in text
    assert text.index(auths[0]) < text.index(gclouds[0]) < text.index('gate_iap_tunnel.sh') < first_wait < first_gate


def test_scheduled_status_skips_until_the_route_secrets_exist():
    text = (WORKFLOWS / 'dashboard-status.yml').read_text()
    configured = text[text.index('- name: configured?'):text.index('- uses: actions/checkout')]
    assert '$TS_OAUTH_CLIENT_ID' in configured and '$TS_OAUTH_SECRET' in configured
    assert '$GCP_WIF_PROVIDER' in configured and '$GCP_SERVICE_ACCOUNT' in configured
    after = text[text.index('- uses: actions/checkout'):]
    steps = [s for s in after.split('\n      - ') if 'gate_' in s or 'tailscale/github-action' in s or 'google-github-actions/' in s]
    assert steps and all("steps.configured.outputs.ready == 'true'" in s for s in steps)


# ---- IAP route: the tunnel's local port is the one gate_wait.sh and gate_ssh.sh use ----

STUB = """#!/usr/bin/env bash
# Records its arguments, one per line, and the known_hosts file ssh was given.
out="$STUB_OUT/$(basename "$0")"
printf '%s\\n' "$@" > "$out.args"
for arg in "$@"; do
    case "$arg" in UserKnownHostsFile=*) cp "${arg#UserKnownHostsFile=}" "$out.known_hosts" ;; esac
done
"""


@pytest.fixture
def stubs(tmp_path):
    """gcloud and ssh stand-ins on PATH, a GITHUB_ENV file, and a helper to read it back."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    for name in ('gcloud', 'ssh'):
        (bin_dir / name).write_text(STUB)
        (bin_dir / name).chmod(0o755)
    github_env = tmp_path / 'github_env'
    github_env.write_text('')
    env = {
        'PATH': f"{bin_dir}:{os.environ['PATH']}", 'STUB_OUT': str(tmp_path), 'RUNNER_TEMP': str(tmp_path),
        'GITHUB_ENV': str(github_env), 'GCP_PROJECT': 'proj', 'GCP_ZONE': 'zone-a', 'GCP_INSTANCE': 'forecast-prod',
    }

    def exported():
        return dict(line.split('=', 1) for line in github_env.read_text().splitlines())

    def args(name):
        deadline = 50
        path = tmp_path / f'{name}.args'
        while not path.exists() and deadline:
            deadline -= 1
            threading.Event().wait(0.1)
        return path.read_text().splitlines()

    return env, exported, args, tmp_path


def start_tunnel(env, **extra):
    done = subprocess.run([str(OPS / 'gate_iap_tunnel.sh')], env={**env, **extra}, capture_output=True, text=True, timeout=30)
    recorded = Path(env['STUB_OUT']) / 'gcloud.args'
    for _ in range(100):  # the tunnel runs in the background; let the stand-in record before it is stopped
        if done.returncode != 0 or recorded.exists():
            break
        time.sleep(0.05)
    subprocess.run([str(OPS / 'gate_iap_tunnel.sh'), 'stop'], env=env, capture_output=True, timeout=30)
    return done


@pytest.mark.parametrize('deploy_port, remote', [(None, '22'), ('', '22'), ('22', '22'), ('2200', '2200')])
def test_tunnel_forwards_a_fixed_local_port_to_the_servers_sshd_port(stubs, deploy_port, remote):
    env, exported, args, _ = stubs
    extra = {} if deploy_port is None else {'GATE_PORT': deploy_port}
    done = start_tunnel(env, **extra)
    assert done.returncode == 0 and done.stdout == 'started IAP tunnel\n'
    gcloud = args('gcloud')
    # DASHBOARD_DEPLOY_PORT is the remote end; it never becomes the local port.
    assert gcloud[:4] == ['compute', 'start-iap-tunnel', 'forecast-prod', remote]
    assert '--local-host-port=127.0.0.1:2222' in gcloud
    assert '--project=proj' in gcloud and '--zone=zone-a' in gcloud
    assert exported() == {'GATE_TRANSPORT': 'iap', 'GATE_IAP_LOCAL_PORT': '2222'}


def test_wait_and_ssh_use_the_port_the_tunnel_listens_on(stubs):
    """The reviewer's failure: tunnel on 2222, wait and ssh on 22 (or on DASHBOARD_DEPLOY_PORT)."""
    env, exported, args, tmp_path = stubs
    with socket.socket() as tunnel_end, socket.socket() as decoy:
        tunnel_end.bind(('127.0.0.1', 0))
        tunnel_end.listen(1)
        local = str(tunnel_end.getsockname()[1])
        decoy.bind(('127.0.0.1', 0))            # bound, not listening: stands for the server's own port
        sshd_port = str(decoy.getsockname()[1])
        assert start_tunnel(env, GATE_PORT=sshd_port, GATE_IAP_LOCAL_PORT=local).returncode == 0
        gcloud = args('gcloud')
        assert gcloud[3] == sshd_port and f'--local-host-port=127.0.0.1:{local}' in gcloud
        # Later steps see what the tunnel step wrote to GITHUB_ENV, plus the job-level variables.
        # The host in DASHBOARD_DEPLOY_HOST is unroutable here: under IAP it must not be used.
        later = {**env, **exported(), 'GATE_HOST': 'svc@192.0.2.1', 'GATE_PORT': sshd_port, 'GATE_WAIT_SECONDS': '0'}
        waited = subprocess.run([str(OPS / 'gate_wait.sh')], env=later, capture_output=True, text=True, timeout=60)
        assert waited.returncode == 0, waited.stderr
        ssh_env = {**later, 'GATE_SSH_KEY': 'KEY', 'GATE_KNOWN_HOSTS': 'forecast-prod ssh-ed25519 AAAAhostkey'}
        ran = subprocess.run([str(OPS / 'gate_ssh.sh'), 'status', 'all'], env=ssh_env, capture_output=True, text=True, timeout=60)
        assert ran.returncode == 0, ran.stderr
    ssh = args('ssh')
    assert ssh[ssh.index('-p') + 1] == local
    assert ssh[-3:] == ['--', 'svc@127.0.0.1', 'status all']
    # The key presented through the tunnel is checked against the line pinned for the server, not for 127.0.0.1.
    assert 'HostKeyAlias=forecast-prod' in ssh and 'StrictHostKeyChecking=yes' in ssh
    assert (tmp_path / 'ssh.known_hosts').read_text() == 'forecast-prod ssh-ed25519 AAAAhostkey\n'
    assert '192.0.2.1' not in ' '.join(ssh)


def test_tailscale_route_is_unchanged_by_the_iap_settings(stubs):
    env, _, args, _ = stubs
    base = {**env, 'GATE_SSH_KEY': 'KEY', 'GATE_KNOWN_HOSTS': '100.64.0.1 ssh-ed25519 AAAA', 'GATE_HOST': 'svc@100.64.0.1'}
    for extra, port in (({}, '22'), ({'GATE_PORT': ''}, '22'), ({'GATE_PORT': '2200'}, '2200'),
                        ({'GATE_PORT': '2200', 'GATE_IAP_LOCAL_PORT': '2222'}, '2200')):
        ran = subprocess.run([str(OPS / 'gate_ssh.sh'), 'status', 'all'], env={**base, **extra}, capture_output=True, text=True, timeout=60)
        assert ran.returncode == 0, ran.stderr
        ssh = args('ssh')
        assert ssh[ssh.index('-p') + 1] == port
        assert ssh[-3:] == ['--', 'svc@100.64.0.1', 'status all']
        assert not any(a.startswith('HostKeyAlias') for a in ssh)
        (Path(env['STUB_OUT']) / 'ssh.args').unlink()


def test_wait_on_the_tailscale_route_uses_the_host_and_port_given():
    with socket.socket() as server:
        server.bind(('127.0.0.1', 0))
        server.listen(1)
        port = server.getsockname()[1]
        assert wait('svc@127.0.0.1', port, seconds='0').returncode == 0
        # A leftover IAP port is ignored unless the IAP transport was selected.
        env = {'PATH': os.environ['PATH'], 'GATE_HOST': 'svc@127.0.0.1', 'GATE_PORT': str(port),
               'GATE_WAIT_SECONDS': '0', 'GATE_IAP_LOCAL_PORT': '1'}
        assert subprocess.run([str(OPS / 'gate_wait.sh')], env=env, capture_output=True).returncode == 0


@pytest.mark.parametrize('extra', [
    {'GATE_TRANSPORT': 'ssm'}, {'GATE_TRANSPORT': 'iap', 'GATE_IAP_LOCAL_PORT': '22; id'},
    {'GATE_PORT': 'ssh'}, {'GATE_TRANSPORT': 'iap', 'GATE_HOST': '127.0.0.1'},
])
def test_bad_route_settings_stop_before_any_connection(stubs, extra):
    env, _, _, tmp_path = stubs
    full = {**env, 'GATE_HOST': 'svc@192.0.2.1', 'GATE_SSH_KEY': 'KEY', 'GATE_KNOWN_HOSTS': 'x', 'GATE_WAIT_SECONDS': '0', **extra}
    for script, argv in (('gate_wait.sh', []), ('gate_ssh.sh', ['status'])):
        done = subprocess.run([str(OPS / script), *argv], env=full, capture_output=True, text=True, timeout=60)
        assert done.returncode == 64, (script, done.stderr)
        assert '192.0.2.1' not in done.stdout + done.stderr
    assert not (tmp_path / 'ssh.args').exists()


def test_tunnel_refuses_non_numeric_ports_and_missing_settings(stubs):
    env, exported, _, tmp_path = stubs
    assert start_tunnel(env, GATE_PORT='22 --project=other').returncode == 64
    assert start_tunnel(env, GATE_IAP_LOCAL_PORT='x').returncode == 64
    assert start_tunnel({k: v for k, v in env.items() if k != 'GCP_INSTANCE'}).returncode != 0
    assert exported() == {} and not (tmp_path / 'gcloud.args').exists()


@pytest.mark.parametrize('name', NAMES)
def test_workflows_leave_both_ports_to_the_scripts(name):
    text = (WORKFLOWS / name).read_text()
    # One meaning for DASHBOARD_DEPLOY_PORT (the server's sshd port) on both routes; no local port in YAML.
    assert text.count('GATE_PORT: ${{ vars.DASHBOARD_DEPLOY_PORT }}') == 1
    assert 'GATE_IAP_LOCAL_PORT' not in text and '2222' not in text and 'GATE_TRANSPORT' not in text
    assert text.count('run: packages/ops/gate_iap_tunnel.sh\n') == 1
    assert text.count('run: packages/ops/gate_iap_tunnel.sh stop\n') == 1


# ---- Public URL check: 401/403 are healthy for EEAI only ----

class Fixed(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        code = int(self.path.strip('/'))
        self.send_response(code)
        if 300 <= code < 400:
            self.send_header('Location', '/200')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture(scope='module')
def site():
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Fixed)
    threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True).start()
    yield f'http://127.0.0.1:{server.server_address[1]}'
    server.shutdown()
    server.server_close()


def public_check(dashboard, url, tmp_path):
    out = tmp_path / 'public.md'
    env = {'PATH': os.environ['PATH'], 'DASHBOARD': dashboard, 'PUBLIC_URL': url, 'PUBLIC_URL_RETRIES': '0', 'PUBLIC_URL_TIMEOUT': '5'}
    done = subprocess.run([str(OPS / 'public_url_check.sh'), str(out)], env=env, capture_output=True, text=True, timeout=60)
    return done, out.read_text() if out.exists() else None


needs_curl = pytest.mark.skipif(shutil.which('curl') is None and not os.environ.get('CI'), reason='curl is not installed')


@needs_curl
@pytest.mark.parametrize('dashboard', ['airo', 'rsi', 'eeai'])
@pytest.mark.parametrize('code', [200, 301, 302, 303, 307, 308, 400, 401, 403, 404, 429, 500, 502, 503])
def test_public_url_health_depends_on_the_dashboard(site, tmp_path, dashboard, code):
    done, written = public_check(dashboard, f'{site}/{code}', tmp_path)
    healthy = code in (200, 301, 302, 303, 307, 308) or (dashboard == 'eeai' and code in (401, 403))
    assert (done.returncode == 0) is healthy, done.stdout
    assert written == f'Public URL answered HTTP {code}\n'
    assert ('::error::public URL check failed' in done.stdout) is not healthy
    assert '127.0.0.1' not in done.stdout + done.stderr


@needs_curl
@pytest.mark.parametrize('dashboard', ['airo', 'rsi'])
@pytest.mark.parametrize('code', [401, 403])
def test_a_public_dashboard_answering_401_or_403_is_a_failed_deploy(site, tmp_path, dashboard, code):
    done, _ = public_check(dashboard, f'{site}/{code}', tmp_path)
    assert done.returncode == 1
    assert f'::error::public URL check failed (HTTP {code})' in done.stdout


@needs_curl
def test_public_url_unreachable_unset_or_unknown_dashboard(tmp_path):
    with socket.socket() as closed:
        closed.bind(('127.0.0.1', 0))
        done, written = public_check('eeai', f'http://127.0.0.1:{closed.getsockname()[1]}/', tmp_path)
    assert done.returncode == 1 and written == 'Public URL answered HTTP none (curl exit 7: could not connect)\n'
    done, written = public_check('airo', '', tmp_path)
    assert done.returncode == 0 and '::warning::DASHBOARD_PUBLIC_URL_airo is not set' in done.stdout
    assert written == 'Public URL: not configured (check skipped)\n'
    for dashboard in ('', 'all', 'eeai2'):
        done, _ = public_check(dashboard, 'http://127.0.0.1:1/', tmp_path)
        assert done.returncode == 64


@pytest.mark.parametrize('name', ['dashboard-deploy.yml', 'dashboard-rollback.yml'])
def test_deploy_and_rollback_use_the_per_dashboard_public_check(name):
    text = (WORKFLOWS / name).read_text()
    assert text.count('run: packages/ops/public_url_check.sh public.md\n') == 1
    # No inline copy of the status list that could drift back to accepting 403 for every dashboard.
    assert 'http_code' not in text and '|401' not in text and '|403' not in text
    job = text[text.index('environment: production'):]
    assert "DASHBOARD: ${{ inputs.dashboard }}" in job
    assert "PUBLIC_URL: ${{ vars[format('DASHBOARD_PUBLIC_URL_{0}', inputs.dashboard)] }}" in job
