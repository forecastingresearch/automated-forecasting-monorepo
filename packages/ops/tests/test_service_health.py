"""Tests for read-only, public-safe forecast-prod service health checks."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import errno
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import sys
import threading
import time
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


def _read_bytes_in_subprocess(path: Path) -> bytes:
    """Read `path` from a child process so same-process POSIX fcntl locks on `-shm` are preserved."""
    return subprocess.check_output(
        [
            sys.executable,
            '-I',
            '-S',
            '-c',
            'import pathlib, sys; sys.stdout.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())',
            str(path),
        ]
    )


def _write_bytes_in_subprocess(path: Path, data: bytes) -> None:
    """Write `data` to `path` from a child process without releasing parent POSIX fcntl locks."""
    subprocess.run(
        [
            sys.executable,
            '-I',
            '-S',
            '-c',
            'import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())',
            str(path),
        ],
        input=data,
        check=True,
    )


def _independent_ro_job_ids(db_path: Path) -> list[str]:
    """Read job_ids from `db_path` using an independent SQLite reader in a child process."""
    code = """
import json, sqlite3, sys, urllib.parse
db_path = sys.argv[1]
uri = f'file:{urllib.parse.quote(db_path, safe="/")}?mode=ro'
conn = sqlite3.connect(uri, uri=True, timeout=0.5, isolation_level=None)
try:
    rows = [r[0] for r in conn.execute('SELECT job_id FROM jobs ORDER BY job_id').fetchall()]
    print(json.dumps(rows))
finally:
    conn.close()
