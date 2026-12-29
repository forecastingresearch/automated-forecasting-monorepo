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
   `queued` jobs while idle, and excessively long `running` jobs. Live file
   reads and lock checks run in an isolated child process into a private
   temporary directory so the live queue directory and live db/`-wal`/`-shm`
   files are never created, deleted, or modified, and same-process POSIX
   `fcntl` locks on the live database are never released.

Standard library only. All output fields are strictly allow-listed, bounded,
and public-safe: no secrets, emails, job IDs, prompts, file paths, or raw
stderr/exception strings are ever emitted.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None
import http.client
import json
import math
import os
from pathlib import Path
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import time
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
MAX_QUEUE_COUNT = 1_000_000
MAX_SNAPSHOT_DB_BYTES = 256 * 1024 * 1024

QUEUE_COUNT_FIELDS = (
    'queued',
    'running',
    'pending_approval',
    'stalled_queued',
    'stalled_running',
    'dead_worker_running',
)

# SQLite POSIX fcntl lock byte offsets (from SQLite os_unix.c).
SQLITE_PENDING_BYTE = 0x40000000
SQLITE_SHARED_FIRST = 0x40000002
SQLITE_SHARED_SIZE = 510
# SQLite unix-shm WAL lock bytes: 120=WRITE, 121=CKPT, 122=RECOVER, 123..127=READ(0..4).
SQLITE_SHM_CKPT_LOCK = 121
SQLITE_SHM_LOCK_SPAN = 2  # CKPT_LOCK (121) + RECOVER_LOCK (122)
SQLITE_WAL_MAGIC_LE = 0x377F0682
SQLITE_WAL_MAGIC_BE = 0x377F0683
SQLITE_WAL_VERSION = 3007000
SQLITE_WAL_HEADER_SIZE = 32
SQLITE_WAL_FRAME_HEADER_SIZE = 24
SQLITE_WALINDEX_HEADER_SIZE = 48
SQLITE_WALINDEX_TOTAL_HEADER_SIZE = 136  # 2 * 48-byte WalIndexHdr + 40-byte WalCkptInfo
SNAPSHOT_COPY_CHUNK = 65536
SNAPSHOT_RETRY_SLEEP_SECONDS = 0.015
SNAPSHOT_RETRY_MAX_SLEEP_SECONDS = 0.10
SNAPSHOT_SUBPROCESS_GRACE_SECONDS = 0.75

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


class _SnapshotRetry(Exception):
    """Internal signal to release live descriptors, discard partial copies, and retry within budget."""

    def __init__(self, status: str = 'locked', *, allow_race_retry: bool = False) -> None:
        super().__init__(status)
        self.status = status if status in ('locked', 'error') else 'locked'
        self.allow_race_retry = allow_race_retry


def _open_ro_if_exists(path: Path) -> int | None:
    """Open `path` strictly read-only without blocking, following symlinks, or updating atime."""
    base_flags = (
        os.O_RDONLY
        | getattr(os, 'O_CLOEXEC', 0)
        | getattr(os, 'O_NONBLOCK', 0)
        | getattr(os, 'O_NOFOLLOW', 0)
    )
    noatime_flag = getattr(os, 'O_NOATIME', 0)
    try:
        fd = os.open(str(path), base_flags | noatime_flag)
    except FileNotFoundError:
        return None
    except PermissionError as exc:
        if noatime_flag and exc.errno == errno.EPERM:
            try:
                fd = os.open(str(path), base_flags)
            except FileNotFoundError:
                return None
        else:
            raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError('not a regular file')
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return fd


def _file_sig(path: Path, fd: int | None, header_bytes: int) -> tuple | None:
    """Return a consistency signature for `path` without opening any new fd or following symlinks."""
    if fd is None:
        try:
            os.lstat(path)
        except FileNotFoundError:
            return None
        return ('appeared',)
    fst = os.fstat(fd)
    try:
        pst = os.lstat(path)
    except FileNotFoundError:
        return ('vanished',)
    if not stat.S_ISREG(pst.st_mode) or (pst.st_dev, pst.st_ino) != (fst.st_dev, fst.st_ino):
        return ('replaced',)
    hdr = os.pread(fd, header_bytes, 0) if header_bytes > 0 else b''
    return (fst.st_dev, fst.st_ino, fst.st_size, fst.st_mtime_ns, fst.st_ctime_ns, hdr)


