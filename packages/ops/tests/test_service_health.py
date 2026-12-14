"""Tests for read-only, public-safe forecast-prod service health checks."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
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
        'fri-forecastd.service': (
            0,
            'LoadState=/srv/secret\nActiveState=alice@host\nSubState=secret-token-abc123\nNRestarts=' + '9' * 5000 + '\n',
        ),
        'fri-forecast-worker.service': (
            0,
            'LoadState=loaded\nActiveState=active\nSubState=exited\nNRestarts=999999999\n',
        ),
        'cloudflared-forecastd.service': (
            0,
            'LoadState=loaded\nActiveState=active\nSubState=running\nNRestarts=٣\n',
        ),
    })
    units = sh.check_units(run=run)
    raw = json.dumps(units)
    for leaked in ('/srv/secret', 'alice@host', 'secret-token-abc123', '999999999', '٣'):
        assert leaked not in raw
    assert units['fri-forecastd'] == {
        'unit': 'fri-forecastd.service',
        'load_state': 'unknown',
        'active_state': 'unknown',
        'sub_state': 'unknown',
        'restarts': None,
        'ok': False,
    }
    # Long-lived service must be sub_state == 'running'; active/exited cannot report healthy.
    assert units['fri-forecast-worker']['ok'] is False
    assert units['fri-forecast-worker']['active_state'] == 'active'
    assert units['fri-forecast-worker']['sub_state'] == 'exited'
    assert units['fri-forecast-worker']['restarts'] is None
    # Non-ASCII digit restart counter is rejected cleanly while valid running unit stays healthy.
    assert units['cloudflared']['ok'] is True
    assert units['cloudflared']['restarts'] is None


def test_check_units_preserves_not_found_on_nonzero_exit_and_fails_on_transport_error():
    active = (0, 'LoadState=loaded\nActiveState=active\nSubState=running\nNRestarts=0\n')
    # Case 1: primary tunnel unit exits nonzero WITH LoadState=not-found -> fallback succeeds.
    run_fb, _ = _fake_systemctl({
        'fri-forecastd.service': active,
        'fri-forecast-worker.service': active,
        'cloudflared-forecastd.service': (4, 'LoadState=not-found\nActiveState=inactive\nSubState=dead\n'),
        'cloudflared.service': active,
    })
    units_fb = sh.check_units(run=run_fb)
    assert units_fb['cloudflared']['ok'] is True
    assert units_fb['cloudflared']['unit'] == 'cloudflared.service'

    # Case 2: both tunnel units exit nonzero with LoadState=not-found -> preserves not-found, unhealthy.
    run_nf, _ = _fake_systemctl({
        'fri-forecastd.service': active,
        'fri-forecast-worker.service': active,
        'cloudflared-forecastd.service': (4, 'LoadState=not-found\n'),
        'cloudflared.service': (4, 'LoadState=not-found\n'),
    })
    units_nf = sh.check_units(run=run_nf)
    assert units_nf['cloudflared']['ok'] is False
    assert units_nf['cloudflared']['load_state'] == 'not-found'

    # Case 3: real systemctl transport failure (nonzero exit without LoadState=not-found) -> unknown, unhealthy.
    run_err, _ = _fake_systemctl({
        'fri-forecastd.service': (1, ''),
        'fri-forecast-worker.service': (1, 'LoadState=loaded\nActiveState=active\nSubState=running\n'),
        'cloudflared-forecastd.service': active,
    })
    units_err = sh.check_units(run=run_err)
    assert units_err['fri-forecastd']['ok'] is False and units_err['fri-forecastd']['load_state'] == 'unknown'
    assert units_err['fri-forecast-worker']['ok'] is False and units_err['fri-forecast-worker']['load_state'] == 'unknown'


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

    # Non-loopback and hostname values coerce to literal 127.0.0.1; literal ::1 is preserved.
    seen = []

    def capture(h, p, path, t):
        seen.append((h, p, path))
        return 401, b'{"error": "missing_token"}'

    sh.check_health_endpoint(host='evil.example.com', port=9999, http_probe=capture)
    sh.check_health_endpoint(host='localhost', port=9999, http_probe=capture)
    sh.check_health_endpoint(host='::1', port=9999, http_probe=capture)
    assert seen == [
        ('127.0.0.1', 9999, '/v1/health'),
        ('127.0.0.1', 9999, '/v1/health'),
        ('::1', 9999, '/v1/health'),
    ]


def test_check_health_endpoint_rejects_redirects_without_second_request():
    seen_paths = []

    class RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen_paths.append(self.path)
            if self.path == '/v1/health':
                self.send_response(302)
                self.send_header('Location', '/ok')
                self.end_headers()
            else:
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"service": "fri-forecastd", "status": "ok"}')

        def log_message(self, *args):
            pass

    server = HTTPServer(('127.0.0.1', 0), RedirectHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        res = sh.check_health_endpoint(host='127.0.0.1', port=port)
        assert res == {'ok': False, 'http_status': 302, 'reason': 'unexpected_status'}
        assert seen_paths == ['/v1/health']
    finally:
        server.shutdown()
        server.server_close()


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


def test_check_queue_does_not_create_wal_sidecars_in_writable_dir(tmp_path):
    db_dir = tmp_path / 'live_queue'
    db_dir.mkdir()
    db = db_dir / 'queue.db'
    _create_queue_db(
        db,
        jobs=[{
            'job_id': 'j1',
            'status': 'queued',
            'created_at': (NOW - timedelta(minutes=5)).isoformat(),
        }],
    )
    # Writer is closed; confirm only queue.db exists in writable dir.
    assert sorted(p.name for p in db_dir.iterdir()) == ['queue.db']

    res = sh.check_queue(db, now=NOW)
    assert res['ok'] is True and res['integrity_ok'] is True and res['queued'] == 1
    # Strict no-write guarantee: neither -wal nor -shm was created.
    assert sorted(p.name for p in db_dir.iterdir()) == ['queue.db']


def test_check_queue_detects_locked_wal_database(tmp_path):
    db = tmp_path / 'locked.db'
    _create_queue_db(db)
    writer = sqlite3.connect(db, isolation_level=None)
    try:
        writer.execute('PRAGMA locking_mode=EXCLUSIVE')
        writer.execute('BEGIN EXCLUSIVE')
        writer.execute(
            """
            INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at)
            VALUES ('j-lock', 'alice@example.invalid', 't', '{}', 'queued', ?)
            """,
            (NOW.isoformat(),),
        )
        res = sh.check_queue(db, now=NOW, sqlite_timeout=0.05)
        assert res['ok'] is False and res['integrity_ok'] is False and res['reason'] == 'db_locked'
    finally:
        try:
            writer.execute('ROLLBACK')
        except Exception:
            pass
        writer.close()


def test_check_queue_pins_counts_and_stall_checks_in_single_wal_snapshot(tmp_path):
    db = tmp_path / 'snapshot.db'
    _create_queue_db(
        db,
        jobs=[{
            'job_id': 'j-snap',
            'status': 'queued',
            'created_at': (NOW - timedelta(minutes=45)).isoformat(),
        }],
    )
    writer = sqlite3.connect(db)
    # Keep a live WAL writer open so sidecars exist and live mode=ro path is exercised.
    writer.execute("UPDATE jobs SET title = 'updated' WHERE job_id = 'j-snap'")
    writer.commit()

    transitioned = []

    def commit_transition_mid_check():
        writer.execute(
            "UPDATE jobs SET status = 'running', started_at = ?, worker_pid = 4242 WHERE job_id = 'j-snap'",
            (NOW.isoformat(),),
        )
        writer.commit()
        transitioned.append(True)

    try:
        # Must see the consistent pre-transition snapshot across BOTH counts and stall queries.
        res1 = sh.check_queue(
            db,
            now=NOW,
            pid_alive=lambda pid: pid == 4242,
            _after_counts_hook=commit_transition_mid_check,
        )
        assert transitioned == [True]
        assert res1['queued'] == 1 and res1['running'] == 0
        assert res1['stalled_queued'] == 1 and res1['ok'] is False and res1['reason'] == 'stalled_queued'

        # Next check after transaction closes sees the newly committed live state.
        res2 = sh.check_queue(db, now=NOW, pid_alive=lambda pid: pid == 4242)
        assert res2['queued'] == 0 and res2['running'] == 1
        assert res2['stalled_queued'] == 0 and res2['ok'] is True and res2['reason'] == 'ok'
    finally:
        writer.close()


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


def test_production_runtime_status_missing_default_config_permission_error_and_opt_out(tmp_path, capsys, monkeypatch):
    prod_spec = importlib.util.spec_from_file_location('production', OPS_DIR / 'production.py')
    prod = importlib.util.module_from_spec(prod_spec)
    prod_spec.loader.exec_module(prod)

    root = tmp_path / 'airo'
    (root / 'runs').mkdir(parents=True)
    monkeypatch.delenv('FRI_FORECAST_SERVICE_CONFIG', raising=False)

    # 1. Missing default config on AIRO must NOT silently disappear -> returns sanitized missing_config.
    missing_default = tmp_path / 'does-not-exist' / 'service.json'
    monkeypatch.setattr(prod.service_health, 'DEFAULT_SERVICE_CONFIG', missing_default)
    rt_default = prod.Runtime({
        'dashboard': 'airo',
        'root': str(root),
        'path': '/usr/bin',
        'socket': str(tmp_path / 'a.sock'),
    }, read_only=True)
    rt_default.status()
    out_missing = json.loads(capsys.readouterr().out)
    assert out_missing['forecast_service'] == {'ok': False, 'config_error': 'missing_config'}
    assert str(tmp_path) not in json.dumps(out_missing)

    # 2. PermissionError during config existence check is caught and never fails AIRO status.
    real_is_file = Path.is_file

    def deny_default(self):
        if self == missing_default:
            raise PermissionError('/etc/fri-forecaster/service.json permission denied')
        return real_is_file(self)

    monkeypatch.setattr(Path, 'is_file', deny_default)
    rt_default.status()
    out_perm = json.loads(capsys.readouterr().out)
    assert out_perm['forecast_service'] == {'ok': False, 'config_error': 'unreadable_config'}
    assert '/etc/fri-forecaster' not in json.dumps(out_perm)
    monkeypatch.setattr(Path, 'is_file', real_is_file)

    # 3. Explicit opt-out via runtime config (`forecast_service_config: false`) omits forecast_service.
    rt_opt_out = prod.Runtime({
        'dashboard': 'airo',
        'root': str(root),
        'path': '/usr/bin',
        'socket': str(tmp_path / 'a.sock'),
        'forecast_service_config': False,
    }, read_only=True)
    rt_opt_out.status()
    out_opt = json.loads(capsys.readouterr().out)
    assert 'forecast_service' not in out_opt

    # 4. Explicit opt-out via env var (`FRI_FORECAST_SERVICE_CONFIG=disabled`) omits forecast_service.
    monkeypatch.setenv('FRI_FORECAST_SERVICE_CONFIG', 'disabled')
    rt_default.status()
    out_env_opt = json.loads(capsys.readouterr().out)
    assert 'forecast_service' not in out_env_opt


def _dir_fingerprint_via_subprocess(directory: Path) -> dict[str, dict]:
    """Capture exact entries, sizes, mtime_ns, and sha256/bytes from a separate process.

    Running file reads in a child process ensures inspecting live DB/`-shm`
    files during tests never releases POSIX `fcntl` locks held by the test process.
    """
    code = """