"""
    raw = subprocess.check_output([sys.executable, '-I', '-c', code, str(db_path)], text=True)
    return json.loads(raw)


def test_check_queue_honors_shm_mxframe_excludes_uncommitted_wal_commit_frame(tmp_path):
    """Audit Finding 1(a): uncommitted/failed-sync commit frame beyond live -shm mxFrame is never visible."""
    live_dir = tmp_path / 'wal_mxframe'
    live_dir.mkdir()
    db = live_dir / 'queue.db'
    _create_queue_db(db, jobs=[])

    # Commit 1 stalled queued job strictly into -wal (autocheckpoint disabled).
    writer = sqlite3.connect(db)
    try:
        writer.execute('PRAGMA wal_autocheckpoint = 0')
        writer.execute(
            """
            INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at)
            VALUES ('j-committed-stalled', 'a', 't', '{}', 'queued', ?)
            """,
            ((NOW - timedelta(minutes=45)).isoformat(),),
        )
        writer.commit()

        # Capture the live -shm state publishing only the 1st committed transaction (mxFrame = M1)
        # from a child process so writer's POSIX DMS lock on -shm is preserved.
        shm_path = Path(f'{db}-shm')
        wal_path = Path(f'{db}-wal')
        shm_at_commit1 = _read_bytes_in_subprocess(shm_path)
        wal_len_commit1 = wal_path.stat().st_size

        # Now write a 2nd valid commit frame into -wal that would mark a job running and mask the stall,
        # then restore -shm to M1 (matching the exact on-disk state when fdatasync pauses or fails with EIO
        # before SQLite publishes the new mxFrame to -shm).
        writer.execute(
            """
            INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at, started_at, worker_pid)
            VALUES ('j-uncommitted-running', 'a', 't', '{}', 'running', ?, ?, 4242)
            """,
            (NOW.isoformat(), NOW.isoformat()),
        )
        writer.commit()
        assert wal_path.stat().st_size > wal_len_commit1
        _write_bytes_in_subprocess(shm_path, shm_at_commit1)

        # Independent SQLite reader MUST see only the committed row.
        assert _independent_ro_job_ids(db) == ['j-committed-stalled']

        # check_queue MUST also see only the committed stalled row (never the uncommitted running job)
        # and must never mutate live -shm / -wal / db.
        before = _dir_fingerprint_via_subprocess(live_dir)
        res = sh.check_queue(db, now=NOW, pid_alive=lambda pid: pid == 4242)
        assert res['ok'] is False
        assert res['integrity_ok'] is True
        assert res['reason'] == 'stalled_queued'
        assert res['queued'] == 1
        assert res['running'] == 0
        assert res['stalled_queued'] == 1
        assert _dir_fingerprint_via_subprocess(live_dir) == before
    finally:
        writer.close()


def test_check_queue_honors_shm_mxframe_zero_with_wal_frames_present(tmp_path):
    """Audit Finding 1(b): mxFrame == 0 in valid -shm ignores uncommitted frames in -wal."""
    # Subcase 1: fresh reader initialized -shm with mxFrame=0 (salt=0) while -wal contains a valid commit frame.
    dir_fresh = tmp_path / 'mxframe_zero_fresh'
    dir_fresh.mkdir()
    db_fresh = dir_fresh / 'queue.db'
    _create_queue_db(
        db_fresh,
        jobs=[{
            'job_id': 'j-base',
            'status': 'queued',
            'created_at': (NOW - timedelta(minutes=5)).isoformat(),
        }],
    )
    reader = sqlite3.connect(db_fresh)
    try:
        assert reader.execute('SELECT COUNT(*) FROM jobs').fetchone()[0] == 1
        shm_zero_fresh = _read_bytes_in_subprocess(Path(f'{db_fresh}-shm'))

        # Produce a valid -wal containing a 2nd committed row on a copy of db_fresh.
        stage_dir = tmp_path / 'stage_fresh'
        stage_dir.mkdir()
        stage_db = stage_dir / 'queue.db'
        shutil.copyfile(db_fresh, stage_db)
        w = sqlite3.connect(stage_db)
        w.execute('PRAGMA wal_autocheckpoint = 0')
        w.execute(
            """
            INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at)
            VALUES ('j-uncommitted-wal', 'a', 't', '{}', 'pending_approval', ?)
            """,
            (NOW.isoformat(),),
        )
        w.commit()
        uncommitted_wal = Path(f'{stage_db}-wal').read_bytes()
        w.close()

        _write_bytes_in_subprocess(Path(f'{db_fresh}-wal'), uncommitted_wal)
        _write_bytes_in_subprocess(Path(f'{db_fresh}-shm'), shm_zero_fresh)

        assert _independent_ro_job_ids(db_fresh) == ['j-base']
        before = _dir_fingerprint_via_subprocess(dir_fresh)
        res = sh.check_queue(db_fresh, now=NOW)
        assert res['ok'] is True and res['integrity_ok'] is True
        assert res['queued'] == 1 and res['pending_approval'] == 0
        assert _dir_fingerprint_via_subprocess(dir_fresh) == before
    finally:
        reader.close()

    # Subcase 2: post-checkpoint(TRUNCATE) -shm has mxFrame=0 with non-zero salt matching -wal header.
    dir_trunc = tmp_path / 'mxframe_zero_trunc'
    dir_trunc.mkdir()
    db_trunc = dir_trunc / 'queue.db'
    _create_queue_db(
        db_trunc,
        jobs=[{
            'job_id': 'j-base-trunc',
            'status': 'queued',
            'created_at': (NOW - timedelta(minutes=5)).isoformat(),
        }],
    )
    w2 = sqlite3.connect(db_trunc)
    try:
        w2.execute('PRAGMA wal_autocheckpoint = 0')
        w2.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        shm_after_trunc = _read_bytes_in_subprocess(Path(f'{db_trunc}-shm'))
        shm_state, shm_hdr = sh._parse_shm_wal_index_header(shm_after_trunc[:136])
        assert shm_state == 'ok' and shm_hdr is not None and shm_hdr['mx_frame'] == 0

        # Commit a row into -wal (matching the post-truncate salt), then restore -shm to mxFrame=0.
        w2.execute(
            """
            INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at)
            VALUES ('j-uncommitted-after-trunc', 'a', 't', '{}', 'pending_approval', ?)
            """,
            (NOW.isoformat(),),
        )
        w2.commit()
        assert Path(f'{db_trunc}-wal').stat().st_size > 32
        _write_bytes_in_subprocess(Path(f'{db_trunc}-shm'), shm_after_trunc)

        assert _independent_ro_job_ids(db_trunc) == ['j-base-trunc']
        before2 = _dir_fingerprint_via_subprocess(dir_trunc)
        res2 = sh.check_queue(db_trunc, now=NOW)
        assert res2['ok'] is True and res2['integrity_ok'] is True
        assert res2['queued'] == 1 and res2['pending_approval'] == 0
        assert _dir_fingerprint_via_subprocess(dir_trunc) == before2
    finally:
        w2.close()


def test_check_queue_rejects_torn_and_invalid_shm_headers_without_exposing_uncommitted_wal(tmp_path):
    """Audit Finding 1(c): torn/mismatched or corrupt -shm fails safely and never exposes uncommitted WAL."""
    live_dir = tmp_path / 'torn_shm'
    live_dir.mkdir()
    db = live_dir / 'queue.db'
    _create_queue_db(db, jobs=[])

    writer = sqlite3.connect(db)
    try:
        writer.execute('PRAGMA wal_autocheckpoint = 0')
        writer.execute(
            """
            INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at)
            VALUES ('j-wal-only', 'a', 't', '{}', 'queued', ?)
            """,
            ((NOW - timedelta(minutes=5)).isoformat(),),
        )
        writer.commit()

        shm_path = Path(f'{db}-shm')
        valid_shm = bytearray(_read_bytes_in_subprocess(shm_path))

        # (a) Torn header copies: hdr1 != hdr2 -> must retry and fail safely (db_locked), never expose WAL.
        torn_shm = bytearray(valid_shm)
        torn_shm[16] ^= 0xFF  # mutate mxFrame byte in copy 1 only
        _write_bytes_in_subprocess(shm_path, bytes(torn_shm))
        before_torn = _dir_fingerprint_via_subprocess(live_dir)
        res_torn = sh.check_queue(db, now=NOW, sqlite_timeout=0.05)
        assert res_torn['ok'] is False and res_torn['integrity_ok'] is False
        assert res_torn['reason'] == 'db_locked'
        assert res_torn['queued'] == 0
        assert _dir_fingerprint_via_subprocess(live_dir) == before_torn

        # (b) Bad checksum in both matching header copies -> fails safely (db_error).
        bad_ck = bytearray(valid_shm)
        bad_ck[40] ^= 0xFF
        bad_ck[48 + 40] ^= 0xFF
        _write_bytes_in_subprocess(shm_path, bytes(bad_ck))
        before_ck = _dir_fingerprint_via_subprocess(live_dir)
        res_ck = sh.check_queue(db, now=NOW, sqlite_timeout=0.05)
        assert res_ck['ok'] is False and res_ck['integrity_ok'] is False
        assert res_ck['reason'] == 'db_error'
        assert res_ck['queued'] == 0
        assert _dir_fingerprint_via_subprocess(live_dir) == before_ck

        # (c) Salt mismatch between valid -shm (mxFrame > 0) and -wal header -> fails safely.
        bad_salt = bytearray(valid_shm)
        bad_salt[32] ^= 0x55
        ck0, ck1 = sh._wal_checksum(bytes(bad_salt[:40]), native=True)
        struct.pack_into('=2I', bad_salt, 40, ck0, ck1)
        bad_salt[48:96] = bad_salt[:48]
        _write_bytes_in_subprocess(shm_path, bytes(bad_salt))
        res_salt = sh.check_queue(db, now=NOW, sqlite_timeout=0.05)
        assert res_salt['ok'] is False and res_salt['integrity_ok'] is False
        assert res_salt['reason'] == 'db_locked'
        assert res_salt['queued'] == 0
    finally:
        writer.close()


def test_snapshot_cli_rejects_overlapping_symlink_and_nonempty_destinations_without_deletion(tmp_path):
    """Audit Finding 2: private --_snapshot-queue CLI never deletes or overwrites source or existing files."""
    live_dir = tmp_path / 'live_queue'
    live_dir.mkdir()
    db = live_dir / 'queue.db'
    _create_queue_db(
        db,
        jobs=[{
            'job_id': 'j-keep',
            'status': 'queued',
            'created_at': (NOW - timedelta(minutes=5)).isoformat(),
        }],
    )
    writer = sqlite3.connect(db)
    try:
        writer.execute('PRAGMA wal_autocheckpoint = 0')
        writer.execute("UPDATE jobs SET title = 'kept' WHERE job_id = 'j-keep'")
        writer.commit()
        assert sorted(p.name for p in live_dir.iterdir()) == ['queue.db', 'queue.db-shm', 'queue.db-wal']

        before = _dir_fingerprint_via_subprocess(live_dir)

        def run_cli(dst_arg: str) -> dict:
            proc = subprocess.run(
                [
                    sys.executable,
                    '-I',
                    '-S',
                    str(OPS_DIR / 'service_health.py'),
                    '--_snapshot-queue',
                    str(db),
                    dst_arg,
                    '0',
                    '1048576',
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
            return json.loads(proc.stdout.strip())

        # (a) dest == src_dir (exact audit repro).
        assert run_cli(str(live_dir)) == {'status': 'error'}
        assert _dir_fingerprint_via_subprocess(live_dir) == before

        # (b) dest == symlink to src_dir (with and without trailing slash).
        sym_to_live = tmp_path / 'sym_to_live'
        sym_to_live.symlink_to(live_dir, target_is_directory=True)
        assert run_cli(str(sym_to_live)) == {'status': 'error'}
        assert run_cli(f'{sym_to_live}/') == {'status': 'error'}
        assert _dir_fingerprint_via_subprocess(live_dir) == before

        # (c) dest == non-empty directory containing a hardlink to queue.db and an unrelated file.
        non_empty = tmp_path / 'non_empty_dst'
        non_empty.mkdir()
        os.link(db, non_empty / 'queue.db')
        (non_empty / 'keep.txt').write_text('do-not-delete', encoding='utf-8')
        non_empty_before = _dir_fingerprint_via_subprocess(non_empty)
        assert run_cli(str(non_empty)) == {'status': 'error'}
        assert _dir_fingerprint_via_subprocess(live_dir) == before
        assert _dir_fingerprint_via_subprocess(non_empty) == non_empty_before

        # (d) dest == symlink to an empty directory.
        empty_real = tmp_path / 'empty_real'
        empty_real.mkdir()
        sym_to_empty = tmp_path / 'sym_to_empty'
        sym_to_empty.symlink_to(empty_real, target_is_directory=True)
        assert run_cli(str(sym_to_empty)) == {'status': 'error'}
        assert list(empty_real.iterdir()) == []
        assert _dir_fingerprint_via_subprocess(live_dir) == before

        # (e) dest == empty subdirectory inside src_dir.
        nested_sub = live_dir / 'nested_empty'
        nested_sub.mkdir()
        assert run_cli(str(nested_sub)) == {'status': 'error'}
        assert list(nested_sub.iterdir()) == []
        nested_sub.rmdir()
        assert _dir_fingerprint_via_subprocess(live_dir) == before
    finally:
        writer.close()


def test_check_queue_preserves_aged_atime_and_falls_back_on_eperm(tmp_path, monkeypatch):
    """Audit Finding 3(a): O_NOATIME preserves explicitly aged atime; falls back on EPERM only."""
    live_dir = tmp_path / 'atime_dir'
    live_dir.mkdir()
    db = live_dir / 'queue.db'
    _create_queue_db(db, jobs=[])

    writer = sqlite3.connect(db)
    try:
        writer.execute('PRAGMA wal_autocheckpoint = 0')
        writer.execute(
            """
            INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at)
            VALUES ('j-atime', 'a', 't', '{}', 'queued', ?)
            """,
            ((NOW - timedelta(minutes=5)).isoformat(),),
        )
        writer.commit()

        files = [db, Path(f'{db}-wal'), Path(f'{db}-shm')]
        # Age atime explicitly by 2 days relative to mtime so normal reads on relatime advance it.
        now_ts = time.time()
        aged_atime = now_ts - 2 * 86400
        aged_mtime = now_ts - 3600
        for p in files:
            os.utime(p, (aged_atime, aged_mtime))
        before_atimes = {p.name: os.lstat(p).st_atime_ns for p in files}

        res = sh.check_queue(db, now=NOW)
        assert res['ok'] is True and res['integrity_ok'] is True and res['queued'] == 1

        after_atimes = {p.name: os.lstat(p).st_atime_ns for p in files}
        assert after_atimes == before_atimes
    finally:
        writer.close()

    # Verify EPERM fallback when O_NOATIME is denied (e.g. file owned by another user).
    noatime = getattr(os, 'O_NOATIME', 0)
    if noatime:
        real_open = os.open
        seen_flags = []

        def fake_open(path_str, flags, *args, **kwargs):
            seen_flags.append(flags)
            if flags & noatime:
                raise PermissionError(errno.EPERM, 'Operation not permitted')
            return real_open(path_str, flags, *args, **kwargs)

        monkeypatch.setattr(os, 'open', fake_open)
        fd = sh._open_ro_if_exists(db)
        assert fd is not None
        os.close(fd)
        assert len(seen_flags) == 2
        assert bool(seen_flags[0] & noatime) is True
        assert bool(seen_flags[1] & noatime) is False
        assert bool(seen_flags[1] & getattr(os, 'O_NOFOLLOW', 0)) is True
        assert bool(seen_flags[1] & getattr(os, 'O_NONBLOCK', 0)) is True


def test_check_queue_ignores_tmpdir_resolving_to_live_queue_dir(tmp_path, monkeypatch):
    """Audit Finding 3(b): TMPDIR pointing to (or inside) live queue dir never mutates live dir mtime."""
    live_dir = tmp_path / 'live_tmpdir'
    live_dir.mkdir()
    db = live_dir / 'queue.db'
    _create_queue_db(
        db,
        jobs=[{
            'job_id': 'j-tmp',
            'status': 'queued',
            'created_at': (NOW - timedelta(minutes=5)).isoformat(),
        }],
    )
    nested_sub = live_dir / 'nested'
    nested_sub.mkdir()
    sym_dir = tmp_path / 'sym_to_live_tmpdir'
    sym_dir.symlink_to(live_dir, target_is_directory=True)

    aged_ts = time.time() - 7200
    os.utime(nested_sub, (aged_ts, aged_ts))
    os.utime(live_dir, (aged_ts, aged_ts))
    live_mtime_before = os.lstat(live_dir).st_mtime_ns
    sub_mtime_before = os.lstat(nested_sub).st_mtime_ns
    entries_before = sorted(p.name for p in live_dir.iterdir())

    for bad_tmpdir in (live_dir, sym_dir, nested_sub):
        monkeypatch.setenv('TMPDIR', str(bad_tmpdir))
        monkeypatch.delenv('TEMP', raising=False)
        monkeypatch.delenv('TMP', raising=False)
        res = sh.check_queue(db, now=NOW)
        assert res['ok'] is True and res['integrity_ok'] is True and res['queued'] == 1
        assert os.lstat(live_dir).st_mtime_ns == live_mtime_before
        assert os.lstat(nested_sub).st_mtime_ns == sub_mtime_before
        assert sorted(p.name for p in live_dir.iterdir()) == entries_before


def test_check_queue_rejects_fifos_fast_within_timeout_and_cleans_scratch(tmp_path, monkeypatch):
    """Audit Finding 3(c): FIFOs at -shm/-wal/db fail fast (<1s) with 20ms timeout and clean scratch dirs."""
    scratch_parent = tmp_path / 'scratch_parent'
    scratch_parent.mkdir()
    monkeypatch.setenv('TMPDIR', str(scratch_parent))
    monkeypatch.delenv('TEMP', raising=False)
    monkeypatch.delenv('TMP', raising=False)

    # (a) FIFO at queue.db-shm
    dir_shm = tmp_path / 'fifo_shm'
    dir_shm.mkdir()
    db_shm = dir_shm / 'queue.db'
    _create_queue_db(db_shm)
    os.mkfifo(Path(f'{db_shm}-shm'))

    t0 = time.monotonic()
    res_shm = sh.check_queue(db_shm, now=NOW, sqlite_timeout=0.02)
    elapsed_shm = time.monotonic() - t0
    assert res_shm['ok'] is False and res_shm['integrity_ok'] is False and res_shm['reason'] == 'db_error'
    assert elapsed_shm < 1.0
    assert list(scratch_parent.iterdir()) == []

    # (b) FIFO at queue.db-wal
    dir_wal = tmp_path / 'fifo_wal'
    dir_wal.mkdir()
    db_wal = dir_wal / 'queue.db'
    _create_queue_db(db_wal)
    os.mkfifo(Path(f'{db_wal}-wal'))

    t0 = time.monotonic()
    res_wal = sh.check_queue(db_wal, now=NOW, sqlite_timeout=0.02)
    elapsed_wal = time.monotonic() - t0
    assert res_wal['ok'] is False and res_wal['integrity_ok'] is False and res_wal['reason'] == 'db_error'
    assert elapsed_wal < 1.0
    assert list(scratch_parent.iterdir()) == []

    # (c) FIFO at queue.db itself
    dir_db = tmp_path / 'fifo_db'
    dir_db.mkdir()
    fifo_db = dir_db / 'queue.db'
    os.mkfifo(fifo_db)

    t0 = time.monotonic()
    res_db = sh.check_queue(fifo_db, now=NOW, sqlite_timeout=0.02)
    elapsed_db = time.monotonic() - t0
    assert res_db['ok'] is False and res_db['integrity_ok'] is False and res_db['reason'] == 'db_error'
    assert elapsed_db < 1.0
    assert list(scratch_parent.iterdir()) == []

    # (d) Parent subprocess wait enforces tight timeout budget even if child hangs, and cleans scratch dir.
    dir_hang = tmp_path / 'hang_child'
    dir_hang.mkdir()
    db_hang = dir_hang / 'queue.db'
    _create_queue_db(db_hang)

    real_run = subprocess.run

    def slow_child(argv, **kwargs):
        return real_run([sys.executable, '-I', '-S', '-c', 'import time; time.sleep(10)'], **kwargs)

    monkeypatch.setattr(sh.subprocess, 'run', slow_child)
    t0 = time.monotonic()
    res_hang = sh.check_queue(db_hang, now=NOW, sqlite_timeout=0.02)
    elapsed_hang = time.monotonic() - t0
    assert res_hang['ok'] is False and res_hang['integrity_ok'] is False and res_hang['reason'] == 'db_error'
    assert elapsed_hang < 1.5
    assert list(scratch_parent.iterdir()) == []


def test_check_queue_rejects_symlinked_sidecars_and_db_without_following_external_target(tmp_path):
    """Audit Finding 3(c): symlinked -wal/-shm/-journal/db pointing outside queue dir are rejected unread."""
    outside_dir = tmp_path / 'outside'
    outside_dir.mkdir()
    outside_db = outside_dir / 'external.db'
    _create_queue_db(
        outside_db,
        jobs=[{
            'job_id': 'j-external-secret',
            'status': 'queued',
            'created_at': (NOW - timedelta(minutes=5)).isoformat(),
        }],
    )
    ext_writer = sqlite3.connect(outside_db)
    try:
        ext_writer.execute('PRAGMA wal_autocheckpoint = 0')
        ext_writer.execute(
            """
            INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at)
            VALUES ('j-external-wal', 'a', 't', '{}', 'pending_approval', ?)
            """,
            (NOW.isoformat(),),
        )
        ext_writer.commit()
        ext_wal = outside_dir / 'ext.wal'
        ext_shm = outside_dir / 'ext.shm'
        ext_journal = outside_dir / 'ext.journal'
        shutil.copyfile(Path(f'{outside_db}-wal'), ext_wal)
        shutil.copyfile(Path(f'{outside_db}-shm'), ext_shm)
        ext_journal.write_bytes(b'\xd9\xd5\x05\xf9\x20\xa1\x63\xd7' + b'\x00' * 504)
    finally:
        ext_writer.close()

    now_ts = time.time()
    aged_atime = now_ts - 2 * 86400
    aged_mtime = now_ts - 3600
    for target in (outside_db, ext_wal, ext_shm, ext_journal):
        os.utime(target, (aged_atime, aged_mtime))

    # (a) Symlinked -wal, -shm, and -journal sidecars pointing outside live_dir.
    for suffix, target in (('-wal', ext_wal), ('-shm', ext_shm), ('-journal', ext_journal)):
        qdir = tmp_path / f'sym_sidecar_{suffix.lstrip("-")}'
        qdir.mkdir()
        qdb = qdir / 'queue.db'
        _create_queue_db(qdb)
        Path(f'{qdb}{suffix}').symlink_to(target)

        before_target_atime = os.lstat(target).st_atime_ns
        res = sh.check_queue(qdb, now=NOW)
        assert res['ok'] is False and res['integrity_ok'] is False and res['reason'] == 'db_error'
        assert os.lstat(target).st_atime_ns == before_target_atime

    # (b) Dangling symlink at -wal sidecar.
    qdir_dangling = tmp_path / 'sym_dangling_wal'
    qdir_dangling.mkdir()
    qdb_dangling = qdir_dangling / 'queue.db'
    _create_queue_db(qdb_dangling)
    Path(f'{qdb_dangling}-wal').symlink_to(outside_dir / 'nonexistent.wal')
    res_dangling = sh.check_queue(qdb_dangling, now=NOW)
    assert res_dangling['ok'] is False and res_dangling['integrity_ok'] is False and res_dangling['reason'] == 'db_error'

    # (c) Symlinked queue.db itself pointing outside live_dir.
    qdir_db = tmp_path / 'sym_db'
    qdir_db.mkdir()
    sym_db = qdir_db / 'queue.db'
    sym_db.symlink_to(outside_db)
    before_db_atime = os.lstat(outside_db).st_atime_ns
    res_db = sh.check_queue(sym_db, now=NOW)
    assert res_db['ok'] is False and res_db['integrity_ok'] is False and res_db['reason'] == 'db_error'
    assert os.lstat(outside_db).st_atime_ns == before_db_atime


def test_check_queue_allows_uninitialized_or_torn_shm_when_wal_is_empty_and_keeps_guards(tmp_path):
    """Uninitialized or mid-init torn -shm with an absent/0-byte -wal must not false-alert db_locked."""
    # Subcases (a)-(d): uninitialized/torn -shm with empty or absent -wal succeeds without mutating live dir.
    torn_mid_init = bytearray(32768)
    struct.pack_into('=I', torn_mid_init, 0, sh.SQLITE_WAL_VERSION)  # hdr1 has iVersion, isInit=0; hdr2 all zeroes

    cases = [
        ('zeroed_shm_empty_wal', b'\x00' * 32768, b''),
        ('empty_shm_empty_wal', b'', b''),
        ('torn_mid_init_empty_wal', bytes(torn_mid_init), b''),
        ('zeroed_shm_no_wal', b'\x00' * 32768, None),
    ]
    for name, shm_bytes, wal_bytes in cases:
        qdir = tmp_path / name
        qdir.mkdir()
        db = qdir / 'queue.db'
        _create_queue_db(
            db,
            jobs=[{
                'job_id': f'j-{name}',
                'status': 'queued',
                'created_at': (NOW - timedelta(minutes=5)).isoformat(),
            }],
        )
        if wal_bytes is not None:
            Path(f'{db}-wal').write_bytes(wal_bytes)
        Path(f'{db}-shm').write_bytes(shm_bytes)

        before = _dir_fingerprint_via_subprocess(qdir)
        res = sh.check_queue(db, now=NOW, sqlite_timeout=0.2)
        assert res['ok'] is True and res['integrity_ok'] is True and res['reason'] == 'ok', name
        assert res['queued'] == 1 and res['running'] == 0
        assert _dir_fingerprint_via_subprocess(qdir) == before

    # Subcase (e): invalid/corrupt -shm checksum still fails safely (db_error) even with 0-byte -wal.
    qdir_bad = tmp_path / 'invalid_shm_empty_wal'
    qdir_bad.mkdir()
    db_bad = qdir_bad / 'queue.db'
    _create_queue_db(db_bad)
    bad_hdr = bytearray(48)
    struct.pack_into('=3IBBH', bad_hdr, 0, sh.SQLITE_WAL_VERSION, 0, 1, 1, 0, 4096)
    bad_hdr[40:48] = b'\xff' * 8  # deliberately wrong checksum in both copies
    Path(f'{db_bad}-wal').write_bytes(b'')
    Path(f'{db_bad}-shm').write_bytes(bytes(bad_hdr) * 2 + b'\x00' * (32768 - 96))
    res_bad = sh.check_queue(db_bad, now=NOW, sqlite_timeout=0.05)
    assert res_bad['ok'] is False and res_bad['integrity_ok'] is False and res_bad['reason'] == 'db_error'

    # Subcase (f): uninitialized -shm with NON-EMPTY -wal still fails safely (db_locked), never exposing WAL.
    qdir_nonempty = tmp_path / 'zeroed_shm_nonempty_wal'
    qdir_nonempty.mkdir()
    db_nonempty = qdir_nonempty / 'queue.db'
    _create_queue_db(db_nonempty, jobs=[])
    writer = sqlite3.connect(db_nonempty)
    try:
        writer.execute('PRAGMA wal_autocheckpoint = 0')
        writer.execute(
            """
            INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at)
            VALUES ('j-nonempty-wal', 'a', 't', '{}', 'queued', ?)
            """,
            ((NOW - timedelta(minutes=5)).isoformat(),),
        )
        writer.commit()
        _write_bytes_in_subprocess(Path(f'{db_nonempty}-shm'), b'\x00' * 32768)
        assert Path(f'{db_nonempty}-wal').stat().st_size > 0
        res_nonempty = sh.check_queue(db_nonempty, now=NOW, sqlite_timeout=0.05)
        assert res_nonempty['ok'] is False and res_nonempty['integrity_ok'] is False
        assert res_nonempty['reason'] == 'db_locked'
        assert res_nonempty['queued'] == 0
    finally:
        writer.close()

    # Subcase (g): active exclusive lock on -shm RECOVER_LOCK (122) still returns db_locked with empty -wal.
    qdir_lock = tmp_path / 'locked_shm_empty_wal'
    qdir_lock.mkdir()
    db_lock = qdir_lock / 'queue.db'
    _create_queue_db(db_lock)
    Path(f'{db_lock}-wal').write_bytes(b'')
    shm_lock = Path(f'{db_lock}-shm')
    shm_lock.write_bytes(b'\x00' * 32768)
    holder = subprocess.Popen(
        [
            sys.executable,
            '-c',
            (
                'import fcntl, os, sys, time; '
                'fd = os.open(sys.argv[1], os.O_RDWR); '
                'fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 122, os.SEEK_SET); '
                'print("READY", flush=True); '
                'time.sleep(5)'
            ),
            str(shm_lock),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == 'READY'
        res_lock = sh.check_queue(db_lock, now=NOW, sqlite_timeout=0.08)
        assert res_lock['ok'] is False and res_lock['integrity_ok'] is False and res_lock['reason'] == 'db_locked'
    finally:
        holder.terminate()
        holder.wait(timeout=5)


def test_sleep_until_retry_backs_off_bounded_by_deadline(monkeypatch):
    """Snapshot retry backoff ramps gently and never sleeps past deadline."""
    slept: list[float] = []
    now = 100.0
    monkeypatch.setattr(sh.time, 'monotonic', lambda: now)
    monkeypatch.setattr(sh.time, 'sleep', lambda sec: slept.append(round(sec, 6)))

    for attempt in (1, 2, 3, 4, 5):
        sh._sleep_until_retry(now + 1.0, attempt)
    assert slept == [0.015, 0.03, 0.06, 0.1, 0.1]

    slept.clear()
    sh._sleep_until_retry(now + 0.008, 4)
    assert slept == [0.008]

    slept.clear()
    sh._sleep_until_retry(now, 1)
    assert slept == []


def _probe_sqlite_exclusive_locks_via_subprocess(
    db_path: Path,
    shm_path: Path,
    *,
    check_shm: bool = True,
) -> dict[str, str]:
    """Probe SQLite POSIX fcntl lock ranges from a separate OS process."""
    code = """