def _wal_checksum(
    data: bytes,
    *,
    native: bool,
    big_endian: bool = False,
    s1: int = 0,
    s2: int = 0,
) -> tuple[int, int]:
    """Compute SQLite's cumulative WAL / WAL-index checksum over 8-byte aligned bytes."""
    if len(data) % 8 != 0:
        raise ValueError('checksum input must be 8-byte aligned')
    fmt = '=2I' if native else ('>2I' if big_endian else '<2I')
    for off in range(0, len(data), 8):
        x0, x1 = struct.unpack_from(fmt, data, off)
        s1 = (s1 + x0 + s2) & 0xFFFFFFFF
        s2 = (s2 + x1 + s1) & 0xFFFFFFFF
    return s1, s2


def _is_valid_sqlite_page_size(page_size: int) -> bool:
    return 512 <= page_size <= 65536 and (page_size & (page_size - 1)) == 0


def _parse_shm_wal_index_header(shm_bytes: bytes) -> tuple[str, dict | None]:
    """Parse and validate SQLite's dual 48-byte `WalIndexHdr` copies from `-shm`."""
    if len(shm_bytes) < 2 * SQLITE_WALINDEX_HEADER_SIZE:
        return 'uninitialized', None
    hdr1 = shm_bytes[:SQLITE_WALINDEX_HEADER_SIZE]
    hdr2 = shm_bytes[SQLITE_WALINDEX_HEADER_SIZE:2 * SQLITE_WALINDEX_HEADER_SIZE]
    if hdr1 != hdr2:
        return 'torn', None
    (
        i_version,
        _unused,
        i_change,
        is_init,
        big_end_cksum,
        sz_page_raw,
        mx_frame,
        n_page,
        fc0,
        fc1,
        _sa0,
        _sa1,
        ck0,
        ck1,
    ) = struct.unpack('=3IBBH8I', hdr1)
    if is_init == 0:
        return 'uninitialized', None
    if is_init != 1 or i_version != SQLITE_WAL_VERSION or big_end_cksum not in (0, 1):
        return 'invalid', None
    page_size = 65536 if sz_page_raw == 1 else sz_page_raw
    if mx_frame == 0:
        if page_size != 0 and not _is_valid_sqlite_page_size(page_size):
            return 'invalid', None
    else:
        if not _is_valid_sqlite_page_size(page_size) or n_page == 0:
            return 'invalid', None
    if _wal_checksum(hdr1[:40], native=True) != (ck0, ck1):
        return 'invalid', None
    return 'ok', {
        'i_change': i_change,
        'big_end_cksum': big_end_cksum,
        'page_size': page_size,
        'mx_frame': mx_frame,
        'n_page': n_page,
        'frame_cksum': (fc0, fc1),
        'salt_bytes': hdr1[32:40],
    }


def _parse_wal_header(wal_hdr: bytes) -> dict | None:
    """Parse and validate SQLite's 32-byte WAL file header."""
    if len(wal_hdr) < SQLITE_WAL_HEADER_SIZE:
        return None
    magic, version, page_size, ckpt_seq = struct.unpack('>4I', wal_hdr[:16])
    if magic not in (SQLITE_WAL_MAGIC_LE, SQLITE_WAL_MAGIC_BE):
        return None
    if version != SQLITE_WAL_VERSION or not _is_valid_sqlite_page_size(page_size):
        return None
    big_end = magic == SQLITE_WAL_MAGIC_BE
    ck0, ck1 = struct.unpack('>2I', wal_hdr[24:32])
    if _wal_checksum(wal_hdr[:24], native=False, big_endian=big_end) != (ck0, ck1):
        return None
    return {
        'big_end_cksum': 1 if big_end else 0,
        'page_size': page_size,
        'ckpt_seq': ckpt_seq,
        'salt_bytes': wal_hdr[16:24],
    }