import base64, hashlib, json, os, sys
d = sys.argv[1]
out = {}
for name in sorted(os.listdir(d)):
    p = os.path.join(d, name)
    st = os.stat(p)
    with open(p, 'rb') as f:
        data = f.read()
    out[name] = {
        'size': st.st_size,
        'mtime_ns': st.st_mtime_ns,
        'sha256': hashlib.sha256(data).hexdigest(),
        'b64': base64.b64encode(data).decode('ascii'),
    }
print(json.dumps(out))
"""
    raw = subprocess.check_output([sys.executable, '-I', '-S', '-c', code, str(directory)], text=True)
    return json.loads(raw)


def _other_process_sqlite_probe(db_path: Path, mode: str) -> str:
    """Attempt a real read or write from a separate Python process."""
    code = """
import sqlite3, sys, urllib.parse
db_path, mode = sys.argv[1], sys.argv[2]
try:
    if mode == 'read':
        uri = f'file:{urllib.parse.quote(db_path, safe="/")}?mode=ro'
        conn = sqlite3.connect(uri, uri=True, timeout=0.05, isolation_level=None)
        conn.execute('BEGIN DEFERRED')
        conn.execute('SELECT COUNT(*) FROM jobs').fetchall()
        conn.execute('ROLLBACK')
        conn.close()
    elif mode == 'write':
        conn = sqlite3.connect(db_path, timeout=0.05, isolation_level=None)
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('ROLLBACK')
        conn.close()
    else:
        raise ValueError(mode)
    print('unlocked')