import fcntl, json, os, sys

db_path, shm_path, check_shm = sys.argv[1], sys.argv[2], sys.argv[3] == '1'

def try_excl(fd, start, length):
    try:
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, length, start, os.SEEK_SET)
        fcntl.lockf(fd, fcntl.LOCK_UN, length, start, os.SEEK_SET)
        return 'free'
    except BlockingIOError:
        return 'locked'

out = {}
db_fd = os.open(db_path, os.O_RDWR)
try:
    out['db_pending'] = try_excl(db_fd, 0x40000000, 1)
    out['db_shared'] = try_excl(db_fd, 0x40000002, 510)
finally:
    os.close(db_fd)

if check_shm:
    shm_fd = os.open(shm_path, os.O_RDWR)
    try:
        out['shm_ckpt_recover'] = try_excl(shm_fd, 121, 2)
    finally:
        os.close(shm_fd)
else:
    out['shm_ckpt_recover'] = 'skipped'

print(json.dumps(out))
"""
    raw = subprocess.check_output(
        [sys.executable, '-I', '-S', '-c', code, str(db_path), str(shm_path), '1' if check_shm else '0'],
        text=True,
    )
    return json.loads(raw)


def _create_hot_wal_snapshot_dir(
    tmp_path: Path,
    name: str,
    *,
    job_id: str,
    shm_override: bytes | None = None,
) -> Path:
    """Create an isolated dir with queue.db + non-empty committed -wal and valid (or overridden) -shm."""
    stage_dir = tmp_path / f'{name}_stage'
    stage_dir.mkdir()
    stage_db = stage_dir / 'queue.db'
    _create_queue_db(stage_db, jobs=[])

    writer = sqlite3.connect(stage_db)
    try:
        writer.execute('PRAGMA wal_autocheckpoint = 0')
        writer.execute(
            """
            INSERT INTO jobs (job_id, caller_id, title, spec_json, status, created_at)
            VALUES (?, 'alice@example.invalid', 't', '{}', 'queued', ?)
            """,
            (job_id, (NOW - timedelta(minutes=5)).isoformat()),
        )
        writer.commit()

        live_dir = tmp_path / name
        live_dir.mkdir()
        shutil.copyfile(stage_db, live_dir / 'queue.db')
        shutil.copyfile(Path(f'{stage_db}-wal'), live_dir / 'queue.db-wal')
        if shm_override is None:
            shm_bytes = _read_bytes_in_subprocess(Path(f'{stage_db}-shm'))
            (live_dir / 'queue.db-shm').write_bytes(shm_bytes)
        else:
            (live_dir / 'queue.db-shm').write_bytes(shm_override)
    finally:
        writer.close()

    assert (live_dir / 'queue.db-wal').stat().st_size > sh.SQLITE_WAL_HEADER_SIZE
    return live_dir


def test_capture_queue_snapshot_releases_locks_during_backoff_and_allows_recovery(tmp_path, monkeypatch):
    """Subprocess regression: monitor must release SQLite locks before retry backoff so WAL recovery can proceed."""
    # Part 1: non-empty WAL + zeroed/uninitialized -shm -> locks are free at both ends of backoff,
    # and a separate SQLite process can perform real WAL recovery during backoff so the next retry succeeds.
    live_dir = _create_hot_wal_snapshot_dir(
        tmp_path,
        'recover_during_backoff',
        job_id='j-recover',
        shm_override=b'\x00' * 32768,
    )
    live_db = live_dir / 'queue.db'
    live_shm = live_dir / 'queue.db-shm'
    dst_dir = tmp_path / 'recover_dst'
    dst_dir.mkdir()

    real_sleep = sh._sleep_until_retry
    observed: list[tuple[int, dict[str, str], dict[str, str]]] = []
    recovered_ids: list[list[str]] = []

    def instrumented_sleep(deadline: float, attempt: int = 1) -> None:
        before_wait = _probe_sqlite_exclusive_locks_via_subprocess(live_db, live_shm)
        real_sleep(deadline, attempt)
        after_wait = _probe_sqlite_exclusive_locks_via_subprocess(live_db, live_shm)
        observed.append((attempt, before_wait, after_wait))
        if attempt == 2:
            # Run real SQLite WAL recovery in a separate process with tight timeout;
            # requires exclusive RECOVER_LOCK (byte 122) and CKPT_LOCK (byte 121).
            code = """