def _resolve_wal_copy_plan(
    shm_sig: tuple | None,
    wal_fd: int | None,
    wal_sig: tuple | None,
) -> tuple[str, int | None, tuple[int, bytes] | None]:
    """Determine how many bytes of `-wal` are committed according to live `-shm`.

    Returns `(status, wal_copy_limit, frame_check)`:
    - When no `-shm` exists (hot WAL without `-shm`), returns `('ok', None, None)`
      so the full `-wal` is copied and SQLite recovers valid checksummed frames.
    - When a valid initialized `-shm` exists with `mxFrame == 0`, returns
      `('ok', 0, None)` so `-wal` is omitted and uncommitted frames cannot replay.
    - When `-shm` is transiently torn or uninitialized (e.g., while a connection
      is initializing/resetting `-shm`) AND `-wal` is absent or 0 bytes, there
      are no committed or uncommitted WAL frames to include or exclude; with
      shared locks held on `queue.db` and `-shm` CKPT/RECOVER bytes, returns
      `('ok', 0, None)` to avoid false `db_locked` livelocks.
    - When a valid initialized `-shm` exists with `mxFrame > 0`, validates the
      WAL header salt/checksum/page-size and commit frame `mxFrame` header, and
      bounds the `-wal` copy to `32 + mxFrame * (24 + page_size)` bytes.
    - When `-shm` is invalid, inconsistent with `-wal`, or torn/uninitialized
      with a non-empty `-wal`, returns `'retry_locked'` or `'retry_error'` so
      the caller retries within its budget and fails safely rather than
      exposing uncommitted frames.
    """
    if shm_sig is None:
        return 'ok', None, None

    shm_state, shm_hdr = _parse_shm_wal_index_header(shm_sig[5])
    if shm_state in ('torn', 'uninitialized'):
        if wal_fd is None or (wal_sig is not None and len(wal_sig) >= 3 and wal_sig[2] == 0):
            return 'ok', 0, None
        return 'retry_locked', None, None
    if shm_state != 'ok' or shm_hdr is None:
        return 'retry_error', None, None

    mx_frame = shm_hdr['mx_frame']
    if mx_frame == 0:
        return 'ok', 0, None

    if wal_fd is None or wal_sig is None:
        return 'retry_locked', None, None
    wal_info = _parse_wal_header(wal_sig[5])
    if wal_info is None:
        return 'retry_locked', None, None
    if (
        wal_info['big_end_cksum'] != shm_hdr['big_end_cksum']
        or wal_info['page_size'] != shm_hdr['page_size']
        or wal_info['salt_bytes'] != shm_hdr['salt_bytes']
    ):
        return 'retry_locked', None, None

    page_size = shm_hdr['page_size']
    frame_size = SQLITE_WAL_FRAME_HEADER_SIZE + page_size
    wal_bound = SQLITE_WAL_HEADER_SIZE + mx_frame * frame_size
    if wal_sig[2] < wal_bound:
        return 'retry_locked', None, None

    frame_off = SQLITE_WAL_HEADER_SIZE + (mx_frame - 1) * frame_size
    try:
        frame_hdr = os.pread(wal_fd, SQLITE_WAL_FRAME_HEADER_SIZE, frame_off)
    except OSError:
        return 'retry_error', None, None
    if len(frame_hdr) != SQLITE_WAL_FRAME_HEADER_SIZE:
        return 'retry_locked', None, None
    f_pgno, f_dbsize = struct.unpack('>2I', frame_hdr[:8])
    f_salt = frame_hdr[8:16]
    f_ck = struct.unpack('>2I', frame_hdr[16:24])
    if (
        f_pgno == 0
        or f_dbsize != shm_hdr['n_page']
        or f_salt != shm_hdr['salt_bytes']
        or f_ck != shm_hdr['frame_cksum']
    ):
        return 'retry_locked', None, None

    return 'ok', wal_bound, (frame_off, frame_hdr)


