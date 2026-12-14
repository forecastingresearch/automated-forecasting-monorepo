"""Tests for read-only, public-safe forecast-prod service health checks."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import threading
import urllib.error

import pytest

OPS_DIR = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('service_health', OPS_DIR / 'service_health.py')
sh = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sh)

NOW = datetime(2026, 12, 14, 19, 30, 0, tzinfo=timezone.utc)


def _fake_systemctl(responses: dict[str, tuple[int, str]]):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert not kwargs.get('shell')
        assert kwargs.get('stdin') == subprocess.DEVNULL
        assert kwargs.get('stderr') == subprocess.DEVNULL
        unit = argv[-1]
        rc, stdout = responses.get(
            unit,
            (0, 'LoadState=not-found\nActiveState=inactive\nSubState=dead\nNRestarts=0\n'),
        )
        return subprocess.CompletedProcess(argv, rc, stdout, '')

    return run, calls


def _create_queue_db(path: Path, *, jobs: list[dict] | None = None, approvals: list[dict] | None = None) -> None:
    conn = sqlite3.connect(path)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute(
        """
        CREATE TABLE jobs (
            job_id TEXT PRIMARY KEY,
            caller_id TEXT NOT NULL,
            title TEXT NOT NULL,
            spec_json TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            worker_pid INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE job_approvals (
            job_id TEXT PRIMARY KEY,
            decided_at REAL
        )
        """
    )
    for row in jobs or []:
        conn.execute(
            """
            INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at, started_at, finished_at, worker_pid)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row.get('job_id', 'job-secret-123'),
                row.get('caller_id', 'researcher@example.invalid'),
                row.get('title', 'Confidential prompt title sk-secret-token'),
                row.get('spec_json', '{"prompt": "top-secret-prompt-text"}'),
                row['status'],
                row['created_at'],
                row.get('started_at'),
                row.get('finished_at'),
                row.get('worker_pid'),
            ),
        )
    for app in approvals or []:
        conn.execute(
            'INSERT INTO job_approvals (job_id, decided_at) VALUES (?, ?)',
            (app['job_id'], app.get('decided_at')),
        )
    conn.commit()
    conn.close()


def test_check_units_all_healthy():
    active = (0, 'LoadState=loaded\nActiveState=active\nSubState=running\nNRestarts=0\n')
    run, calls = _fake_systemctl({
        'fri-forecastd.service': active,
        'fri-forecast-worker.service': (0, 'LoadState=loaded\nActiveState=active\nSubState=running\nNRestarts=2\n'),
        'cloudflared-forecastd.service': active,
    })
    units = sh.check_units(run=run)
    assert set(units) == {'fri-forecastd', 'fri-forecast-worker', 'cloudflared'}
    assert all(u['ok'] is True for u in units.values())
    assert units['fri-forecast-worker']['restarts'] == 2
    assert units['cloudflared']['unit'] == 'cloudflared-forecastd.service'
    # Should not probe fallback cloudflared.service when cloudflared-forecastd.service is loaded.
    assert not any(c[-1] == 'cloudflared.service' for c in calls)


def test_check_units_falls_back_to_generic_cloudflared_service():
    active = (0, 'LoadState=loaded\nActiveState=active\nSubState=running\nNRestarts=0\n')
    run, _ = _fake_systemctl({
        'fri-forecastd.service': active,
        'fri-forecast-worker.service': active,
        'cloudflared-forecastd.service': (0, 'LoadState=not-found\nActiveState=inactive\nSubState=dead\nNRestarts=0\n'),
        'cloudflared.service': active,
    })
    units = sh.check_units(run=run)
    assert units['cloudflared']['ok'] is True
    assert units['cloudflared']['unit'] == 'cloudflared.service'


def test_check_units_detects_down_failed_and_missing_systemctl():
    run, _ = _fake_systemctl({
        'fri-forecastd.service': (0, 'LoadState=loaded\nActiveState=failed\nSubState=failed\nNRestarts=5\n'),
        'fri-forecast-worker.service': (0, 'LoadState=loaded\nActiveState=inactive\nSubState=dead\nNRestarts=0\n'),
        'cloudflared-forecastd.service': (0, 'LoadState=not-found\nActiveState=inactive\nSubState=dead\nNRestarts=0\n'),
        'cloudflared.service': (0, 'LoadState=not-found\nActiveState=inactive\nSubState=dead\nNRestarts=0\n'),
    })
    units = sh.check_units(run=run)
    assert units['fri-forecastd']['ok'] is False and units['fri-forecastd']['active_state'] == 'failed'
    assert units['fri-forecast-worker']['ok'] is False and units['fri-forecast-worker']['active_state'] == 'inactive'
    assert units['cloudflared']['ok'] is False and units['cloudflared']['unit'] == 'cloudflared-forecastd.service'

    def boom(*args, **kwargs):
        raise FileNotFoundError('/usr/bin/systemctl not found')

    broken = sh.check_units(run=boom)
    assert all(u['ok'] is False and u['active_state'] == 'unknown' for u in broken.values())


