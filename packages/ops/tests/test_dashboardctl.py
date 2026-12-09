"""Regression tests for dashboardctl tick-all config discovery."""
import json
import os
from pathlib import Path
import subprocess
import sys

OPS = Path(__file__).resolve().parents[1]
DASHBOARDCTL = OPS / 'dashboardctl'
SECRETS_SYNC_EXAMPLE = json.loads((OPS / 'examples/secrets-sync.json.example').read_text())


def make_fake_release(tmp_path):
    """Create a minimal bootstrap_code tree whose code/production.py records calls."""
    bootstrap = tmp_path / 'bootstrap'
    launcher = bootstrap / 'code/production.py'
    launcher.parent.mkdir(parents=True)
    log_path = tmp_path / 'ticks.log'
    launcher.write_text(
        'import json, os, sys\n'
        'from pathlib import Path\n'
        'config = Path(sys.argv[sys.argv.index("--config") + 1])\n'
        'with open(os.environ["TICK_LOG"], "a") as fh:\n'
        '    fh.write(json.dumps({"stem": config.stem, "args": sys.argv[1:]}) + "\\n")\n'
    )
    return bootstrap, log_path


def run_tick_all(config_dir, log_path):
    env = dict(os.environ, DASHBOARD_CONFIG_DIR=str(config_dir), TICK_LOG=str(log_path))
    return subprocess.run(
        [sys.executable, str(DASHBOARDCTL), 'tick-all'],
        env=env, capture_output=True, text=True, timeout=15,
    )


def ticked_stems(log_path):
    if not log_path.exists():
        return []
    return sorted(json.loads(line)['stem'] for line in log_path.read_text().splitlines() if line.strip())


def write_dashboard_config(config_dir, name, tmp_path, bootstrap, *, include_dashboard=True):
    payload = {'root': str(tmp_path / name), 'bootstrap_code': str(bootstrap)}
    if include_dashboard:
        payload['dashboard'] = name
    (config_dir / f'{name}.json').write_text(json.dumps(payload))


def test_tick_all_ignores_secrets_sync_and_auxiliary_json_configs(tmp_path):
    bootstrap, log_path = make_fake_release(tmp_path)
    config_dir = tmp_path / 'etc'
    config_dir.mkdir()

    # Genuine dashboard configs: legacy airo.json (no explicit "dashboard"), plus eeai & rsi.
    write_dashboard_config(config_dir, 'airo', tmp_path, bootstrap, include_dashboard=False)
    write_dashboard_config(config_dir, 'eeai', tmp_path, bootstrap)
    write_dashboard_config(config_dir, 'rsi', tmp_path, bootstrap)

    # Non-dashboard JSON files that may coexist in /etc/fri-dashboards/.
    (config_dir / 'secrets-sync.json').write_text(json.dumps(SECRETS_SYNC_EXAMPLE))
    (config_dir / 'cf-access.json').write_text(json.dumps({
        'CF-Access-Client-Id': 'service-id.access',
        'CF-Access-Client-Secret': 'service-secret',
    }))
    (config_dir / 'backup.json').write_text(json.dumps({'root': '/var/backups'}))
    (config_dir / 'list.json').write_text(json.dumps(['not', 'a', 'dict']))
    (config_dir / 'nested.json').mkdir()

    result = run_tick_all(config_dir, log_path)
    assert result.returncode == 0, result.stderr
    assert ticked_stems(log_path) == ['airo', 'eeai', 'rsi']


def test_tick_all_supports_explicit_airo_and_future_dashboards(tmp_path):
    bootstrap, log_path = make_fake_release(tmp_path)
    config_dir = tmp_path / 'etc'
    config_dir.mkdir()

    write_dashboard_config(config_dir, 'airo', tmp_path, bootstrap, include_dashboard=True)
    write_dashboard_config(config_dir, 'fourth', tmp_path, bootstrap, include_dashboard=True)
    (config_dir / 'secrets-sync.json').write_text(json.dumps(SECRETS_SYNC_EXAMPLE))

    result = run_tick_all(config_dir, log_path)
    assert result.returncode == 0, result.stderr
    assert ticked_stems(log_path) == ['airo', 'fourth']


def test_tick_all_still_fails_on_corrupted_or_misconfigured_dashboard(tmp_path):
    bootstrap, log_path = make_fake_release(tmp_path)
    config_dir = tmp_path / 'etc'
    config_dir.mkdir()

    write_dashboard_config(config_dir, 'airo', tmp_path, bootstrap, include_dashboard=False)
    (config_dir / 'secrets-sync.json').write_text(json.dumps(SECRETS_SYNC_EXAMPLE))

    # 1. Corrupted JSON in a dashboard config must still fail tick-all.
    (config_dir / 'eeai.json').write_text('{invalid')
    result = run_tick_all(config_dir, log_path)
    assert result.returncode != 0
    assert 'Failed dashboard ticks: eeai' in result.stderr
    assert 'secrets-sync' not in result.stderr

    # 2. Dashboard name mismatch in a dashboard config must still fail tick-all.
    (config_dir / 'eeai.json').write_text(json.dumps({
        'dashboard': 'rsi', 'root': str(tmp_path / 'eeai'), 'bootstrap_code': str(bootstrap),
    }))
    result = run_tick_all(config_dir, log_path)
    assert result.returncode != 0
    assert 'Failed dashboard ticks: eeai' in result.stderr

    # 3. Dashboard config missing "root" must still fail tick-all.
    (config_dir / 'eeai.json').write_text(json.dumps({'dashboard': 'eeai'}))
    result = run_tick_all(config_dir, log_path)
    assert result.returncode != 0
    assert 'Failed dashboard ticks: eeai' in result.stderr


def test_tick_all_exits_when_only_auxiliary_configs_exist(tmp_path):
    _, log_path = make_fake_release(tmp_path)
    config_dir = tmp_path / 'etc'
    config_dir.mkdir()
    (config_dir / 'secrets-sync.json').write_text(json.dumps(SECRETS_SYNC_EXAMPLE))

    result = run_tick_all(config_dir, log_path)
    assert result.returncode != 0
    assert f'No dashboard installations under {config_dir}' in result.stderr
    assert ticked_stems(log_path) == []