except sqlite3.OperationalError as exc:
    msg = str(exc).lower()
    print('locked' if ('locked' in msg or 'busy' in msg) else f'error:{exc}')
"""
    return subprocess.check_output(
        [sys.executable, '-I', '-c', code, str(db_path), mode],
        text=True,
    ).strip()


def test_check_queue_no_write_sidecar_disappearance_race(tmp_path):
    """Defect 1(i): last writer closing between check and open must never recreate -wal/-shm."""
    db_dir = tmp_path / 'race_dir'
    db_dir.mkdir()
    db = db_dir / 'queue.db'
    _create_queue_db(
        db,
        jobs=[{
            'job_id': 'j-init',
            'status': 'queued',
            'created_at': (NOW - timedelta(minutes=5)).isoformat(),
        }],
    )
    writer = sqlite3.connect(db)
    writer.execute(
        """
        INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at)
        VALUES ('j-race', 'alice@example.invalid', 't', '{}', 'pending_approval', ?)
        """,
        (NOW.isoformat(),),
    )
    writer.commit()
    assert sorted(p.name for p in db_dir.iterdir()) == ['queue.db', 'queue.db-shm', 'queue.db-wal']

    closed_fingerprint = {}

    def close_last_writer_before_snapshot():
        writer.close()
        assert sorted(p.name for p in db_dir.iterdir()) == ['queue.db']
        closed_fingerprint['after_close'] = _dir_fingerprint_via_subprocess(db_dir)

    res = sh.check_queue(db, now=NOW, _before_snapshot_hook=close_last_writer_before_snapshot)
    assert res['ok'] is True and res['integrity_ok'] is True
    assert res['queued'] == 1 and res['pending_approval'] == 1
    assert _dir_fingerprint_via_subprocess(db_dir) == closed_fingerprint['after_close']

    # Also exercise sidecar disappearance inside `_capture_queue_snapshot` between db open and sidecar open.
    db_dir2 = tmp_path / 'race_dir_inner'
    db_dir2.mkdir()
    db2 = db_dir2 / 'queue.db'
    _create_queue_db(
        db2,
        jobs=[{
            'job_id': 'j-inner',
            'status': 'queued',
            'created_at': (NOW - timedelta(minutes=2)).isoformat(),
        }],
    )
    writer2 = sqlite3.connect(db2)
    writer2.execute("UPDATE jobs SET status = 'pending_approval' WHERE job_id = 'j-inner'")
    writer2.commit()
    assert (db_dir2 / 'queue.db-wal').exists() and (db_dir2 / 'queue.db-shm').exists()

    snap_dst = tmp_path / 'snap_dst'
    snap_dst.mkdir()
    inner_after_close = {}

    def close_writer_mid_snapshot():
        if not inner_after_close:
            writer2.close()
            assert sorted(p.name for p in db_dir2.iterdir()) == ['queue.db']
            inner_after_close['state'] = _dir_fingerprint_via_subprocess(db_dir2)

    snap_res = sh._capture_queue_snapshot(
        db2, snap_dst, timeout=1.0, _before_sidecar_open_hook=close_writer_mid_snapshot,
    )
    assert snap_res == {'status': 'ok'}
    assert _dir_fingerprint_via_subprocess(db_dir2) == inner_after_close['state']


def test_check_queue_no_write_hot_wal_only_writable_and_readonly_dirs(tmp_path):
    """Defect 1(ii): hot WAL with only -wal (no -shm) never creates -shm or fails in ro dir."""
    src_dir = tmp_path / 'src'
    src_dir.mkdir()
    src_db = src_dir / 'queue.db'
    _create_queue_db(src_db, jobs=[])

    # Open a writer and commit a row strictly into -wal (without checkpointing into queue.db).
    writer = sqlite3.connect(src_db)
    writer.execute('PRAGMA wal_autocheckpoint = 0')
    writer.execute(
        """
        INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at)
        VALUES ('j-hot-wal', 'alice@example.invalid', 't', '{}', 'queued', ?)
        """,
        ((NOW - timedelta(minutes=5)).isoformat(),),
    )
    writer.commit()

    live_dir = tmp_path / 'hot_wal_only'
    live_dir.mkdir()
    live_db = live_dir / 'queue.db'
    shutil.copyfile(src_db, live_db)
    shutil.copyfile(Path(f'{src_db}-wal'), Path(f'{live_db}-wal'))
    writer.close()

    # Confirm the committed row lives only in -wal, not yet in queue.db itself.
    assert sorted(p.name for p in live_dir.iterdir()) == ['queue.db', 'queue.db-wal']
    assert Path(f'{live_db}-wal').stat().st_size > 0

    # Writable directory: must read committed WAL row and never create -shm or mutate bytes/mtimes.
    before_rw = _dir_fingerprint_via_subprocess(live_dir)
    res_rw = sh.check_queue(live_db, now=NOW)
    assert res_rw['ok'] is True and res_rw['integrity_ok'] is True and res_rw['queued'] == 1
    assert _dir_fingerprint_via_subprocess(live_dir) == before_rw

    # Read-only directory + read-only files: must succeed (no false db_error) and remain unchanged.
    os.chmod(live_db, 0o444)
    os.chmod(Path(f'{live_db}-wal'), 0o444)
    os.chmod(live_dir, 0o555)
    try:
        before_ro = _dir_fingerprint_via_subprocess(live_dir)
        res_ro = sh.check_queue(live_db, now=NOW)
        assert res_ro['ok'] is True and res_ro['integrity_ok'] is True and res_ro['queued'] == 1
        assert _dir_fingerprint_via_subprocess(live_dir) == before_ro
    finally:
        os.chmod(live_dir, 0o755)
        os.chmod(live_db, 0o644)
        os.chmod(Path(f'{live_db}-wal'), 0o644)


def test_check_queue_no_write_hot_wal_with_wal_and_shm(tmp_path):
    """Defect 1(iii): hot WAL with both -wal and -shm present never mutates a single byte of -shm."""
    live_dir = tmp_path / 'hot_wal_shm'
    live_dir.mkdir()
    db = live_dir / 'queue.db'
    _create_queue_db(db, jobs=[])

    writer = sqlite3.connect(db)
    try:
        writer.execute('PRAGMA wal_autocheckpoint = 0')
        writer.execute(
            """
            INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at)
            VALUES ('j-wal-shm', 'alice@example.invalid', 't', '{}', 'pending_approval', ?)
            """,
            ((NOW - timedelta(minutes=3)).isoformat(),),
        )
        writer.commit()
        assert sorted(p.name for p in live_dir.iterdir()) == ['queue.db', 'queue.db-shm', 'queue.db-wal']

        before = _dir_fingerprint_via_subprocess(live_dir)
        res = sh.check_queue(db, now=NOW)
        assert res['ok'] is True and res['integrity_ok'] is True and res['pending_approval'] == 1
        after = _dir_fingerprint_via_subprocess(live_dir)
        assert after == before

        # Also verify a read-only directory containing db + -wal + -shm succeeds with zero mutations.
        ro_dir = tmp_path / 'hot_wal_shm_ro'
        ro_dir.mkdir()
        for name in ('queue.db', 'queue.db-wal', 'queue.db-shm'):
            shutil.copyfile(live_dir / name, ro_dir / name)
            os.chmod(ro_dir / name, 0o444)
        os.chmod(ro_dir, 0o555)
        try:
            ro_before = _dir_fingerprint_via_subprocess(ro_dir)
            ro_res = sh.check_queue(ro_dir / 'queue.db', now=NOW)
            assert ro_res['ok'] is True and ro_res['integrity_ok'] is True and ro_res['pending_approval'] == 1
            assert _dir_fingerprint_via_subprocess(ro_dir) == ro_before
        finally:
            os.chmod(ro_dir, 0o755)
            for name in ('queue.db', 'queue.db-wal', 'queue.db-shm'):
                os.chmod(ro_dir / name, 0o644)
    finally:
        writer.close()


def test_check_queue_no_write_clean_rollback_journal_in_readonly_dir(tmp_path):
    """Defect 1(iv): clean rollback-journal DB in a read-only dir reads cleanly without writes."""
    ro_dir = tmp_path / 'ro_rollback'
    ro_dir.mkdir()
    db = ro_dir / 'queue.db'
    conn = sqlite3.connect(db)
    conn.execute('PRAGMA journal_mode=DELETE')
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
        INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at)
        VALUES ('j-rb', 'alice@example.invalid', 't', '{}', 'queued', ?)
        """,
        ((NOW - timedelta(minutes=5)).isoformat(),),
    )
    conn.commit()
    conn.close()
    assert sorted(p.name for p in ro_dir.iterdir()) == ['queue.db']

    os.chmod(db, 0o444)
    os.chmod(ro_dir, 0o555)
    try:
        before = _dir_fingerprint_via_subprocess(ro_dir)
        res = sh.check_queue(db, now=NOW)
        assert res['ok'] is True and res['integrity_ok'] is True and res['queued'] == 1
        assert _dir_fingerprint_via_subprocess(ro_dir) == before
    finally:
        os.chmod(ro_dir, 0o755)
        os.chmod(db, 0o644)


