#!/usr/bin/env python3
"""Read-only, public-safe health checks for the forecast-prod service layer.

Checks:
1. Systemd unit state for `fri-forecastd.service`, `fri-forecast-worker.service`,
   and the Cloudflare tunnel unit (`cloudflared-forecastd.service`, falling back
   to `cloudflared.service` if the former is not installed).
2. Local loopback HTTP probe against `http://127.0.0.1:<port>/v1/health` using
   a literal loopback address, no proxies, and no redirect following (accepts
   either HTTP 200 with `service == "fri-forecastd"` and `status == "ok"`, or
   HTTP 401 with `error` in `("missing_token", "missing_jwt")`, which is
   `fri-forecastd`'s expected production loopback response without a Cloudflare
   Access JWT).
3. Strictly non-mutating, single-snapshot SQLite check on `queue.db`:
   `PRAGMA quick_check(1)`, queue counts, dead-worker `running` jobs, stalled
   `queued` jobs while idle, and excessively long `running` jobs. Never creates
   `-wal` or `-shm` sidecar files in the live queue directory.

Standard library only. All output fields are strictly allow-listed, bounded,
and public-safe: no secrets, emails, job IDs, prompts, file paths, or raw
stderr/exception strings are ever emitted.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import http.client
import json
import math
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse

DEFAULT_SERVICE_CONFIG = Path('/etc/fri-forecaster/service.json')
DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 8787
DEFAULT_JOBS_DIR = Path('/srv/forecasts/jobs')

HTTP_TIMEOUT_SECONDS = 5.0
SYSTEMCTL_TIMEOUT_SECONDS = 10.0
SQLITE_TIMEOUT_SECONDS = 5.0
MAX_HTTP_BODY_BYTES = 65536
MAX_RESTARTS = 1_000_000
MAX_SNAPSHOT_DB_BYTES = 256 * 1024 * 1024

SQLITE_HEADER_MAGIC = b'SQLite format 3\x00'

# Grace & stall thresholds (seconds).
DEAD_WORKER_GRACE_SECONDS = 60
STALLED_QUEUED_SECONDS = 30 * 60       # 30 minutes queued with 0 jobs running
STALLED_RUNNING_SECONDS = 12 * 3600    # 12 hours (4x default 3h per-call timeout)

SERVICE_UNITS = (
    ('fri-forecastd', ('fri-forecastd.service',)),
    ('fri-forecast-worker', ('fri-forecast-worker.service',)),
    ('cloudflared', ('cloudflared-forecastd.service', 'cloudflared.service')),
)

ALLOWED_UNITS = frozenset({
    'fri-forecastd.service',
    'fri-forecast-worker.service',
    'cloudflared-forecastd.service',
    'cloudflared.service',
})
ALLOWED_ACTIVE_STATES = frozenset({
    'active', 'inactive', 'failed', 'activating', 'deactivating',
    'reloading', 'maintenance', 'unknown',
})
ALLOWED_LOAD_STATES = frozenset({
    'loaded', 'not-found', 'bad-setting', 'error', 'masked', 'stub', 'unknown',
})
# Fixed set of systemd `.service` SubState values (from systemd ServiceState).
ALLOWED_SUB_STATES = frozenset({
    'dead', 'condition', 'start-pre', 'start', 'start-post', 'running',
    'exited', 'reload', 'reload-signal', 'reload-notify',
    'stop', 'stop-watchdog', 'stop-sigterm', 'stop-sigkill', 'stop-post',
    'final-watchdog', 'final-sigterm', 'final-sigkill', 'failed',
    'dead-before-auto-restart', 'failed-before-auto-restart',
    'dead-resources-pinned', 'auto-restart', 'auto-restart-queued',
    'cleaning', 'unknown',
})
LITERAL_LOOPBACK_HOSTS = frozenset({'127.0.0.1', '::1'})

HEALTH_REASONS = frozenset({
    'ok', 'auth_required', 'degraded', 'access_not_configured',
    'unexpected_status', 'unexpected_response', 'timeout',
    'connection_failed', 'unknown',
})
QUEUE_REASONS = frozenset({
    'ok', 'missing_db', 'db_corrupt', 'db_locked', 'schema_error',
    'db_error', 'dead_worker_running', 'stalled_queued', 'stalled_running',
    'unknown',
})
CONFIG_ERRORS = frozenset({
    'missing_config', 'unreadable_config', 'invalid_config', 'check_failed',
})


def _parse_iso_utc(text: object) -> datetime | None:
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        dt = datetime.fromisoformat(text.strip().replace('Z', '+00:00'))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _pid_is_alive(pid: object) -> bool:
    """Return True if a local OS process PID exists and is not a zombie."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    # On Linux, treat zombies as dead.
    try:
        stat_text = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8', errors='replace')
        rparen = stat_text.rfind(')')
        if rparen != -1:
            after = stat_text[rparen + 2:].split()
            if after and after[0] == 'Z':
                return False
    except OSError:
        pass
    return True