def _path_is_same_or_inside(candidate_real: Path, live_real: Path, live_id: tuple[int, int] | None) -> bool:
    """Return True if `candidate_real` equals or lies inside `live_real` (by path or dev/ino)."""
    if candidate_real == live_real or live_real in candidate_real.parents:
        return True
    if live_id is None:
        return False
    cur = candidate_real
    while True:
        try:
            st = os.stat(cur)
        except OSError:
            return True
        if (st.st_dev, st.st_ino) == live_id:
            return True
        parent = cur.parent
        if parent == cur:
            return False
        cur = parent


def _select_safe_scratch_base(live_dir: Path) -> str:
    """Return a writable temp base dir guaranteed not to resolve to or inside `live_dir`."""
    live_real = Path(os.path.realpath(live_dir))
    live_st = os.stat(live_real)
    live_id = (live_st.st_dev, live_st.st_ino)

    raw_candidates: list[str] = []
    for env_name in ('TMPDIR', 'TEMP', 'TMP'):
        val = os.environ.get(env_name)
        if val:
            raw_candidates.append(val)
    if tempfile.tempdir:
        raw_candidates.append(str(tempfile.tempdir))
    raw_candidates.extend(['/tmp', '/var/tmp', '/usr/tmp'])

    seen: set[Path] = set()
    for raw in raw_candidates:
        try:
            cand_real = Path(os.path.realpath(raw))
        except OSError:
            continue
        if cand_real in seen:
            continue
        seen.add(cand_real)
        try:
            st = os.stat(cand_real)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        if not os.access(cand_real, os.W_OK | os.X_OK):
            continue
        if _path_is_same_or_inside(cand_real, live_real, live_id):
            continue
        return str(cand_real)

    raise OSError('no safe scratch directory outside live queue directory')


def _validate_and_open_dst_dir(db_path: Path, dst_dir: Path) -> int:
    """Open `dst_dir` strictly as an empty, non-symlink dir that cannot overlap `db_path`'s dir."""
    dst_lst = os.lstat(dst_dir)
    if not stat.S_ISDIR(dst_lst.st_mode):
        raise ValueError('snapshot destination must be a non-symlink directory')

    dir_flags = (
        os.O_RDONLY
        | getattr(os, 'O_DIRECTORY', 0)
        | getattr(os, 'O_NOFOLLOW', 0)
        | getattr(os, 'O_CLOEXEC', 0)
    )
    dst_dir_fd = os.open(str(dst_dir), dir_flags)
    try:
        dst_st = os.fstat(dst_dir_fd)
        if not stat.S_ISDIR(dst_st.st_mode) or (dst_st.st_dev, dst_st.st_ino) != (dst_lst.st_dev, dst_lst.st_ino):
            raise ValueError('snapshot destination changed during validation')
        dst_id = (dst_st.st_dev, dst_st.st_ino)
        dst_real = Path(os.path.realpath(dst_dir))

        src_dirs = [db_path.parent]
        try:
            real_db_parent = Path(os.path.realpath(db_path)).parent
            if real_db_parent not in src_dirs:
                src_dirs.append(real_db_parent)
        except OSError:
            pass

        for src_dir in src_dirs:
            src_real = Path(os.path.realpath(src_dir))
            try:
                src_st = os.stat(src_real)
                src_id: tuple[int, int] | None = (src_st.st_dev, src_st.st_ino)
            except OSError:
                src_id = None
            if (src_id is not None and dst_id == src_id) or _path_is_same_or_inside(dst_real, src_real, src_id):
                raise ValueError('snapshot destination overlaps source directory')

        if os.listdir(dst_dir_fd):
            raise ValueError('snapshot destination directory must be empty')
    except Exception:
        try:
            os.close(dst_dir_fd)
        except OSError:
            pass
        raise
    return dst_dir_fd