def test_check_queue_never_releases_same_process_posix_sqlite_locks(tmp_path):
    """Defect 2: probe must never release same-process BEGIN EXCLUSIVE locks across two processes."""
    # (a) Rollback-journal database held under BEGIN EXCLUSIVE in this process.
    rb_db = tmp_path / 'rollback_excl.db'
    rb_conn = sqlite3.connect(rb_db, isolation_level=None)
    try:
        rb_conn.execute('PRAGMA journal_mode=DELETE')
        rb_conn.execute(
            """
            CREATE TABLE jobs (
                job_id TEXT PRIMARY KEY, caller_id TEXT NOT NULL, title TEXT NOT NULL,
                spec_json TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
                started_at TEXT, finished_at TEXT, worker_pid INTEGER
            )
            """
        )
        rb_conn.execute(
            "INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at) "
            "VALUES ('j1', 'a', 't', '{}', 'queued', ?)",
            (NOW.isoformat(),),
        )
        rb_conn.execute('BEGIN EXCLUSIVE')
        assert _other_process_sqlite_probe(rb_db, 'read') == 'locked'
        assert _other_process_sqlite_probe(rb_db, 'write') == 'locked'

        res_rb = sh.check_queue(rb_db, now=NOW, sqlite_timeout=0.05)
        assert res_rb['ok'] is False and res_rb['reason'] == 'db_locked'

        # Lock MUST still be held against a second process after the probe runs!
        assert _other_process_sqlite_probe(rb_db, 'read') == 'locked'
        assert _other_process_sqlite_probe(rb_db, 'write') == 'locked'
    finally:
        try:
            rb_conn.execute('ROLLBACK')
        except Exception:
            pass
        rb_conn.close()

    # (b1) WAL database held under normal BEGIN EXCLUSIVE (write-locked on -shm) in this process.
    wal_db = tmp_path / 'wal_excl.db'
    _create_queue_db(
        wal_db,
        jobs=[{
            'job_id': 'j-committed',
            'status': 'queued',
            'created_at': (NOW - timedelta(minutes=2)).isoformat(),
        }],
    )
    wal_conn = sqlite3.connect(wal_db, isolation_level=None)
    try:
        wal_conn.execute('BEGIN EXCLUSIVE')
        wal_conn.execute(
            "INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at) "
            "VALUES ('j-uncommitted', 'a', 't', '{}', 'pending_approval', ?)",
            (NOW.isoformat(),),
        )
        assert _other_process_sqlite_probe(wal_db, 'write') == 'locked'

        res_wal = sh.check_queue(wal_db, now=NOW, sqlite_timeout=0.05)
        assert res_wal['ok'] is True and res_wal['queued'] == 1 and res_wal['pending_approval'] == 0

        # WAL write lock on -shm MUST still be held against a second process!
        assert _other_process_sqlite_probe(wal_db, 'write') == 'locked'
    finally:
        try:
            wal_conn.execute('ROLLBACK')
        except Exception:
            pass
        wal_conn.close()

    # (b2) WAL database held under PRAGMA locking_mode=EXCLUSIVE + BEGIN EXCLUSIVE in this process.
    wal_excl_db = tmp_path / 'wal_locking_excl.db'
    _create_queue_db(wal_excl_db)
    wal_excl_conn = sqlite3.connect(wal_excl_db, isolation_level=None)
    try:
        wal_excl_conn.execute('PRAGMA locking_mode=EXCLUSIVE')
        wal_excl_conn.execute('BEGIN EXCLUSIVE')
        wal_excl_conn.execute(
            "INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at) "
            "VALUES ('j-excl', 'a', 't', '{}', 'queued', ?)",
            (NOW.isoformat(),),
        )
        assert _other_process_sqlite_probe(wal_excl_db, 'read') == 'locked'
        assert _other_process_sqlite_probe(wal_excl_db, 'write') == 'locked'

        res_wal_excl = sh.check_queue(wal_excl_db, now=NOW, sqlite_timeout=0.05)
        assert res_wal_excl['ok'] is False and res_wal_excl['reason'] == 'db_locked'

        # Exclusive lock MUST still be held against a second process!
        assert _other_process_sqlite_probe(wal_excl_db, 'read') == 'locked'
        assert _other_process_sqlite_probe(wal_excl_db, 'write') == 'locked'
    finally:
        try:
            wal_excl_conn.execute('ROLLBACK')
        except Exception:
            pass
        wal_excl_conn.close()