import json, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], timeout=0.05)
try:
    rows = [r[0] for r in conn.execute('SELECT job_id FROM jobs ORDER BY job_id').fetchall()]
    print(json.dumps(rows))
finally:
    conn.close()
"""
            raw = subprocess.check_output([sys.executable, '-I', '-c', code, str(live_db)], text=True)
            recovered_ids.append(json.loads(raw))

    monkeypatch.setattr(sh, '_sleep_until_retry', instrumented_sleep)
    res = sh._capture_queue_snapshot(live_db, dst_dir, timeout=1.0)
    assert res == {'status': 'ok'}
    assert [entry[0] for entry in observed] == [1, 2]
    expected_free = {'db_pending': 'free', 'db_shared': 'free', 'shm_ckpt_recover': 'free'}
    for attempt, before_wait, after_wait in observed:
        assert before_wait == expected_free, f'attempt {attempt} before wait held locks: {before_wait}'
        assert after_wait == expected_free, f'attempt {attempt} after wait held locks: {after_wait}'
    assert recovered_ids == [['j-recover']]

    # Captured snapshot must contain the recovered committed row.
    snap_conn = sqlite3.connect(dst_dir / 'queue.db')
    try:
        assert [r[0] for r in snap_conn.execute('SELECT job_id FROM jobs').fetchall()] == ['j-recover']
    finally:
        snap_conn.close()

    # Part 2: when no process recovers the non-empty WAL + zeroed -shm within timeout,
    # locks stay free across every bounded backoff wait and the nonempty-WAL guard still reports 'locked'.
    live_dir_stuck = _create_hot_wal_snapshot_dir(
        tmp_path,
        'stuck_nonempty_wal',
        job_id='j-stuck',
        shm_override=b'\x00' * 32768,
    )
    stuck_db = live_dir_stuck / 'queue.db'
    stuck_shm = live_dir_stuck / 'queue.db-shm'
    stuck_dst = tmp_path / 'stuck_dst'
    stuck_dst.mkdir()

    stuck_probes: list[tuple[int, dict[str, str]]] = []

    def probe_only_sleep(deadline: float, attempt: int = 1) -> None:
        stuck_probes.append((attempt, _probe_sqlite_exclusive_locks_via_subprocess(stuck_db, stuck_shm)))
        real_sleep(deadline, attempt)

    monkeypatch.setattr(sh, '_sleep_until_retry', probe_only_sleep)
    t0 = time.monotonic()
    res_stuck = sh._capture_queue_snapshot(stuck_db, stuck_dst, timeout=0.15)
    elapsed = time.monotonic() - t0
    assert res_stuck == {'status': 'locked'}
    assert len(stuck_probes) >= 3
    assert elapsed < 1.0
    for attempt, state in stuck_probes:
        assert state == expected_free, f'stuck attempt {attempt} held locks: {state}'
    assert list(stuck_dst.iterdir()) == []


def test_capture_queue_snapshot_releases_locks_on_all_retry_paths(tmp_path, monkeypatch):
    """Every lock-holding retry path in _capture_queue_snapshot must close live fds before sleeping."""
    expected_free = {'db_pending': 'free', 'db_shared': 'free', 'shm_ckpt_recover': 'free'}
    real_sleep = sh._sleep_until_retry

    # Path A: shm_fd LOCK_SH contention -> db_fd shared lock must be released during retry sleep.
    dir_shm_busy = _create_hot_wal_snapshot_dir(tmp_path, 'path_shm_busy', job_id='j-shm-busy')
    db_shm_busy = dir_shm_busy / 'queue.db'
    shm_busy = dir_shm_busy / 'queue.db-shm'
    dst_shm_busy = tmp_path / 'dst_shm_busy'
    dst_shm_busy.mkdir()

    holder = subprocess.Popen(
        [
            sys.executable,
            '-c',
            (
                'import fcntl, os, sys, time; '
                'fd = os.open(sys.argv[1], os.O_RDWR); '
                'fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 2, 121, os.SEEK_SET); '
                'print("READY", flush=True); '
                'time.sleep(5)'
            ),
            str(shm_busy),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == 'READY'
        shm_busy_probes: list[dict[str, str]] = []

        def sleep_shm_busy(deadline: float, attempt: int = 1) -> None:
            # db_fd locks MUST be free even while the external holder owns -shm bytes 121-122.
            shm_busy_probes.append(
                _probe_sqlite_exclusive_locks_via_subprocess(db_shm_busy, shm_busy, check_shm=False)
            )
            if holder.poll() is None:
                holder.terminate()
                holder.wait(timeout=5)

        monkeypatch.setattr(sh, '_sleep_until_retry', sleep_shm_busy)
        assert sh._capture_queue_snapshot(db_shm_busy, dst_shm_busy, timeout=0.5) == {'status': 'ok'}
        assert shm_busy_probes == [{'db_pending': 'free', 'db_shared': 'free', 'shm_ckpt_recover': 'skipped'}]
    finally:
        if holder.poll() is None:
            holder.terminate()
            holder.wait(timeout=5)

    # Path B: sig_before transient sidecar race -> both db_fd and shm_fd locks released before sleep.
    dir_sig_before = _create_hot_wal_snapshot_dir(tmp_path, 'path_sig_before', job_id='j-sig-before')
    db_sig_before = dir_sig_before / 'queue.db'
    shm_sig_before = dir_sig_before / 'queue.db-shm'
    dst_sig_before = tmp_path / 'dst_sig_before'
    dst_sig_before.mkdir()

    real_file_sig = sh._file_sig
    sig_before_tripped = {'done': False}

    def flaky_file_sig(path: Path, fd: int | None, header_bytes: int):
        if not sig_before_tripped['done'] and path.name == 'queue.db-wal':
            sig_before_tripped['done'] = True
            return ('replaced',)
        return real_file_sig(path, fd, header_bytes)

    sig_before_probes: list[dict[str, str]] = []
    monkeypatch.setattr(sh, '_file_sig', flaky_file_sig)
    monkeypatch.setattr(
        sh,
        '_sleep_until_retry',
        lambda deadline, attempt=1: sig_before_probes.append(
            _probe_sqlite_exclusive_locks_via_subprocess(db_sig_before, shm_sig_before)
        ),
    )
    assert sh._capture_queue_snapshot(db_sig_before, dst_sig_before, timeout=0.5) == {'status': 'ok'}
    assert sig_before_probes == [expected_free]
    monkeypatch.setattr(sh, '_file_sig', real_file_sig)

    # Path C: invalid/corrupt -shm (_resolve_wal_copy_plan -> retry_error) -> locks released, returns error.
    bad_hdr = bytearray(48)
    struct.pack_into('=3IBBH', bad_hdr, 0, sh.SQLITE_WAL_VERSION, 0, 1, 1, 0, 4096)
    bad_hdr[40:48] = b'\xff' * 8
    dir_corrupt = _create_hot_wal_snapshot_dir(
        tmp_path,
        'path_corrupt_shm',
        job_id='j-corrupt',
        shm_override=bytes(bad_hdr) * 2 + b'\x00' * (32768 - 96),
    )
    db_corrupt = dir_corrupt / 'queue.db'
    shm_corrupt = dir_corrupt / 'queue.db-shm'
    dst_corrupt = tmp_path / 'dst_corrupt'
    dst_corrupt.mkdir()

    corrupt_probes: list[dict[str, str]] = []
    monkeypatch.setattr(
        sh,
        '_sleep_until_retry',
        lambda deadline, attempt=1: (
            corrupt_probes.append(_probe_sqlite_exclusive_locks_via_subprocess(db_corrupt, shm_corrupt)),
            real_sleep(deadline, attempt),
        ),
    )
    assert sh._capture_queue_snapshot(db_corrupt, dst_corrupt, timeout=0.05) == {'status': 'error'}
    assert len(corrupt_probes) >= 1
    assert all(p == expected_free for p in corrupt_probes)

    # Path D: _SnapshotRetry during _copy_fd_to_dir (source truncated mid-copy) -> locks released & partial cleaned.
    dir_trunc = _create_hot_wal_snapshot_dir(tmp_path, 'path_copy_trunc', job_id='j-trunc')
    db_trunc = dir_trunc / 'queue.db'
    shm_trunc = dir_trunc / 'queue.db-shm'
    dst_trunc = tmp_path / 'dst_trunc'
    dst_trunc.mkdir()

    real_copy = sh._copy_fd_to_dir
    trunc_tripped = {'done': False}

    def flaky_copy(src_fd, dst_dir_fd, filename, remaining_bytes, created_files, *, exact_bytes=None):
        written = real_copy(
            src_fd, dst_dir_fd, filename, remaining_bytes, created_files, exact_bytes=exact_bytes,
        )
        if not trunc_tripped['done'] and filename == 'queue.db':
            trunc_tripped['done'] = True
            raise sh._SnapshotRetry('source truncated during snapshot copy')
        return written

    trunc_probes: list[tuple[dict[str, str], list[str]]] = []
    monkeypatch.setattr(sh, '_copy_fd_to_dir', flaky_copy)
    monkeypatch.setattr(
        sh,
        '_sleep_until_retry',
        lambda deadline, attempt=1: trunc_probes.append((
            _probe_sqlite_exclusive_locks_via_subprocess(db_trunc, shm_trunc),
            sorted(p.name for p in dst_trunc.iterdir()),
        )),
    )
    assert sh._capture_queue_snapshot(db_trunc, dst_trunc, timeout=0.5) == {'status': 'ok'}
    assert trunc_probes == [(expected_free, [])]
    monkeypatch.setattr(sh, '_copy_fd_to_dir', real_copy)

    # Path E: sig_before != sig_after (post-copy race) -> locks released & partial snapshot cleaned before sleep.
    dir_sig_after = _create_hot_wal_snapshot_dir(tmp_path, 'path_sig_after', job_id='j-sig-after')
    db_sig_after = dir_sig_after / 'queue.db'
    shm_sig_after = dir_sig_after / 'queue.db-shm'
    dst_sig_after = tmp_path / 'dst_sig_after'
    dst_sig_after.mkdir()

    after_tripped = {'done': False}

    def mutate_mtime_during_copy(src_fd, dst_dir_fd, filename, remaining_bytes, created_files, *, exact_bytes=None):
        written = real_copy(
            src_fd, dst_dir_fd, filename, remaining_bytes, created_files, exact_bytes=exact_bytes,
        )
        if not after_tripped['done'] and filename == 'queue.db':
            after_tripped['done'] = True
            st = os.stat(db_sig_after)
            os.utime(db_sig_after, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        return written

    sig_after_probes: list[tuple[dict[str, str], list[str]]] = []
    monkeypatch.setattr(sh, '_copy_fd_to_dir', mutate_mtime_during_copy)
    monkeypatch.setattr(
        sh,
        '_sleep_until_retry',
        lambda deadline, attempt=1: sig_after_probes.append((
            _probe_sqlite_exclusive_locks_via_subprocess(db_sig_after, shm_sig_after),
            sorted(p.name for p in dst_sig_after.iterdir()),
        )),
    )
    assert sh._capture_queue_snapshot(db_sig_after, dst_sig_after, timeout=0.5) == {'status': 'ok'}
    assert sig_after_probes == [(expected_free, [])]