def _sanitize_sub_state(value: object) -> str:
    if isinstance(value, str) and value in ALLOWED_SUB_STATES:
        return value
    return 'unknown'


def _parse_restarts(raw: object) -> int | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > 9 or not text.isascii() or not text.isdigit():
        return None
    val = int(text)
    return val if 0 <= val <= MAX_RESTARTS else None


def _query_unit_raw(unit: str, run=subprocess.run) -> dict[str, str] | None:
    if unit not in ALLOWED_UNITS:
        return None
    try:
        proc = run(
            [
                'systemctl', 'show',
                '--property=LoadState',
                '--property=ActiveState',
                '--property=SubState',
                '--property=NRestarts',
                '--', unit,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=SYSTEMCTL_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    fields: dict[str, str] = {}
    for line in (proc.stdout or '').splitlines():
        if '=' in line:
            k, v = line.split('=', 1)
            fields[k.strip()] = v.strip()
    if proc.returncode != 0:
        if fields.get('LoadState') == 'not-found':
            return {
                'LoadState': 'not-found',
                'ActiveState': fields.get('ActiveState', 'inactive'),
                'SubState': fields.get('SubState', 'dead'),
                'NRestarts': fields.get('NRestarts', '0'),
            }
        return None
    return fields


def _unit_result(unit: str, fields: dict[str, str] | None) -> dict:
    if not fields:
        return {
            'unit': unit,
            'load_state': 'unknown',
            'active_state': 'unknown',
            'sub_state': 'unknown',
            'restarts': None,
            'ok': False,
        }
    load_state = fields.get('LoadState', 'unknown')
    if load_state not in ALLOWED_LOAD_STATES:
        load_state = 'unknown'
    active_state = fields.get('ActiveState', 'unknown')
    if active_state not in ALLOWED_ACTIVE_STATES:
        active_state = 'unknown'
    sub_state = _sanitize_sub_state(fields.get('SubState', 'unknown'))
    restarts = _parse_restarts(fields.get('NRestarts', ''))
    # Long-lived service daemons must be loaded, active, and running.
    ok = (
        load_state == 'loaded'
        and active_state == 'active'
        and sub_state == 'running'
    )
    return {
        'unit': unit,
        'load_state': load_state,
        'active_state': active_state,
        'sub_state': sub_state,
        'restarts': restarts,
        'ok': ok,
    }


def check_units(*, run=subprocess.run) -> dict[str, dict]:
    """Query systemd states for fri-forecastd, fri-forecast-worker, and cloudflared."""
    results: dict[str, dict] = {}
    for key, candidates in SERVICE_UNITS:
        primary_unit = candidates[0]
        primary_fields = _query_unit_raw(primary_unit, run=run)
        chosen_unit = primary_unit
        chosen_fields = primary_fields
        if (
            len(candidates) > 1
            and primary_fields is not None
            and primary_fields.get('LoadState') == 'not-found'
        ):
            for fallback_unit in candidates[1:]:
                fb_fields = _query_unit_raw(fallback_unit, run=run)
                if fb_fields is not None and fb_fields.get('LoadState') != 'not-found':
                    chosen_unit = fallback_unit
                    chosen_fields = fb_fields
                    break
        results[key] = _unit_result(chosen_unit, chosen_fields)
    return results


def _default_http_probe(host: str, port: int, path: str, timeout: float) -> tuple[int, bytes]:
    """Direct literal-loopback HTTP GET with no proxies and no redirect following."""
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(
            'GET',
            path,
            headers={'Accept': 'application/json', 'User-Agent': 'fri-service-health/1.0'},
        )
        resp = conn.getresponse()
        status = int(resp.status)
        body = resp.read(MAX_HTTP_BODY_BYTES)
        return status, body
    finally:
        try:
            conn.close()
        except Exception:
            pass


def check_health_endpoint(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    http_probe=None,
) -> dict:
    """Probe local loopback `/v1/health` and return a strictly public-safe verdict."""
    # Always connect to a literal loopback address (never a hostname, never non-loopback).
    safe_host = host if host in LITERAL_LOOPBACK_HOSTS else DEFAULT_HOST
    try:
        safe_port = int(port)
        if isinstance(port, bool) or not (1 <= safe_port <= 65535):
            raise ValueError
    except (TypeError, ValueError):
        safe_port = DEFAULT_PORT

    probe = http_probe or _default_http_probe
    try:
        status_code, body = probe(safe_host, safe_port, '/v1/health', timeout)
    except (TimeoutError, socket.timeout):
        return {'ok': False, 'http_status': None, 'reason': 'timeout'}
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            return {'ok': False, 'http_status': None, 'reason': 'timeout'}
        return {'ok': False, 'http_status': None, 'reason': 'connection_failed'}
    except (OSError, http.client.HTTPException, ValueError):
        return {'ok': False, 'http_status': None, 'reason': 'connection_failed'}

    if isinstance(status_code, bool) or not isinstance(status_code, int) or not (100 <= status_code <= 599):
        return {'ok': False, 'http_status': None, 'reason': 'unexpected_response'}

    parsed = None
    if isinstance(body, (bytes, bytearray)):
        try:
            decoded = json.loads(body[:MAX_HTTP_BODY_BYTES].decode('utf-8', errors='replace'))
            if isinstance(decoded, dict):
                parsed = decoded
        except ValueError:
            parsed = None

    if status_code == 200:
        if parsed and parsed.get('service') == 'fri-forecastd':
            if parsed.get('status') == 'ok':
                return {'ok': True, 'http_status': 200, 'reason': 'ok'}
            return {'ok': False, 'http_status': 200, 'reason': 'degraded'}
        return {'ok': False, 'http_status': 200, 'reason': 'unexpected_response'}

    if status_code == 401:
        if parsed and parsed.get('error') in ('missing_token', 'missing_jwt'):
            return {'ok': True, 'http_status': 401, 'reason': 'auth_required'}
        return {'ok': False, 'http_status': 401, 'reason': 'unexpected_response'}

    if status_code == 403 and parsed and parsed.get('error') == 'access_not_configured':
        return {'ok': False, 'http_status': 403, 'reason': 'access_not_configured'}

    return {'ok': False, 'http_status': status_code, 'reason': 'unexpected_status'}


def _empty_queue_result(*, ok: bool, integrity_ok: bool, reason: str) -> dict:
    return {
        'ok': ok,
        'integrity_ok': integrity_ok,
        'reason': reason if reason in QUEUE_REASONS else 'unknown',
        'queued': 0,
        'running': 0,
        'pending_approval': 0,
        'stalled_queued': 0,
        'stalled_running': 0,
        'dead_worker_running': 0,
    }


def _is_wal_database(path: Path) -> bool:
    """Return True if `path` has a valid SQLite 3 header configured for WAL mode."""
    with path.open('rb') as handle:
        header = handle.read(20)
    return (
        len(header) >= 20
        and header[:16] == SQLITE_HEADER_MAGIC
        and header[18] == 2
        and header[19] == 2
    )


def _stat_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns)


@contextmanager
def _open_readonly_queue(resolved: Path, *, timeout: float):
    """Yield a read-only SQLite connection without ever creating files in the live dir.

    When a WAL-mode database already has `-wal` or `-shm` sidecars (the normal
    live state while `fri-forecastd`/`fri-forecast-worker` are running or while
    a writer holds an exclusive lock), `?mode=ro` opens it directly without
    calling Python `open()`/`close()` on the DB inode (preserving POSIX fcntl
    lock safety), observes live committed WAL state, and surfaces exclusive locks
    as `db_locked`.

    When neither `-wal` nor `-shm` exists for a WAL-mode database (e.g. cleanly
    closed with no active writers), opening it directly with `?mode=ro` in a
    writable directory would cause SQLite to create `-wal` and `-shm`. Instead
    we copy the unchanged DB into a private temporary directory, verify the live
    file did not change and no sidecars appeared during the copy, and open the
    isolated copy. If a writer starts mid-copy and creates sidecars, we fall
    back to opening the live DB via `?mode=ro`.
    """
    wal = Path(f'{resolved}-wal')
    shm = Path(f'{resolved}-shm')
    use_snapshot = (not wal.exists() and not shm.exists()) and _is_wal_database(resolved)

    if use_snapshot:
        for _ in range(2):
            sig_before = _stat_sig(resolved)
            if sig_before is None:
                raise FileNotFoundError('queue db vanished')
            if sig_before[1] > MAX_SNAPSHOT_DB_BYTES:
                raise OSError('queue db exceeds snapshot copy limit')
            tmp_dir = tempfile.TemporaryDirectory(prefix='fri-service-health-')
            try:
                tmp_db = Path(tmp_dir.name) / 'queue.db'
                shutil.copyfile(resolved, tmp_db)
                if (
                    _stat_sig(resolved) == sig_before
                    and not wal.exists()
                    and not shm.exists()
                ):
                    uri = f'file:{urllib.parse.quote(str(tmp_db), safe="/")}?mode=ro'
                    conn = sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=None)
                    try:
                        yield conn
                    finally:
                        try:
                            if conn.in_transaction:
                                conn.execute('ROLLBACK')
                        except Exception:
                            pass
                        try:
                            conn.close()
                        except Exception:
                            pass
                    return
            finally:
                tmp_dir.cleanup()
            if wal.exists() or shm.exists():
                break

    uri = f'file:{urllib.parse.quote(str(resolved), safe="/")}?mode=ro'
    conn = sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=None)
    try:
        yield conn
    finally:
        try:
            if conn.in_transaction:
                conn.execute('ROLLBACK')
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass


def check_queue(
    db_path: Path,
    *,
    now: datetime | None = None,
    pid_alive=None,
    dead_worker_grace_seconds: float = DEAD_WORKER_GRACE_SECONDS,
    stalled_queued_seconds: float = STALLED_QUEUED_SECONDS,
    stalled_running_seconds: float = STALLED_RUNNING_SECONDS,
    sqlite_timeout: float = SQLITE_TIMEOUT_SECONDS,
    _after_counts_hook=None,
) -> dict:
    """Read-only, single-snapshot SQLite integrity, counts, and stall check for `queue.db`.

    Never creates or modifies files in the live queue directory and pins all
    queries inside one read transaction (`BEGIN DEFERRED` with `query_only=ON`).
    """
    now = now or datetime.now(timezone.utc)
    is_alive = pid_alive or _pid_is_alive
    try:
        path = Path(db_path).expanduser()
        is_file = path.is_file()
    except OSError:
        return _empty_queue_result(ok=False, integrity_ok=False, reason='db_error')
    if not is_file:
        return _empty_queue_result(ok=False, integrity_ok=False, reason='missing_db')
    try:
        resolved = path.resolve()
    except OSError:
        return _empty_queue_result(ok=False, integrity_ok=False, reason='db_error')

    try:
        with _open_readonly_queue(resolved, timeout=sqlite_timeout) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA query_only = ON')
            conn.execute('BEGIN DEFERRED')

            qc = conn.execute('PRAGMA quick_check(1)').fetchall()
            if not qc or str(qc[0][0]).lower() != 'ok':
                return _empty_queue_result(ok=False, integrity_ok=False, reason='db_corrupt')

            counts = {'queued': 0, 'running': 0, 'pending_approval': 0}
            for row in conn.execute('SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status').fetchall():
                st = row['status']
                if st in counts:
                    counts[st] = max(0, int(row['cnt']))

            if _after_counts_hook is not None:
                _after_counts_hook()

            dead_worker_running = 0
            stalled_running = 0
            running_rows = conn.execute(
                "SELECT created_at, started_at, worker_pid FROM jobs WHERE status = 'running'"
            ).fetchall()
            for row in running_rows:
                ref_at = _parse_iso_utc(row['started_at']) or _parse_iso_utc(row['created_at'])
                worker_pid = row['worker_pid']
                if ref_at is None:
                    if not is_alive(worker_pid):
                        dead_worker_running += 1
                    continue
                age = (now - ref_at).total_seconds()
                if age >= dead_worker_grace_seconds and not is_alive(worker_pid):
                    dead_worker_running += 1
                if age >= stalled_running_seconds:
                    stalled_running += 1

            stalled_queued = 0
            if counts['running'] == 0 and counts['queued'] > 0:
                has_approvals = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_approvals'"
                ).fetchone() is not None
                if has_approvals:
                    queued_rows = conn.execute(
                        """
                        SELECT j.created_at AS created_at, a.decided_at AS decided_at
                        FROM jobs j
                        LEFT JOIN job_approvals a ON a.job_id = j.job_id
                        WHERE j.status = 'queued'
                        """
                    ).fetchall()
                else:
                    queued_rows = conn.execute(
                        "SELECT created_at, NULL AS decided_at FROM jobs WHERE status = 'queued'"
                    ).fetchall()
                for row in queued_rows:
                    queued_at = _parse_iso_utc(row['created_at'])
                    decided_raw = row['decided_at']
                    if (
                        isinstance(decided_raw, (int, float))
                        and not isinstance(decided_raw, bool)
                        and math.isfinite(decided_raw)
                    ):
                        try:
                            decided_dt = datetime.fromtimestamp(float(decided_raw), timezone.utc)
                        except (OverflowError, OSError, ValueError):
                            decided_dt = None
                        if decided_dt is not None and (queued_at is None or decided_dt > queued_at):
                            queued_at = decided_dt
                    if queued_at is not None and (now - queued_at).total_seconds() >= stalled_queued_seconds:
                        stalled_queued += 1

            if dead_worker_running > 0:
                ok, reason = False, 'dead_worker_running'
            elif stalled_queued > 0:
                ok, reason = False, 'stalled_queued'
            elif stalled_running > 0:
                ok, reason = False, 'stalled_running'
            else:
                ok, reason = True, 'ok'

            return {
                'ok': ok,
                'integrity_ok': True,
                'reason': reason,
                'queued': counts['queued'],
                'running': counts['running'],
                'pending_approval': counts['pending_approval'],
                'stalled_queued': stalled_queued,
                'stalled_running': stalled_running,
                'dead_worker_running': dead_worker_running,
            }
    except sqlite3.DatabaseError as exc:
        msg = str(exc).lower()
        if any(tok in msg for tok in ('malformed', 'corrupt', 'not a database', 'file is encrypted')):
            return _empty_queue_result(ok=False, integrity_ok=False, reason='db_corrupt')
        if any(tok in msg for tok in ('locked', 'busy')):
            return _empty_queue_result(ok=False, integrity_ok=False, reason='db_locked')
        if any(tok in msg for tok in ('no such table', 'no such column')):
            return _empty_queue_result(ok=False, integrity_ok=True, reason='schema_error')
        return _empty_queue_result(ok=False, integrity_ok=False, reason='db_error')
    except OSError:
        return _empty_queue_result(ok=False, integrity_ok=False, reason='db_error')