def test_check_queue_caps_oversized_counts_at_boundary_and_above(tmp_path, monkeypatch):
    """Defect 3 (collector): 1,000,000 passes exact; 1,000,001 caps cleanly with overflow metadata."""
    db = tmp_path / 'big_queue.db'
    conn = sqlite3.connect(db)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA synchronous=OFF')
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
        WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 1000000)
        INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at)
        SELECT CAST(x AS TEXT), 'a', 't', '{}', 'pending_approval', ? FROM cnt
        """,
        (NOW.isoformat(),),
    )
    conn.commit()
    conn.close()

    # Exactly at boundary (1,000,000): exact int, no capped_counts key.
    res_at = sh.check_queue(db, now=NOW)
    assert res_at == {
        'ok': True,
        'integrity_ok': True,
        'reason': 'ok',
        'queued': 0,
        'running': 0,
        'pending_approval': 1_000_000,
        'stalled_queued': 0,
        'stalled_running': 0,
        'dead_worker_running': 0,
    }
    assert 'capped_counts' not in res_at

    # One above boundary (1,000,001): saturates at 1,000,000 with explicit capped_counts.
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at) "
        "VALUES ('1000001', 'a', 't', '{}', 'pending_approval', ?)",
        (NOW.isoformat(),),
    )
    conn.commit()
    conn.close()

    res_over = sh.check_queue(db, now=NOW)
    assert res_over == {
        'ok': True,
        'integrity_ok': True,
        'reason': 'ok',
        'queued': 0,
        'running': 0,
        'pending_approval': 1_000_000,
        'stalled_queued': 0,
        'stalled_running': 0,
        'dead_worker_running': 0,
        'capped_counts': ['pending_approval'],
    }

    # End-to-end collector -> status_report Markdown & Slack rendering for 1,000,000 and 1,000,001.
    sr_spec = importlib.util.spec_from_file_location('status_report', OPS_DIR / 'status_report.py')
    sr = importlib.util.module_from_spec(sr_spec)
    sr_spec.loader.exec_module(sr)
    unit_ok = {
        'load_state': 'loaded', 'active_state': 'active',
        'sub_state': 'running', 'restarts': 0, 'ok': True,
    }
    base_status = {
        'airo': {
            'storage': {'free_bytes': 40 * 1024 ** 3, 'used_percent': 20.0, 'healthy': True},
            'release': {'commit': 'a' * 40},
            'jobs_enabled': True,
            'jobs': [],
            'recent_runs': [],
            'scheduled_runs': [],
            'forecast_service': {
                'ok': True,
                'units': {
                    'fri-forecastd': {'unit': 'fri-forecastd.service', **unit_ok},
                    'fri-forecast-worker': {'unit': 'fri-forecast-worker.service', **unit_ok},
                    'cloudflared': {'unit': 'cloudflared-forecastd.service', **unit_ok},
                },
                'health_endpoint': {'ok': True, 'http_status': 401, 'reason': 'auth_required'},
                'queue': res_at,
            },
        },
    }
    md_at, alerts_at, _ = sr.report(base_status, NOW, 6)
    assert alerts_at == []
    assert '| queue | ok | integrity ok; queued=0, running=0, pending_approval=1000000 |' in md_at

    base_status['airo']['forecast_service']['queue'] = res_over
    md_over, alerts_over, _ = sr.report(base_status, NOW, 6)
    assert alerts_over == []
    assert '| queue | ok | integrity ok; queued=0, running=0, pending_approval=1000000+ |' in md_over
    assert 'pending_approval=0' not in md_over

    # Also verify collector -> status_report Slack payload when an unhealthy queue has 1,000,001 pending approvals.
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at) "
        "VALUES ('q-stalled', 'a', 't', '{}', 'queued', ?)",
        ((NOW - timedelta(hours=2)).isoformat(),),
    )
    conn.commit()
    conn.close()
    res_over_unhealthy = sh.check_queue(db, now=NOW)
    assert res_over_unhealthy['ok'] is False and res_over_unhealthy['reason'] == 'stalled_queued'
    assert res_over_unhealthy['capped_counts'] == ['pending_approval']
    base_status['airo']['forecast_service']['ok'] = False
    base_status['airo']['forecast_service']['queue'] = res_over_unhealthy
    alert_file = tmp_path / 'slack_alert.json'
    rc = sr.main(
        ['--alert', str(alert_file)],
        stdin=io.StringIO(json.dumps(base_status)),
        now=NOW,
    )
    assert rc == 1
    slack_text = json.loads(alert_file.read_text(encoding='utf-8'))['text']
    assert 'pending_approval=1000000+' in slack_text
    assert 'pending_approval=0' not in slack_text
    assert '1000001' not in slack_text

    # Verify stall and dead-worker counts also saturate cleanly without breaking alert logic.
    monkeypatch.setattr(sh, 'MAX_QUEUE_COUNT', 2)
    stall_db = tmp_path / 'stall_cap.db'
    _create_queue_db(
        stall_db,
        jobs=[
            {
                'job_id': f'r-{i}',
                'status': 'running',
                'created_at': (NOW - timedelta(hours=14)).isoformat(),
                'started_at': (NOW - timedelta(hours=14)).isoformat(),
                'worker_pid': 999999,
            }
            for i in range(3)
        ],
    )
    res_stall = sh.check_queue(stall_db, now=NOW, pid_alive=lambda pid: False)
    assert res_stall['ok'] is False and res_stall['reason'] == 'dead_worker_running'
    assert res_stall['running'] == 2
    assert res_stall['dead_worker_running'] == 2
    assert res_stall['stalled_running'] == 2
    assert res_stall['capped_counts'] == ['running', 'stalled_running', 'dead_worker_running']