def test_check_units_sanitizes_unexpected_systemctl_values():
    run, _ = _fake_systemctl({
        'fri-forecastd.service': (0, 'LoadState=/srv/secret\nActiveState=alice@host\nSubState=BAD STATE\nNRestarts=nope\n'),
        'fri-forecast-worker.service': (0, 'LoadState=loaded\nActiveState=active\nSubState=running\nNRestarts=0\n'),
        'cloudflared-forecastd.service': (0, 'LoadState=loaded\nActiveState=active\nSubState=running\nNRestarts=0\n'),
    })
    units = sh.check_units(run=run)
    raw = json.dumps(units)
    assert '/srv/secret' not in raw and 'alice@host' not in raw and 'BAD STATE' not in raw
    assert units['fri-forecastd'] == {
        'unit': 'fri-forecastd.service',
        'load_state': 'unknown',
        'active_state': 'unknown',
        'sub_state': 'unknown',
        'restarts': None,
        'ok': False,
    }


def test_check_health_endpoint_responses_and_failures():
    # Production loopback: 401 missing_token -> healthy
    res = sh.check_health_endpoint(
        http_probe=lambda h, p, path, t: (401, json.dumps({'error': 'missing_token', 'message': 'secret'}).encode())
    )
    assert res == {'ok': True, 'http_status': 401, 'reason': 'auth_required'}

    # 200 ok from fri-forecastd -> healthy
    res = sh.check_health_endpoint(
        http_probe=lambda h, p, path, t: (200, json.dumps({'service': 'fri-forecastd', 'status': 'ok'}).encode())
    )
    assert res == {'ok': True, 'http_status': 200, 'reason': 'ok'}

    # 200 degraded -> unhealthy
    res = sh.check_health_endpoint(
        http_probe=lambda h, p, path, t: (200, json.dumps({'service': 'fri-forecastd', 'status': 'degraded'}).encode())
    )
    assert res == {'ok': False, 'http_status': 200, 'reason': 'degraded'}

    # 401 from unknown service -> unhealthy
    res = sh.check_health_endpoint(http_probe=lambda h, p, path, t: (401, b'<html>nginx</html>'))
    assert res == {'ok': False, 'http_status': 401, 'reason': 'unexpected_response'}

    # 403 access_not_configured -> unhealthy
    res = sh.check_health_endpoint(
        http_probe=lambda h, p, path, t: (403, json.dumps({'error': 'access_not_configured'}).encode())
    )
    assert res == {'ok': False, 'http_status': 403, 'reason': 'access_not_configured'}

    # 500 -> unhealthy
    res = sh.check_health_endpoint(http_probe=lambda h, p, path, t: (500, b'Traceback: /srv/private'))
    assert res == {'ok': False, 'http_status': 500, 'reason': 'unexpected_status'}
    assert '/srv/private' not in json.dumps(res)

    # Timeout -> unhealthy
    def raise_timeout(h, p, path, t):
        raise urllib.error.URLError(TimeoutError('timed out'))

    assert sh.check_health_endpoint(http_probe=raise_timeout) == {
        'ok': False, 'http_status': None, 'reason': 'timeout',
    }

    # Connection error -> unhealthy
    def raise_conn(h, p, path, t):
        raise urllib.error.URLError('Connection refused to internal-host')

    res = sh.check_health_endpoint(http_probe=raise_conn)
    assert res == {'ok': False, 'http_status': None, 'reason': 'connection_failed'}
    assert 'internal-host' not in json.dumps(res)

    # Non-loopback host is coerced to 127.0.0.1
    seen = []

    def capture(h, p, path, t):
        seen.append((h, p, path))
        return 401, b'{"error": "missing_token"}'

    sh.check_health_endpoint(host='evil.example.com', port=9999, http_probe=capture)
    assert seen == [('127.0.0.1', 9999, '/v1/health')]