def _copy_fd_to_dir(
    src_fd: int,
    dst_dir_fd: int,
    filename: str,
    remaining_bytes: int,
    created_files: list[tuple[str, int, int]],
    *,
    exact_bytes: int | None = None,
) -> int:
    """Copy `src_fd` from offset 0 into a brand-new mode-0600 file inside `dst_dir_fd`."""
    if exact_bytes is not None and exact_bytes > remaining_bytes:
        raise OSError('queue snapshot exceeds size limit')
    dst_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, 'O_NOFOLLOW', 0)
        | getattr(os, 'O_CLOEXEC', 0)
    )
    dst_fd = os.open(filename, dst_flags, 0o600, dir_fd=dst_dir_fd)
    written = 0
    try:
        dst_st = os.fstat(dst_fd)
        created_files.append((filename, dst_st.st_dev, dst_st.st_ino))
        while True:
            if exact_bytes is not None:
                if written >= exact_bytes:
                    break
                to_read = min(SNAPSHOT_COPY_CHUNK, exact_bytes - written)
            else:
                to_read = SNAPSHOT_COPY_CHUNK
            chunk = os.pread(src_fd, to_read, written)
            if not chunk:
                if exact_bytes is not None and written < exact_bytes:
                    raise _SnapshotRetry('locked', allow_race_retry=True)
                break
            written += len(chunk)
            if written > remaining_bytes:
                raise OSError('queue snapshot exceeds size limit')
            view = memoryview(chunk)
            sent = 0
            while sent < len(chunk):
                sent += os.write(dst_fd, view[sent:])
    finally:
        os.close(dst_fd)
    return written


def _cleanup_created_files(dst_dir_fd: int, created_files: list[tuple[str, int, int]]) -> None:
    """Unlink only the exact destination files created during the current copy attempt."""
    for name, expected_dev, expected_ino in reversed(created_files):
        try:
            st = os.lstat(name, dir_fd=dst_dir_fd)
            if (st.st_dev, st.st_ino) == (expected_dev, expected_ino):
                os.unlink(name, dir_fd=dst_dir_fd)
        except OSError:
            pass
    created_files.clear()


def _sleep_until_retry(deadline: float, attempt: int = 1) -> None:
    remaining = deadline - time.monotonic()
    if remaining > 0:
        step = min(
            SNAPSHOT_RETRY_SLEEP_SECONDS * (2 ** min(max(attempt - 1, 0), 3)),
            SNAPSHOT_RETRY_MAX_SLEEP_SECONDS,
        )
        time.sleep(min(step, remaining))