def collect_service_health(
    *,
    config_path: str | Path = DEFAULT_SERVICE_CONFIG,
    now: datetime | None = None,
    run=subprocess.run,
    http_probe=None,
    pid_alive=None,
) -> dict:
    """Collect a public-safe health summary for the forecast-prod service layer."""
    try:
        cfg_path = Path(config_path)
        is_file = cfg_path.is_file()
    except OSError:
        return {'ok': False, 'config_error': 'unreadable_config'}
    if not is_file:
        return {'ok': False, 'config_error': 'missing_config'}
    try:
        raw_cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
    except OSError:
        return {'ok': False, 'config_error': 'unreadable_config'}
    except ValueError:
        return {'ok': False, 'config_error': 'invalid_config'}
    if not isinstance(raw_cfg, dict):
        return {'ok': False, 'config_error': 'invalid_config'}

    raw_host = raw_cfg.get('host')
    host = raw_host.strip() if isinstance(raw_host, str) and raw_host.strip() else DEFAULT_HOST
    port = raw_cfg.get('port', DEFAULT_PORT)
    raw_jobs_dir = raw_cfg.get('jobs_dir')
    jobs_dir = Path(raw_jobs_dir) if isinstance(raw_jobs_dir, str) and raw_jobs_dir.strip() else DEFAULT_JOBS_DIR
    raw_db = raw_cfg.get('db')
    db_path = Path(raw_db) if isinstance(raw_db, str) and raw_db.strip() else (jobs_dir / 'queue.db')

    units = check_units(run=run)
    health_endpoint = check_health_endpoint(host=host, port=port, http_probe=http_probe)
    queue = check_queue(db_path, now=now, pid_alive=pid_alive)

    overall_ok = (
        all(info.get('ok') is True for info in units.values())
        and health_endpoint.get('ok') is True
        and queue.get('ok') is True
    )
    return {
        'ok': overall_ok,
        'units': units,
        'health_endpoint': health_endpoint,
        'queue': queue,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--config', default=os.environ.get('FRI_FORECAST_SERVICE_CONFIG', str(DEFAULT_SERVICE_CONFIG)))
    args = parser.parse_args(argv)
    result = collect_service_health(config_path=args.config)
    print(json.dumps(result, indent=2))
    return 0 if result.get('ok') is True else 1


if __name__ == '__main__':
    sys.exit(main())