def test_check_health_endpoint_live_loopback_http():
    state = {'code': 401, 'body': b'{"error": "missing_token"}'}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(state['code'])
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(state['body'])

        def log_message(self, *args):
            pass

    server = HTTPServer(('127.0.0.1', 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert sh.check_health_endpoint(host='127.0.0.1', port=port) == {
            'ok': True, 'http_status': 401, 'reason': 'auth_required',
        }
        state['code'] = 503
        state['body'] = b'{"error": "down"}'
        assert sh.check_health_endpoint(host='127.0.0.1', port=port) == {
            'ok': False, 'http_status': 503, 'reason': 'unexpected_status',
        }
    finally:
        server.shutdown()
        server.server_close()

    # Closed port reports connection_failed
    assert sh.check_health_endpoint(host='127.0.0.1', port=port) == {
        'ok': False, 'http_status': None, 'reason': 'connection_failed',
    }


def test_check_queue_healthy_and_public_safe(tmp_path):
    db = tmp_path / 'queue.db'
    _create_queue_db(
        db,
        jobs=[
            {
                'job_id': 'job-aaa-secret',
                'caller_id': 'alice@example.invalid',
                'title': 'Sensitive prompt',
                'status': 'running',
                'created_at': (NOW - timedelta(minutes=20)).isoformat(),
                'started_at': (NOW - timedelta(minutes=15)).isoformat(),
                'worker_pid': 4242,
            },
            {
                'job_id': 'job-bbb-secret',
                'caller_id': 'bob@example.invalid',
                'title': 'Another sensitive prompt',
                'status': 'queued',
                'created_at': (NOW - timedelta(hours=2)).isoformat(),  # OK because running == 1
            },
            {
                'job_id': 'job-ccc-secret',
                'status': 'pending_approval',
                'created_at': (NOW - timedelta(minutes=5)).isoformat(),
            },
        ],
    )
    res = sh.check_queue(db, now=NOW, pid_alive=lambda pid: pid == 4242)
    assert res == {
        'ok': True,
        'integrity_ok': True,
        'reason': 'ok',
        'queued': 1,
        'running': 1,
        'pending_approval': 1,
        'stalled_queued': 0,
        'stalled_running': 0,
        'dead_worker_running': 0,
    }
    raw = json.dumps(res)
    for sensitive in ('job-aaa', 'alice@', 'bob@', 'Sensitive', 'top-secret', str(tmp_path)):
        assert sensitive not in raw


def test_check_queue_detects_missing_corrupt_and_schema_errors(tmp_path):
    missing = tmp_path / 'does-not-exist.db'
    res = sh.check_queue(missing, now=NOW)
    assert res['ok'] is False and res['reason'] == 'missing_db'
    assert not missing.exists()  # strictly read-only

    corrupt = tmp_path / 'corrupt.db'
    corrupt.write_bytes(b'not a valid sqlite database at all' * 50)
    res = sh.check_queue(corrupt, now=NOW)
    assert res['ok'] is False and res['integrity_ok'] is False and res['reason'] == 'db_corrupt'
    assert str(tmp_path) not in json.dumps(res)

    empty = tmp_path / 'empty.db'
    conn = sqlite3.connect(empty)
    conn.execute('CREATE TABLE other (x INT)')
    conn.commit()
    conn.close()
    res = sh.check_queue(empty, now=NOW)
    assert res['ok'] is False and res['reason'] == 'schema_error'


def test_check_queue_detects_dead_worker_and_stalled_jobs(tmp_path):
    # Dead worker running job past grace period
    db1 = tmp_path / 'dead_worker.db'
    _create_queue_db(
        db1,
        jobs=[{
            'status': 'running',
            'created_at': (NOW - timedelta(minutes=10)).isoformat(),
            'started_at': (NOW - timedelta(minutes=5)).isoformat(),
            'worker_pid': 999999,
        }],
    )
    res = sh.check_queue(db1, now=NOW, pid_alive=lambda pid: False)
    assert res['ok'] is False and res['reason'] == 'dead_worker_running' and res['dead_worker_running'] == 1

    # Within 60s grace period does NOT false-alert
    db_grace = tmp_path / 'grace.db'
    _create_queue_db(
        db_grace,
        jobs=[{
            'status': 'running',
            'created_at': (NOW - timedelta(seconds=30)).isoformat(),
            'started_at': (NOW - timedelta(seconds=20)).isoformat(),
            'worker_pid': None,
        }],
    )
    res_grace = sh.check_queue(db_grace, now=NOW, pid_alive=lambda pid: False)
    assert res_grace['ok'] is True

    # Stalled queued job while idle (running == 0, waiting >= 30m)
    db2 = tmp_path / 'stalled_queued.db'
    _create_queue_db(
        db2,
        jobs=[{
            'job_id': 'q1',
            'status': 'queued',
            'created_at': (NOW - timedelta(minutes=45)).isoformat(),
        }],
    )
    res2 = sh.check_queue(db2, now=NOW)
    assert res2['ok'] is False and res2['reason'] == 'stalled_queued' and res2['stalled_queued'] == 1

    # Recently approved job (created 2h ago, approved 5m ago) is NOT stalled
    db_approved = tmp_path / 'approved.db'
    _create_queue_db(
        db_approved,
        jobs=[{
            'job_id': 'q-app',
            'status': 'queued',
            'created_at': (NOW - timedelta(hours=2)).isoformat(),
        }],
        approvals=[{
            'job_id': 'q-app',
            'decided_at': (NOW - timedelta(minutes=5)).timestamp(),
        }],
    )
    assert sh.check_queue(db_approved, now=NOW)['ok'] is True

    # Stalled running job (>12h old even with alive PID)
    db3 = tmp_path / 'stalled_running.db'
    _create_queue_db(
        db3,
        jobs=[{
            'status': 'running',
            'created_at': (NOW - timedelta(hours=13)).isoformat(),
            'started_at': (NOW - timedelta(hours=13)).isoformat(),
            'worker_pid': 1234,
        }],
    )
    res3 = sh.check_queue(db3, now=NOW, pid_alive=lambda pid: pid == 1234)
    assert res3['ok'] is False and res3['reason'] == 'stalled_running' and res3['stalled_running'] == 1


def test_collect_service_health_end_to_end_and_config_errors(tmp_path):
    assert sh.collect_service_health(config_path=tmp_path / 'nope.json') == {
        'ok': False, 'config_error': 'missing_config',
    }
    bad_json = tmp_path / 'bad.json'
    bad_json.write_text('{broken', encoding='utf-8')
    assert sh.collect_service_health(config_path=bad_json) == {
        'ok': False, 'config_error': 'invalid_config',
    }

    db = tmp_path / 'queue.db'
    _create_queue_db(db)
    cfg = tmp_path / 'service.json'
    cfg.write_text(json.dumps({
        'host': '127.0.0.1',
        'port': 8787,
        'jobs_dir': str(tmp_path),
        'db': str(db),
    }), encoding='utf-8')
    active = (0, 'LoadState=loaded\nActiveState=active\nSubState=running\nNRestarts=0\n')
    run, _ = _fake_systemctl({
        'fri-forecastd.service': active,
        'fri-forecast-worker.service': active,
        'cloudflared-forecastd.service': active,
    })
    ok_res = sh.collect_service_health(
        config_path=cfg,
        now=NOW,
        run=run,
        http_probe=lambda h, p, path, t: (401, b'{"error": "missing_token"}'),
    )
    assert ok_res['ok'] is True
    assert str(tmp_path) not in json.dumps(ok_res)


def test_production_runtime_status_attaches_forecast_service(tmp_path, capsys, monkeypatch):
    prod_spec = importlib.util.spec_from_file_location('production', OPS_DIR / 'production.py')
    prod = importlib.util.module_from_spec(prod_spec)
    prod_spec.loader.exec_module(prod)

    root = tmp_path / 'airo'
    (root / 'runs').mkdir(parents=True)
    cfg_file = tmp_path / 'service.json'
    cfg_file.write_text('{}', encoding='utf-8')

    fake_health = {
        'ok': True,
        'units': {
            'fri-forecastd': {'unit': 'fri-forecastd.service', 'load_state': 'loaded', 'active_state': 'active', 'sub_state': 'running', 'restarts': 0, 'ok': True},
            'fri-forecast-worker': {'unit': 'fri-forecast-worker.service', 'load_state': 'loaded', 'active_state': 'active', 'sub_state': 'running', 'restarts': 0, 'ok': True},
            'cloudflared': {'unit': 'cloudflared-forecastd.service', 'load_state': 'loaded', 'active_state': 'active', 'sub_state': 'running', 'restarts': 0, 'ok': True},
        },
        'health_endpoint': {'ok': True, 'http_status': 401, 'reason': 'auth_required'},
        'queue': {'ok': True, 'integrity_ok': True, 'reason': 'ok', 'queued': 0, 'running': 0, 'pending_approval': 0, 'stalled_queued': 0, 'stalled_running': 0, 'dead_worker_running': 0},
    }
    monkeypatch.setattr(prod.service_health, 'collect_service_health', lambda **kw: fake_health)

    rt = prod.Runtime({
        'dashboard': 'airo',
        'root': str(root),
        'path': '/usr/bin',
        'socket': str(tmp_path / 'a.sock'),
        'forecast_service_config': str(cfg_file),
    }, read_only=True)
    rt.status()
    out = json.loads(capsys.readouterr().out)
    assert out['forecast_service'] == fake_health

    # An unexpected error in service health never breaks dashboard status output.
    def explode(**kw):
        raise RuntimeError('/srv/private/secret crash')

    monkeypatch.setattr(prod.service_health, 'collect_service_health', explode)
    rt.status()
    out2 = json.loads(capsys.readouterr().out)
    assert out2['forecast_service'] == {'ok': False, 'config_error': 'check_failed'}
    assert '/srv/private/secret' not in json.dumps(out2)