def _capture_queue_snapshot(
    db_path: Path,
    dst_dir: Path,
    *,
    timeout: float,
    max_bytes: int = MAX_SNAPSHOT_DB_BYTES,
    _before_sidecar_open_hook=None,
) -> dict:
    """Capture a consistent, read-only snapshot of `db_path` (plus bounded `-wal`/`-journal`) into `dst_dir`.

    Never writes to or creates files in `db_path.parent`, never mutates `-wal`
    or `-shm`, honors SQLite's published `mxFrame` commit boundary in `-shm`,
    rejects symlinks/FIFOs and overlapping or non-empty destinations, and
    participates in SQLite's POSIX `fcntl` shared-read locking so exclusive
    locks surface as `locked` and checkpoints/closes cannot race a copy.
    Must be invoked from a separate child process so closing fds never releases
    POSIX `fcntl` locks held by the caller process.
    """
    if max_bytes <= 0 or not math.isfinite(timeout) or timeout < 0:
        return {'status': 'error'}
    try:
        dst_dir_fd = _validate_and_open_dst_dir(db_path, dst_dir)
    except (OSError, ValueError):
        return {'status': 'error'}

    wal_path = Path(f'{db_path}-wal')
    shm_path = Path(f'{db_path}-shm')
    journal_path = Path(f'{db_path}-journal')

    deadline = time.monotonic() + float(timeout)
    last_status = 'locked'
    attempt = 0
    race_retries = 0
    created_files: list[tuple[str, int, int]] = []

    try:
        while attempt == 0 or time.monotonic() < deadline or race_retries > 0:
            attempt += 1
            if race_retries > 0:
                race_retries -= 1
            db_fd = wal_fd = shm_fd = journal_fd = None
            try:
                try:
                    try:
                        db_fd = _open_ro_if_exists(db_path)
                    except OSError:
                        return {'status': 'error'}
                    if db_fd is None:
                        return {'status': 'missing'}

                    if fcntl is not None:
                        try:
                            fcntl.lockf(db_fd, fcntl.LOCK_SH | fcntl.LOCK_NB, 1, SQLITE_PENDING_BYTE, os.SEEK_SET)
                            fcntl.lockf(db_fd, fcntl.LOCK_UN, 1, SQLITE_PENDING_BYTE, os.SEEK_SET)
                            fcntl.lockf(db_fd, fcntl.LOCK_SH | fcntl.LOCK_NB, SQLITE_SHARED_SIZE, SQLITE_SHARED_FIRST, os.SEEK_SET)
                        except BlockingIOError:
                            raise _SnapshotRetry('locked')
                        except OSError:
                            return {'status': 'error'}

                    if _before_sidecar_open_hook is not None:
                        _before_sidecar_open_hook()

                    try:
                        wal_fd = _open_ro_if_exists(wal_path)
                        shm_fd = _open_ro_if_exists(shm_path)
                        journal_fd = _open_ro_if_exists(journal_path)
                    except OSError:
                        return {'status': 'error'}

                    if shm_fd is not None and fcntl is not None:
                        try:
                            fcntl.lockf(shm_fd, fcntl.LOCK_SH | fcntl.LOCK_NB, SQLITE_SHM_LOCK_SPAN, SQLITE_SHM_CKPT_LOCK, os.SEEK_SET)
                        except BlockingIOError:
                            raise _SnapshotRetry('locked')
                        except OSError:
                            return {'status': 'error'}

                    try:
                        sig_before = (
                            _file_sig(db_path, db_fd, 100),
                            _file_sig(wal_path, wal_fd, SQLITE_WAL_HEADER_SIZE),
                            _file_sig(shm_path, shm_fd, SQLITE_WALINDEX_TOTAL_HEADER_SIZE),
                            _file_sig(journal_path, journal_fd, 28),
                        )
                    except OSError:
                        return {'status': 'error'}

                    if any(isinstance(s, tuple) and len(s) == 1 for s in sig_before):
                        raise _SnapshotRetry('locked', allow_race_retry=True)

                    wal_plan_status, wal_copy_limit, frame_check = _resolve_wal_copy_plan(
                        sig_before[2], wal_fd, sig_before[1],
                    )
                    if wal_plan_status != 'ok':
                        raise _SnapshotRetry('locked' if wal_plan_status == 'retry_locked' else 'error')

                    if wal_fd is None or wal_copy_limit == 0:
                        wal_bytes_planned = 0
                    elif wal_copy_limit is not None:
                        wal_bytes_planned = wal_copy_limit
                    else:
                        wal_bytes_planned = sig_before[1][2] if sig_before[1] is not None else 0

                    total_size = (
                        sig_before[0][2]
                        + wal_bytes_planned
                        + (sig_before[3][2] if sig_before[3] is not None else 0)
                    )
                    if total_size > max_bytes:
                        return {'status': 'error'}

                    _cleanup_created_files(dst_dir_fd, created_files)
                    try:
                        remaining = max_bytes
                        remaining -= _copy_fd_to_dir(db_fd, dst_dir_fd, 'queue.db', remaining, created_files)
                        if wal_fd is not None and wal_copy_limit != 0:
                            remaining -= _copy_fd_to_dir(
                                wal_fd,
                                dst_dir_fd,
                                'queue.db-wal',
                                remaining,
                                created_files,
                                exact_bytes=wal_copy_limit,
                            )
                        if journal_fd is not None:
                            remaining -= _copy_fd_to_dir(
                                journal_fd, dst_dir_fd, 'queue.db-journal', remaining, created_files,
                            )
                    except _SnapshotRetry:
                        raise _SnapshotRetry('locked', allow_race_retry=True)
                    except OSError:
                        _cleanup_created_files(dst_dir_fd, created_files)
                        return {'status': 'error'}

                    try:
                        sig_after = (
                            _file_sig(db_path, db_fd, 100),
                            _file_sig(wal_path, wal_fd, SQLITE_WAL_HEADER_SIZE),
                            _file_sig(shm_path, shm_fd, SQLITE_WALINDEX_TOTAL_HEADER_SIZE),
                            _file_sig(journal_path, journal_fd, 28),
                        )
                        frame_unchanged = True
                        if frame_check is not None and wal_fd is not None:
                            frame_off, expected_frame_hdr = frame_check
                            frame_unchanged = (
                                os.pread(wal_fd, SQLITE_WAL_FRAME_HEADER_SIZE, frame_off) == expected_frame_hdr
                            )
                    except OSError:
                        _cleanup_created_files(dst_dir_fd, created_files)
                        return {'status': 'error'}

                    if sig_before == sig_after and frame_unchanged:
                        return {'status': 'ok'}

                    raise _SnapshotRetry('locked', allow_race_retry=True)
                finally:
                    for fd in (journal_fd, shm_fd, wal_fd, db_fd):
                        if fd is not None:
                            try:
                                os.close(fd)
                            except OSError:
                                pass
            except _SnapshotRetry as retry:
                _cleanup_created_files(dst_dir_fd, created_files)
                last_status = retry.status
                if retry.allow_race_retry and attempt == 1:
                    race_retries = 1
                _sleep_until_retry(deadline, attempt)
                continue

        _cleanup_created_files(dst_dir_fd, created_files)
        return {'status': last_status}
    finally:
        try:
            os.close(dst_dir_fd)
        except OSError:
            pass


def _snapshot_queue_main(argv: list[str]) -> int:
    try:
        db_path = Path(argv[0])
        dst_dir = Path(argv[1])
        timeout = float(argv[2])
        max_bytes = int(argv[3])
        if max_bytes <= 0 or not math.isfinite(timeout) or timeout < 0:
            raise ValueError('invalid snapshot arguments')
        result = _capture_queue_snapshot(db_path, dst_dir, timeout=timeout, max_bytes=max_bytes)
    except Exception:
        result = {'status': 'error'}
    print(json.dumps(result))
    return 0


def _snapshot_queue_in_subprocess(resolved: Path, dst_dir: Path, *, timeout: float) -> str:
    """Run `_capture_queue_snapshot` in an isolated child process.

    Running all live-inode `open()`/`close()` and `fcntl` lock probes in a child
    process guarantees that any POSIX `fcntl` locks held by the calling process
    on `resolved` or its `-shm` sidecar can never be released.
    """
    raw_timeout = float(timeout)
    if not math.isfinite(raw_timeout) or raw_timeout < 0:
        raise ValueError('invalid snapshot timeout')
    safe_timeout = raw_timeout
    proc = subprocess.run(
        [
            sys.executable,
            '-I',
            '-S',
            str(Path(__file__).resolve()),
            '--_snapshot-queue',
            str(resolved),
            str(dst_dir),
            str(safe_timeout),
            str(MAX_SNAPSHOT_DB_BYTES),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=safe_timeout + SNAPSHOT_SUBPROCESS_GRACE_SECONDS,
    )
    if proc.returncode != 0:
        return 'error'
    payload = json.loads((proc.stdout or '').strip())
    if not isinstance(payload, dict) or not isinstance(payload.get('status'), str):
        return 'error'
    return payload['status']


@contextmanager
def _open_readonly_queue(resolved: Path, *, timeout: float):
    """Yield a SQLite connection to an isolated private snapshot of `resolved`.

    The live queue directory and live db/`-wal`/`-shm`/`-journal` files are never
    written to, created, deleted, or opened by SQLite, and live file descriptors
    are opened only inside a short-lived child process so same-process POSIX
    `fcntl` locks on the live DB inode are never released.
    """
    safe_base = _select_safe_scratch_base(resolved.parent)
    with tempfile.TemporaryDirectory(prefix='fri-service-health-', dir=safe_base) as tmp_name:
        tmp_dir = Path(tmp_name)
        status = _snapshot_queue_in_subprocess(resolved, tmp_dir, timeout=timeout)
        if status == 'missing':
            raise FileNotFoundError('queue db vanished')
        if status == 'locked':
            raise sqlite3.OperationalError('database is locked')
        if status != 'ok':
            raise OSError('queue snapshot failed')

        tmp_db = tmp_dir / 'queue.db'
        # Open the private temp copy in read-write mode so SQLite can recover an
        # unindexed `-wal` (without `-shm`) or a hot rollback `-journal` strictly
        # inside `tmp_dir`; `check_queue` immediately enforces `PRAGMA query_only=ON`.
        uri = f'file:{urllib.parse.quote(str(tmp_db), safe="/")}?mode=rw'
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


def _cap_queue_counts(raw_counts: dict[str, int]) -> tuple[dict[str, int], list[str]]:
    """Bound queue counters to `MAX_QUEUE_COUNT` and report any overflowed fields."""
    bounded: dict[str, int] = {}
    capped: list[str] = []
    for field in QUEUE_COUNT_FIELDS:
        val = max(0, int(raw_counts[field]))
        if val > MAX_QUEUE_COUNT:
            bounded[field] = MAX_QUEUE_COUNT
            capped.append(field)
        else:
            bounded[field] = val
    return bounded, capped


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
    _before_snapshot_hook=None,
) -> dict:
    """Read-only, single-snapshot SQLite integrity, counts, and stall check for `queue.db`.

    Never creates or modifies files in the live queue directory, never opens the
    live DB inode in the calling process, and pins all queries inside one read
    transaction (`BEGIN DEFERRED` with `query_only=ON`) on an isolated snapshot.
    """
    now = now or datetime.now(timezone.utc)
    is_alive = pid_alive or _pid_is_alive
    try:
        path = Path(db_path).expanduser()
        lst = os.lstat(path)
    except FileNotFoundError:
        return _empty_queue_result(ok=False, integrity_ok=False, reason='missing_db')
    except OSError:
        return _empty_queue_result(ok=False, integrity_ok=False, reason='db_error')
    if not stat.S_ISREG(lst.st_mode):
        return _empty_queue_result(ok=False, integrity_ok=False, reason='db_error')
    try:
        resolved = path.parent.resolve(strict=True) / path.name
    except OSError:
        return _empty_queue_result(ok=False, integrity_ok=False, reason='db_error')

    if _before_snapshot_hook is not None:
        _before_snapshot_hook()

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

            bounded, capped_fields = _cap_queue_counts({
                'queued': counts['queued'],
                'running': counts['running'],
                'pending_approval': counts['pending_approval'],
                'stalled_queued': stalled_queued,
                'stalled_running': stalled_running,
                'dead_worker_running': dead_worker_running,
            })

            if bounded['dead_worker_running'] > 0:
                ok, reason = False, 'dead_worker_running'
            elif bounded['stalled_queued'] > 0:
                ok, reason = False, 'stalled_queued'
            elif bounded['stalled_running'] > 0:
                ok, reason = False, 'stalled_running'
            else:
                ok, reason = True, 'ok'

            result = {
                'ok': ok,
                'integrity_ok': True,
                'reason': reason,
                'queued': bounded['queued'],
                'running': bounded['running'],
                'pending_approval': bounded['pending_approval'],
                'stalled_queued': bounded['stalled_queued'],
                'stalled_running': bounded['stalled_running'],
                'dead_worker_running': bounded['dead_worker_running'],
            }
            if capped_fields:
                result['capped_counts'] = capped_fields
            return result
    except FileNotFoundError:
        return _empty_queue_result(ok=False, integrity_ok=False, reason='missing_db')
    except sqlite3.DatabaseError as exc:
        msg = str(exc).lower()
        if any(tok in msg for tok in ('malformed', 'corrupt', 'not a database', 'file is encrypted')):
            return _empty_queue_result(ok=False, integrity_ok=False, reason='db_corrupt')
        if any(tok in msg for tok in ('locked', 'busy')):
            return _empty_queue_result(ok=False, integrity_ok=False, reason='db_locked')
        if any(tok in msg for tok in ('no such table', 'no such column')):
            return _empty_queue_result(ok=False, integrity_ok=True, reason='schema_error')
        return _empty_queue_result(ok=False, integrity_ok=False, reason='db_error')
    except (OSError, subprocess.SubprocessError, ValueError):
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
    if len(sys.argv) == 6 and sys.argv[1] == '--_snapshot-queue':
        sys.exit(_snapshot_queue_main(sys.argv[2:]))
    sys.exit(main())
