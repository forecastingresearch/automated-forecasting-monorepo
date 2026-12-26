#!/usr/bin/env python3
"""Explicit releases and durable UTC jobs. Configuration and data stay outside git."""
import argparse
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
import fcntl
import http.client
from http.server import SimpleHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import shutil
import socket
from socketserver import ThreadingUnixStreamServer
import subprocess
import sys
from threading import Thread
import time
import urllib.error
import urllib.request
import uuid
import zipfile

# This script runs on the system interpreter, outside the release's venv.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from dashboard import page, resolutions, site as site_kit  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from dashboard_projects import AIRO_FILES, DASHBOARDS  # noqa: E402
import eeai_operator  # noqa: E402
from job_queue import Queue, TERMINAL_STATES, lane_for  # noqa: E402
import service_health  # noqa: E402

# Where things are in a release: the repository's layout.
AIRO = 'dashboards/airo'                    # its index.html, web/, data/, results/ and code/
FORECASTER = 'packages/forecaster'          # the engine; pi is under its node_modules
FORECASTBENCH = 'submissions/forecastbench'
JOBS = 'packages/ops/jobs.json'
PROJECTS = (FORECASTER, 'packages/dashboard', AIRO, 'dashboards/eeai', FORECASTBENCH, 'submissions/leap')   # each installed into the release's venv
# The installation's launcher runs this path in the live release, and deploy
# runs it in a candidate (build-release): it stays put whatever else moves.
LAUNCHER = 'code/production.py'

REQUIRED_CHECKS = {'test (py3.11)', 'test (py3.12)', 'test (py3.13)', 'reproduce'}
CHECK_POLL_SECONDS = 15
# Without a login GitHub allows 60 requests an hour per address, shared with
# everything else on the server. A 30-minute wait at this interval makes 20.
ANONYMOUS_CHECK_POLL_SECONDS = 90
GENERATED_DATA = ('epoch_capabilities_index_*.csv', 'auto_models.json',
                  'eci_self_conditions.json', 'eci_self6mo_conditions.json', 'combined_conditions.json',
                  'eci_trend_current.json', 'eci_trend_status.json')


# What a job kind's alerts are filed under (fri_forecaster.alert's `deployment`).
DEPLOYMENT = {'forecast': 'airo', 'news-poll': 'airo', 'forecastbench': 'forecastbench', 'smoke': 'scheduler'}
# Kinds no release runs any more. An occurrence queued by an older release is
# closed as skipped rather than failed or paged.
RETIRED_KINDS = ('eci-upstream',)
ALERT_RETRY_SUFFIX = re.compile(r'-retry-\d+$')
ALERT_KEY_PREFIX = re.compile(r'^([A-Za-z0-9][A-Za-z0-9_-]*)(?::|\s)')
ENSEMBLE_MEMBER = re.compile(r'[A-Za-z0-9][A-Za-z0-9 ._()+-]{0,63}(?: \(\d{1,3}(?:\.\d)?%\))?')
SOFT_ALERT_TITLES = frozenset({
    'backup FAILED',
    'ECI trend needs attention',
    'ensemble changed',
    'condition failed',
})
ALERT_STATUS_WINDOW_HOURS = 168
ALERT_STATUS_LIMIT = 50


def sanitize_ensemble_members(raw):
    """Sanitize a comma-separated string or list of public ensemble member labels/weights."""
    if isinstance(raw, str):
        parts = raw.split(',')
    elif isinstance(raw, list):
        parts = raw
    else:
        return None
    items = []
    for part in parts:
        if not isinstance(part, str):
            return None
        token = ' '.join(part.split())
        if not token:
            continue
        if not ENSEMBLE_MEMBER.fullmatch(token):
            return None
        items.append(token)
        if len(items) > 8:
            return None
    return items or None


def parse_ensemble_change(message):
    """Extract strictly sanitized `was`/`now` member lists from an `ensemble changed` message."""
    if not isinstance(message, str) or not message.strip():
        return None
    was, now = None, None
    for raw_line in message.splitlines():
        line = raw_line.strip()
        if line.startswith('Was:'):
            was = sanitize_ensemble_members(line[4:])
        elif line.startswith('Now:'):
            now = sanitize_ensemble_members(line[4:])
    if was and now:
        return {'was': was, 'now': now}
    return None

DATA_FILES = AIRO_FILES

# The published data boundary is the dashboard kit's (packages/dashboard):
# reading a page's data blocks, a new interface around byte-identical data,
# and the hash of what a site publishes.
data_blocks = page.blocks
frontend_html = page.swap_frontend


def data_snapshot(site, files=DATA_FILES):
    return site_kit.snapshot(site, files)


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with tmp.open('w') as f:
        f.write(json.dumps(value, indent=2) + '\n')
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def link(target, path):
    tmp = path.with_name(path.name + '.tmp')
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(target)
    tmp.replace(path)


def seed_file(source, target):
    """Seed a complete file without taking the name from a concurrent writer."""
    if target.exists() or target.is_symlink():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f'.{target.name}.{uuid.uuid4().hex}.seed')
    try:
        shutil.copy2(source, temporary)
        try:
            os.link(temporary, target)
        except FileExistsError:
            pass
    finally:
        temporary.unlink(missing_ok=True)


def run(argv, **kw):
    return subprocess.run([str(x) for x in argv], check=True, **kw)


def output(argv, **kw):
    return run(argv, capture_output=True, text=True, **kw).stdout.strip()


DEFAULT_REFRESH_UTC = '15:15'


def validate_jobs(jobs):
    ids = set()
    for job in jobs:
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', job['id']) or job['id'] in ids:
            raise ValueError('Job IDs must be unique safe names')
        ids.add(job['id'])
        owner = job.get('dashboard', 'airo')
        if owner not in DASHBOARDS or (owner != 'airo' and job['kind'] not in ('forecast', 'refresh', 'smoke')):
            raise ValueError('Unknown dashboard or unsupported dashboard job')
        if job['kind'] == 'refresh' and not DASHBOARDS[owner].refresh:
            raise ValueError(f'{owner} has no registered refresh command')
        if job['kind'] not in ('forecast', 'forecastbench', 'news-poll', 'refresh', 'smoke'):
            raise ValueError('Unknown job kind')
        if 'instrument' in job:
            if job['kind'] != 'forecast' or not isinstance(job['instrument'], str) or not job['instrument']:
                raise ValueError('Job instrument applies only to forecast jobs')
            DASHBOARDS[owner].forecast_instrument(job['instrument'])
        schedules = sum(k in job for k in ('at', 'daily_utc', 'weekly_utc'))
        if schedules == 0 and job['kind'] == 'refresh':
            continue  # The scheduler uses the daily refresh default.
        if schedules != 1:
            raise ValueError('Specify one UTC schedule: at, daily_utc or weekly_utc')
        if 'at' in job:
            when = datetime.fromisoformat(job['at'].replace('Z', '+00:00'))
            if when.tzinfo is None or when.utcoffset().total_seconds() != 0 or when.second or when.microsecond:
                raise ValueError('Job dates must be UTC')
        elif 'weekly_utc' in job:
            if not re.fullmatch(r'(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) (?:[01][0-9]|2[0-3]):[0-5][0-9]', job['weekly_utc']):
                raise ValueError('Weekly schedule must be a weekday and UTC HH:MM')
        elif not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', job['daily_utc']):
            raise ValueError('Invalid UTC time')
        if job['kind'] == 'forecastbench':
            datetime.strptime(job['due'], '%Y-%m-%d')
    return jobs


def due_jobs(jobs, now):
    """No catch-up: start only within the scheduled minute. Ledger deduplicates it."""
    minute = now.astimezone(timezone.utc).replace(second=0, microsecond=0)
    for key, job, _ in scheduled_between(jobs, minute - timedelta(seconds=1), minute + timedelta(seconds=1)):
        yield key, job


def scheduled_between(jobs, after, before):
    """(key, job, time) for each scheduled UTC minute with after < time < before."""
    weekdays = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')
    for job in validate_jobs(jobs):
        if 'at' in job:
            times = [datetime.fromisoformat(job['at'].replace('Z', '+00:00'))]
        else:
            weekday = None
            if 'weekly_utc' in job:
                weekday, clock = job['weekly_utc'].split()
            else:
                clock = job.get('daily_utc', DEFAULT_REFRESH_UTC)
            hour, minute = map(int, clock.split(':'))
            start = after.replace(hour=hour, minute=minute, second=0, microsecond=0)
            days = (before.date() - after.date()).days
            times = (start + timedelta(days=d) for d in range(days + 1))
            if weekday:
                times = filter(lambda at: weekdays[at.weekday()] == weekday, times)
        for at in times:
            if after < at < before:
                yield job['id'] + '-' + at.strftime('%Y%m%dT%H%M' if 'at' in job else '%Y%m%d'), job, at


def paged(ledger):
    """Did the job itself already page? (the ledger fri_forecaster.alert keeps for it)"""
    try:
        return any(json.loads(line).get('severity') == 'page' for line in ledger.read_text().splitlines() if line.strip())
    except OSError:
        return False


def alert_occurrence_key(key):
    return ALERT_RETRY_SUFFIX.sub('', key) if isinstance(key, str) else key


def parse_alert_time(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class Runtime:
    def __init__(self, config, config_path=None, *, read_only=False):
        self.config = config
        self.config_path = config_path
        self.root = Path(config['root']).expanduser().resolve()
        if not read_only:
            self.root.mkdir(parents=True, exist_ok=True)
        self.name = config.get('dashboard', 'airo')
        self.dashboard = DASHBOARDS[self.name]
        self.current = self.root / 'current'
        if not read_only and self.current.exists():
            selected = self.release_metadata(self.current)
            if selected.get('dashboard', 'airo') != self.name:
                raise ValueError('Configured dashboard does not own the selected release')
        self.state = self.root / 'state'
        self.panel_runtime = None
        if not read_only and 'panel_runtime_config' in config:
            authority = Path(config['panel_runtime_config'])
            primary = json.loads(authority.read_text())
            if self.name == 'airo' or primary.get('dashboard', 'airo') != 'airo' or 'panel_runtime_config' in primary:
                raise ValueError('panel_runtime_config must identify the primary AIRO installation')
            self.panel_runtime = Runtime(primary, config_path=authority)
            if self.panel_runtime.root == self.root or primary['socket'] == config['socket']:
                raise ValueError('Dashboard runtimes require separate roots and sockets')
        self.home = self.panel_runtime.home if self.panel_runtime else self.root / 'home'
        self.mirror = self.root / 'repository.git'
        if not read_only:
            for name in ('releases', 'sites', 'runs', 'logs', 'tmp'):
                (self.root / name).mkdir(exist_ok=True)

    def release_metadata(self, release, site=None):
        # The EEAI site pointer commits a verified publication and its metadata together.
        metadata = (site or release / 'site') / 'release.json'
        if self.name == 'eeai' and metadata.is_file():
            return json.loads(metadata.read_text())
        return json.loads((release / 'release.json').read_text())

    @contextmanager
    def lock(self):
        authority = self.root if self.queue_enabled() else (self.panel_runtime or self).root
        lock_path = authority / 'operation.lock'
        with lock_path.open('a') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    @contextmanager
    def deployment_lock(self):
        with (self.root / 'deploy.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield lock.fileno()

    @contextmanager
    def pin(self, path):
        """Keep live job inputs and candidates off the retention list."""
        pins = self.root / 'pins' / path.parent.name
        pins.mkdir(parents=True, exist_ok=True)
        with (pins / path.name).open('a') as pin:
            fcntl.flock(pin, fcntl.LOCK_SH)
            yield pin.fileno()

    def pinned(self, path):
        try:
            with (self.root / 'pins' / path.parent.name / path.name).open() as pin:
                fcntl.flock(pin, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return False
        except FileNotFoundError:
            return False
        except BlockingIOError:
            return True

    @contextmanager
    def panel_data_lock(self):
        state = (self.panel_runtime or self).state
        state.mkdir(parents=True, exist_ok=True)
        with (state / 'panel.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def queue_authority(self):
        if self.panel_runtime:
            return self.panel_runtime.root
        if 'panel_runtime_config' in self.config:
            # Read-only operator commands do not construct a panel runtime.
            config = json.loads(Path(self.config['panel_runtime_config']).read_text())
            return Path(config['root']).expanduser().resolve()
        return self.root

    def queue_enabled(self):
        return (self.queue_authority() / 'job-queue-enabled').is_file()

    def queue_enabled_since(self):
        markers = (self.root / 'jobs-enabled', self.queue_authority() / 'job-queue-enabled')
        return datetime.fromtimestamp(max(marker.stat().st_mtime for marker in markers), timezone.utc)

    def job_queue(self):
        return Queue(self.root / 'jobs.sqlite3')

    @contextmanager
    def lane_lock(self, lane, *, wait=True):
        if lane not in ('forecast', 'refresh'):
            raise ValueError(f'Unknown worker lane: {lane}')
        with (self.queue_authority() / f'worker-{lane}.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            yield True

    def environment(self, code, docroot):
        env = os.environ.copy()
        for key in list(env):
            if key.endswith('_API_KEY') or key in ('ANTHROPIC_AUTH_TOKEN', 'OPENAI_AUTH_TOKEN'):
                env.pop(key)
        env.update(HOME=str(self.home), PATH=str(code / '.venv/bin') + ':' + self.config['path'],
                   REDLINES_PY=str(code / '.venv/bin/python'), PY=str(code / '.venv/bin/python'),
                   AIRO_RELEASE=str(code / AIRO), REDLINES_REPO=str(code / AIRO), REDLINES_DOCROOT=str(docroot),
                   AIRO_PRIOR_PUBLICATION=str((self.current / "site").resolve()),
                   AIRO_NEWS_DIR=str(self.state / 'recent-news'),
                   FORECASTER_PI=str(code / FORECASTER / 'node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js'),
                   FORECASTER_ENV_FILE=str(self.home / '.config/fri-forecaster/env'),
                   FORECASTER_ROUND_ENV=str(self.home / '.config/fri-forecaster/round.env'),
                   PI_CODING_AGENT_DIR=str(self.home / 'pi-agent'),
                   TMPDIR=str(self.root / 'tmp'), TZ='UTC', NODE_USE_ENV_PROXY='1',
                   NO_PROXY='localhost,127.0.0.1,::1', no_proxy='localhost,127.0.0.1,::1')
        panel_dir = (self.panel_runtime or self).state / 'data'
        panel_lock = str(panel_dir.parent / 'panel.lock')
        env.update(FORECASTER_ECI_DIR=str(panel_dir), EEAI_ECI_DIR=str(panel_dir),
                   FORECASTER_PANEL_LOCK=panel_lock)
        if self.name == 'eeai':
            env['EEAI_RESULTS'] = str(self.state / 'economic-data')
            env['EEAI_COMPOSED_BASELINES'] = str(self.state / 'composed' / 'baselines.csv')
            env['EEAI_PI_DIR'] = str(self.state / 'workspaces')
        elif self.name == 'rsi':
            env['RSI_RESULTS'] = str(self.state / 'results')
        root = self.state / 'economic-data' if self.name == 'eeai' else self.state
        env['DASHBOARD_RESOLUTIONS_DB'] = str(root / 'resolutions.sqlite')
        return env

    def jobs(self, code):
        jobs = validate_jobs(json.loads((code / JOBS).read_text()))
        return [job for job in jobs if job.get('dashboard', 'airo') == self.name]

    def project_command(self, code, args, site, results=None, **fmt):
        results = results or self.state / 'results'
        results.mkdir(parents=True, exist_ok=True)
        return [code / '.venv/bin/python', *(arg.format(results=results, site=site, **fmt) for arg in args)]

    def build_data(self, code, site, env, **kwargs):
        if self.name == 'airo':
            command = ['bash', code / AIRO / 'code/publish_dashboard.sh']
        else:
            command = self.project_command(code, self.dashboard.build, site)
        run(command, cwd=code / self.dashboard.project, env=env, **kwargs)

    def configure_forecastbench(self, prefix, credentials):
        """Provision only the uploader key/settings via stdin, never a coding login."""
        from urllib.parse import urlsplit
        parsed = urlsplit(prefix or '')
        if (parsed.scheme != 'gs' or not parsed.netloc or not parsed.path.strip('/')
                or parsed.query or parsed.fragment):
            raise ValueError('An upload prefix gs://bucket/team-prefix/binary is required')
        if (credentials.get('type') != 'service_account'
                or not credentials.get('client_email', '').endswith('.iam.gserviceaccount.com')
                or not credentials.get('private_key', '').startswith('-----BEGIN PRIVATE KEY-----')
                or credentials.get('token_uri') != 'https://oauth2.googleapis.com/token'):
            raise ValueError('Expected a Google service-account JSON key on stdin')
        with self.lane_lock('forecast'), self.lock():
            private = self.home / '.config/forecastbench-uploader'
            private.mkdir(parents=True, mode=0o700, exist_ok=True)
            private.chmod(0o700)
            candidate = private / 'candidate-key.json'
            try:
                write_json(candidate, credentials)
                candidate.chmod(0o600)
                code = self.current.resolve(strict=True) / 'code'
                env = self.environment(code, self.root / 'tmp')
                env['FB_UPLOAD_KEY_FILE'] = str(candidate)
                run([code / '.venv/bin/python', '-c',
                     'from forecastbench.upload import Storage; import sys; Storage(sys.argv[1])',
                     credentials['client_email']], env=env, cwd=code, timeout=120)
                candidate.replace(private / 'key.json')
                write_json(private / 'settings.json', {'prefix': prefix.rstrip('/'),
                                                       'account': credentials['client_email']})
                (private / 'settings.json').chmod(0o600)
            finally:
                candidate.unlink(missing_ok=True)
        print('ForecastBench uploader credentials configured and authentication verified')

    def check_forecastbench_upload(self, due):
        datetime.strptime(due, '%Y-%m-%d')
        with self.lock():
            code = self.current.resolve(strict=True) / 'code'
            run([code / '.venv/bin/python', '-m', 'forecastbench.upload', '--check-access', due],
                env=self.environment(code, self.root / 'tmp'), cwd=code, timeout=360)

    def forecastbench_status(self, due=None, history=False, require_uploaded=False, *, code=None, pass_fds=()):
        code = code or self.current.resolve(strict=True) / 'code'
        if due:
            due = date.fromisoformat(due).isoformat()
        script = """set -ea
source "$FORECASTER_ROUND_ENV"
rounds="${ROUNDS_DIR:-$HOME/forecastbench/rounds}"
due="$1"
shift
if [[ -z "$due" ]]; then
    for path in "$rounds"/????-??-??; do
        [[ -d "$path" ]] && due="${path##*/}"
    done
fi
if [[ -z "$due" ]]; then echo 'No ForecastBench rounds found'; exit 1; fi
exec "$PY" -m forecastbench.status --root "$rounds/$due" "$@"
"""
        args = ['bash', '-c', script, 'forecastbench-status', due or '']
        if history:
            args.append('--history')
        if require_uploaded:
            args.append('--require-uploaded')
        run(args, cwd=code, env=self.environment(code, self.root / 'tmp'), pass_fds=pass_fds)

    def alert(self, job, message, log=None, title='run FAILED', *, require_delivery=False):
        """One alert through the release's shared sender (fri_forecaster.alert):
        a page that the run (or its publication) failed; for the news poll, a
        notice that the news fetch failed. Never raises."""
        try:
            code = self.current.resolve(strict=True) / 'code'
            env = self.environment(code, self.root / 'tmp')
            news = job['kind'] == 'news-poll'
            if job['kind'] == 'news-poll' and title == 'run FAILED':
                title = 'news fetch failed'
            argv = [code / '.venv/bin/python', '-m', 'fri_forecaster.alert', 'send', '--deployment', (self.name if job['kind'] in ('forecast', 'refresh') else DEPLOYMENT[job['kind']]),
                    '--severity', 'notice' if news else 'page', '--title', title,
                    *(['--log', str(log)] if log else []),
                    *(['--require-delivery'] if require_delivery else []), message]
            return subprocess.run(argv, cwd=code, env=env, timeout=120, check=False).returncode == 0
        except Exception as exc:
            print(f'Alert not sent ({type(exc).__name__}): {title}', file=sys.stderr)
            return False

    def storage_status(self):
        disk = shutil.disk_usage(self.root)
        fs = os.statvfs(self.root)
        minimum = int(self.config.get('min_free_bytes', 5 * 1024**3))
        used_percent = round(100 * disk.used / disk.total, 1)
        inode_percent = round(100 * (1 - fs.f_favail / fs.f_files), 1) if fs.f_files else 0
        return {'total_bytes': disk.total, 'free_bytes': disk.free,
                'used_percent': used_percent, 'inode_used_percent': inode_percent,
                'min_free_bytes': minimum,
                'healthy': disk.free >= minimum and used_percent < 80 and inode_percent < 80}

    def storage(self):
        status = self.storage_status()
        print(json.dumps(status, indent=2))
        if not status['healthy']:
            raise SystemExit(1)

    def require_space(self, publish_data=False, job_kind=None):
        # Reserve headroom in addition to the candidate's code, website and data copy.
        def size(path):
            return sum(p.stat().st_size for p in path.rglob('*')
                       if not p.is_symlink() and p.is_file()) if path.exists() else 0
        if job_kind is not None:
            # Jobs use the installed code and shared state; only publication
            # builds another site. Reserve twice its current size plus headroom.
            needed = 2 * 1024**3 + (2 * size(self.current / 'site') if publish_data else 0)
        else:
            needed = 2 * 1024**3 + 2 * (size(self.current / 'code') + size(self.current / 'site'))
            if publish_data:
                needed += size(self.state)
        status = self.storage_status()
        needed = max(needed, status['min_free_bytes'])
        if status['free_bytes'] < needed or status['inode_used_percent'] >= 90:
            raise RuntimeError(f'Insufficient {"job" if job_kind else "deployment"} storage: need {needed} free bytes; '
                               f"have {status['free_bytes']}; inode usage {status['inode_used_percent']}%")

    def prune_locked(self):
        """Caller holds operation.lock. Only disposable releases/sites are collected."""
        releases = self.root / 'releases'
        sites = self.root / 'sites'
        if releases.is_symlink() or sites.is_symlink():
            raise RuntimeError('Retention roots must not be symlinks')
        protected = set()
        for name in ('current', 'previous'):
            pointer = self.root / name
            if pointer.exists() or pointer.is_symlink():
                target = pointer.resolve(strict=True)
                if target.parent != releases or not target.is_dir():
                    raise RuntimeError('Release pointer escapes retention root')
                protected.add(target)
        candidates = sorted((p for p in releases.iterdir()
                             if not p.is_symlink() and p.is_dir()
                             and re.fullmatch(r'\d{8}T\d{6}-[0-9a-f]{12}', p.name)), reverse=True)
        protected.update(p for p in candidates if self.pinned(p))
        count = max(2, int(self.config.get('keep_releases', 3)))
        retained = protected | set([p for p in candidates if p not in protected][:max(0, count - len(protected))])
        # Keep sites referenced by every retained or unrecognized release, including job publications.
        removed_releases = set(candidates) - retained
        referenced = {sites / p.name for p in retained}
        for r in releases.iterdir():
            if r in removed_releases:
                continue
            site = r / 'site'
            if site.exists() or site.is_symlink():
                target = site.resolve(strict=True)
                if target.parent == sites:
                    referenced.add(target)
        disposable_sites = sorted((p for p in sites.iterdir()
                                   if not p.is_symlink() and p.is_dir() and p not in referenced
                                   and not self.pinned(p)
                                   and re.fullmatch(r'(?:\d{8}T\d{6}-[0-9a-f]{12}|job-[a-zA-Z0-9_-]+)', p.name)),
                                  key=lambda p: p.stat().st_mtime, reverse=True)
        # Preserve the newest unreferenced job publication for diagnosis; receipts/logs never expire here.
        orphan_jobs = [p for p in disposable_sites if p.name.startswith('job-')]
        keep_jobs = set(orphan_jobs[:1])
        removed = []
        for path in sorted(removed_releases) + [p for p in disposable_sites if p not in keep_jobs]:
            shutil.rmtree(path)
            removed.append(str(path.relative_to(self.root)))
        return removed

    def prune(self):
        with self.lock():
            removed = self.prune_locked()
        print(json.dumps({'removed': removed, 'storage': self.storage_status()}, indent=2))

    def merged_sha(self, requested=None, *, wait=False):
        if not self.mirror.exists():
            run(['git', 'clone', '--bare', self.config['repository'], self.mirror])
        run(['git', '-C', self.mirror, 'fetch', 'origin', '+refs/heads/main:refs/heads/main'])
        sha = output(['git', '-C', self.mirror, 'rev-parse', '--verify', (requested or 'main') + '^{commit}'])
        if not re.fullmatch(r'[0-9a-f]{40}', sha):
            raise ValueError('Expected a full commit SHA')
        run(['git', '-C', self.mirror, 'merge-base', '--is-ancestor', sha, 'main'])
        deadline = time.monotonic() + 1800
        while True:
            checks, anonymous = self.check_runs(sha)
            # GitHub returns newest first. A newer failure must not be hidden by an old pass.
            latest = {}
            for check in sorted(checks, key=lambda x: x['id'], reverse=True):
                if check.get('app', {}).get('slug') == 'github-actions':
                    latest.setdefault(check['name'], check)
            failed = [name for name in REQUIRED_CHECKS if name not in latest or latest[name]['status'] != 'completed' or latest[name]['conclusion'] != 'success']
            if not failed:
                break
            terminal = any(latest[name]['status'] == 'completed' for name in failed if name in latest)
            if not wait or terminal or time.monotonic() >= deadline:
                raise RuntimeError('Required checks have not passed for this commit: ' + ', '.join(sorted(failed)))
            time.sleep(ANONYMOUS_CHECK_POLL_SECONDS if anonymous else CHECK_POLL_SECONDS)
        return sha

    def check_runs(self, sha):
        """The commit's check runs, and whether they were read without a GitHub login.

        `gh api` is used when gh is logged in. When it is not (gh exits 4), the
        public API is read anonymously, which only works while the repository
        is public. Whichever way they were read, the same rule decides whether
        the commit may deploy; a reply that cannot be read stops the deploy.
        """
        api_path = f"repos/{self.config['github_repository']}/commits/{sha}/check-runs?per_page=100"
        try:
            return json.loads(output(['gh', 'api', api_path]))['check_runs'], False
        except subprocess.CalledProcessError as exc:
            if exc.returncode != 4:
                raise
        req = urllib.request.Request(
            f'https://api.github.com/{api_path}',
            headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'fri-dashboard-ops/1.0'},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode('utf-8'))['check_runs'], True
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 429):
                reason = "GitHub's hourly limit for requests without a login was reached"
            elif exc.code == 404:
                reason = 'the repository is not public (or the commit is unknown to GitHub)'
            else:
                reason = f'GitHub answered HTTP {exc.code}'
            raise RuntimeError(
                f'Required checks could not be read for this commit without a GitHub login: {reason}. '
                'Nothing was deployed. Log gh in on the server (gh auth login), or try again later.'
            ) from None
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f'Required checks could not be read for this commit without a GitHub login: {exc.reason}. '
                'Nothing was deployed.'
            ) from None

    def stage_data(self, code, copy_results=True):
        # Build on a private copy: a failed candidate cannot alter live forecast data.
        if self.name != 'airo':
            fonts = self.state / 'fonts'
            if fonts.is_dir():
                shutil.copytree(fonts, code / self.dashboard.project / self.dashboard.web / 'fonts', dirs_exist_ok=True)
            return
        airo = code / AIRO
        if copy_results:
            shutil.copytree(self.state / 'results', airo / 'results', dirs_exist_ok=True)
        with self.panel_data_lock():
            for pattern in GENERATED_DATA:
                for source in (self.state / 'data').glob(pattern):
                    shutil.copy2(source, airo / 'data' / source.name)
        if (self.state / 'fonts').exists():
            shutil.copytree(self.state / 'fonts', airo / 'web/fonts', dirs_exist_ok=True)

    def attach_state(self, code):
        if self.name != 'airo':
            return   # other runners write directly to state/results
        # Results are accrued production data, not reset by git. Seed only new files.
        airo = code / AIRO
        source = airo / 'results'
        for p in source.rglob('*'):
            if p.is_file():
                seed_file(p, self.state / 'results' / p.relative_to(source))
        shutil.rmtree(source)
        source.symlink_to(self.state / 'results')
        with self.panel_data_lock():
            for pattern in GENERATED_DATA:
                for p in (airo / 'data').glob(pattern):
                    dest = self.state / 'data' / p.name
                    seed_file(p, dest)
                    p.unlink()
                    p.symlink_to(dest)

    def save_generated_data(self, code, patterns=GENERATED_DATA):
        if self.name != 'airo':
            return
        # Epoch may create a new dated snapshot, or a writer may replace a symlink.
        with self.panel_data_lock():
            for pattern in patterns:
                for p in (code / AIRO / 'data').glob(pattern):
                    if p.is_file() and not p.is_symlink():
                        dest = self.state / 'data' / p.name
                        tmp = dest.with_suffix(dest.suffix + '.tmp')
                        shutil.copy2(p, tmp)
                        tmp.replace(dest)
                        p.unlink()
                        p.symlink_to(dest)
                        active = self.current / 'code' / AIRO / 'data' / p.name
                        if not active.is_symlink() and not active.exists():
                            active.symlink_to(dest)

    def verify_site(self, site):
        site_kit.verify(site, required=self.dashboard.required)
        if self.dashboard.block:
            blob = page.payload((site / 'index.html').read_bytes(), self.dashboard.block)
            if blob.get('synthetic'):
                raise RuntimeError('Cannot publish synthetic survey results')

    def published_baseline(self, site):
        blob = page.payload((site / 'index.html').read_bytes(), self.dashboard.block)
        return eeai_operator.baseline_metadata(blob)

    def verify_economic_site(self, site):
        self.verify_site(site)
        baseline = self.published_baseline(site)
        if baseline['source'] != 'fred':
            raise RuntimeError('EEAI refresh candidate lacks a dated FRED baseline')
        with zipfile.ZipFile(site / eeai_operator.ARCHIVE) as archive:
            if json.loads(archive.read('baseline.json')) != baseline or archive.testzip() is not None:
                raise RuntimeError('EEAI download differs from the candidate baseline or is corrupt')
        return baseline


    def probe_panel(self, dry_run=False):
        """Can the next run's panel be called? One JSON line on stdout (fri_forecaster.autoreg --check).

        Runs from this dashboard's release against the shared ECI snapshot
        directory and keys. Takes no lock and writes no receipt, data or site,
        so it may run beside a forecast; a model the index has newly ranked
        into the panel gets one short paid call unless `dry_run`. Never pages:
        the caller reads the result.
        """
        release = self.current.resolve(strict=True)
        code = release / 'code'
        with self.pin(release) as pin:
            done = subprocess.run([str(code / '.venv/bin/python'), '-m', 'fri_forecaster.autoreg', '--check',
                                   *(['--dry-run'] if dry_run else [])], cwd=code,
                                  env=self.environment(code, self.root / 'tmp'), pass_fds=[pin])
        return done.returncode == 0

    def probe(self, release):
        """Check the actual serving process sees the newly selected release."""
        connection = http.client.HTTPConnection('localhost', timeout=10)
        connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.sock.settimeout(10)
        connection.sock.connect(self.config['socket'])
        try:
            connection.request('GET', '/release.json')
            response = connection.getresponse()
            body = json.loads(response.read())
            if response.status != 200 or body['release'] != release.name or body.get('dashboard', 'airo') != self.name:
                raise RuntimeError('Serving process did not activate the candidate')
        finally:
            connection.close()

    def r2_publish_command(self):
        """Build the `publish_r2.py publish` argv when R2 publishing is configured, or None.

        R2 publishing stays a safe no-op until configured via `r2_publish` in the
        runtime JSON (preferred) or `R2_ENV_FILE` / `R2_ACCOUNT_ID` +
        `R2_ACCESS_KEY_ID` + `R2_SECRET_ACCESS_KEY` in the process environment.
        Setting `"r2_publish": false` or `{"enabled": false}` disables it even
        when environment variables are present.
        """
        cfg = self.config.get('r2_publish')
        if cfg is False:
            return None
        env_file = None
        verify_url = None
        verify_anon_rejected = False
        bucket = None
        keep_releases = None
        r2_keys = ('R2_ACCOUNT_ID', 'R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY')
        if cfg is not None:
            if not isinstance(cfg, dict):
                raise ValueError('r2_publish must be an object or false')
            allowed = {'enabled', 'env_file', 'verify_url', 'verify_anon_rejected', 'bucket', 'keep_releases'}
            unknown = sorted(set(cfg) - allowed)
            if unknown:
                raise ValueError(f"Unknown r2_publish keys: {', '.join(unknown)}")
            enabled = cfg.get('enabled', True)
            if not isinstance(enabled, bool):
                raise ValueError('r2_publish.enabled must be a boolean')
            if not enabled:
                return None
            env_file = cfg.get('env_file')
            if env_file is not None:
                if not isinstance(env_file, str) or not env_file.strip():
                    raise ValueError('r2_publish.env_file must be a nonempty path string')
                env_file = env_file.strip()
            verify_url = cfg.get('verify_url')
            if verify_url is not None:
                if not isinstance(verify_url, str) or not verify_url.strip():
                    raise ValueError('r2_publish.verify_url must be a nonempty URL string')
                verify_url = verify_url.strip()
            verify_anon_rejected = cfg.get('verify_anon_rejected', False)
            if not isinstance(verify_anon_rejected, bool):
                raise ValueError('r2_publish.verify_anon_rejected must be a boolean')
            bucket = cfg.get('bucket')
            if bucket is not None:
                if not isinstance(bucket, str) or not bucket.strip():
                    raise ValueError('r2_publish.bucket must be a nonempty bucket name')
                bucket = bucket.strip()
            keep_releases = cfg.get('keep_releases')
            if keep_releases is not None:
                if isinstance(keep_releases, bool) or not isinstance(keep_releases, int) or keep_releases < 0:
                    raise ValueError('r2_publish.keep_releases must be a non-negative integer')
            if env_file is None:
                env_file = (os.environ.get('R2_ENV_FILE') or '').strip() or None
                if env_file is None and not all((os.environ.get(k) or '').strip() for k in r2_keys):
                    raise ValueError(
                        'r2_publish requires env_file or R2_ACCOUNT_ID, R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY'
                    )
            if env_file is not None and not Path(env_file).is_file():
                raise ValueError(f'r2_publish.env_file not found: {env_file}')
        else:
            env_file = (os.environ.get('R2_ENV_FILE') or '').strip() or None
            present = [k for k in r2_keys if (os.environ.get(k) or '').strip()]
            if env_file is None and not present:
                return None  # R2 not provisioned yet: safe no-op
            if env_file is not None and not Path(env_file).is_file():
                raise ValueError(f'R2_ENV_FILE not found: {env_file}')
            if env_file is None and len(present) != len(r2_keys):
                missing = [k for k in r2_keys if k not in present]
                raise ValueError(f"Incomplete R2 credentials in environment; missing: {', '.join(missing)}")
            verify_url = (
                (os.environ.get(f'R2_VERIFY_URL_{self.name.upper()}') or '').strip()
                or (os.environ.get('R2_VERIFY_URL') or '').strip()
                or None
            )
            verify_anon_rejected = (os.environ.get('R2_VERIFY_ANON_REJECTED') or '').strip().lower() in (
                '1', 'true', 'yes',
            )

        script = Path(__file__).resolve().parent / 'publish_r2.py'
        argv = [sys.executable, str(script), 'publish', '--dashboard', self.name]
        if env_file:
            argv += ['--env-file', env_file]
        if bucket:
            argv += ['--bucket', bucket]
        if verify_url:
            argv += ['--verify-url', verify_url]
        if verify_anon_rejected:
            argv.append('--verify-anon-rejected')
        if keep_releases is not None:
            argv += ['--keep-releases', str(keep_releases)]
        return argv

    def r2_publish_stats_command(self):
        """Build the `publish_r2.py publish-stats` argv when R2 publishing is configured, or None."""
        pub = self.r2_publish_command()
        if pub is None:
            return None
        script = Path(__file__).resolve().parent / 'publish_r2.py'
        argv = [sys.executable, str(script), 'publish-stats', '--dashboard', self.name]
        for flag in ('--env-file', '--bucket'):
            if flag in pub:
                idx = pub.index(flag)
                if idx + 1 < len(pub):
                    argv += [flag, pub[idx + 1]]
        return argv

    def publish_stats(self, *, quiet=False, strict=False):
        """Build sanitized dashboard stats and upload to R2 at <dashboard>/stats.json.

        Best-effort when strict=False so a stats upload error never blocks a deploy
        or masks a forecast job exception.
        """
        cmd = self.r2_publish_stats_command()
        if cmd is None:
            return False
        try:
            import stats_builder
            stats = stats_builder.build_stats(
                self.name,
                self.root,
                public_url=self.config.get('public_url') if isinstance(self.config.get('public_url'), str) else None,
            )
            stats_dir = self.root / 'tmp'
            stats_dir.mkdir(parents=True, exist_ok=True)
            stats_path = stats_dir / f'stats-{self.name}-{os.getpid()}.json'
            try:
                stats_path.write_text(json.dumps(stats, indent=2) + '\n', encoding='utf-8')
                streams = {'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL} if quiet else {}
                run([*cmd, stats_path], timeout=120, **streams)
            finally:
                stats_path.unlink(missing_ok=True)
            return True
        except Exception as exc:
            if strict:
                raise
            if not quiet:
                print(f'WARN: publish_stats failed for {self.name}: {type(exc).__name__}: {exc}', file=sys.stderr)
            return False

    def has_public_publisher(self):
        return bool(self.config.get('public_publisher') or self.r2_publish_command())

    def publish_public(self, site, *, quiet=False):
        """An installation may mirror the verified static site to a separate ingress."""
        command = self.config.get('public_publisher')
        r2_command = self.r2_publish_command()
        if command is None and r2_command is None:
            return  # ingress serves the runtime socket directly
        if command is not None and (
            not isinstance(command, list) or not command or not all(isinstance(arg, str) and arg for arg in command)
        ):
            raise ValueError('public_publisher must be a nonempty argv list')
        resolved = site.resolve(strict=True)
        streams = {'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL} if quiet else {}
        if r2_command is not None:
            run([*r2_command, resolved], timeout=900, **streams)
        if command is not None:
            run([*command, resolved], timeout=900, **streams)

    def backup(self, **streams):
        """Copy new and changed files to the bucket. This does not delete bucket files.

        The bucket keeps each file that the build cannot make again from the raw files:
        state/results without the rebuilt files, state/data, and the questions of the release."""
        bucket = self.config.get('results_bucket')
        if not bucket:
            return
        code = self.current.resolve(strict=True) / 'code'
        copies = [(self.state / 'results', 'results', self.dashboard.rebuilt)]
        if (self.state / 'data').is_dir():
            copies.append((self.state / 'data', 'data', ''))
        if self.dashboard.questions:
            # Copy only the question and scenario files of the release data folder.
            copies.append((code / self.dashboard.project / 'data', 'questions', f'^(?!{self.dashboard.questions})'))
        for source, folder, exclude in copies:
            run(['gcloud', 'storage', 'rsync', '--recursive', *(['--exclude', exclude] if exclude else []),
                 source, f"{bucket.rstrip('/')}/{self.name}/{folder}"],
                env=self.environment(code, self.root / 'tmp'), timeout=3600, **streams)

    def republish(self):
        with self.lock():
            site = (self.current / 'site').resolve(strict=True)
            self.verify_site(site)
            metadata = json.loads((site / 'release.json').read_text())
            if metadata['data_snapshot']['sha256'] != data_snapshot(site, self.dashboard.downloads)['sha256']:
                raise RuntimeError('Selected site differs from its recorded snapshot')
            self.publish_public(site)
            self.publish_stats(quiet=True)

    def activate(self, release, *, verify=False):
        receipt = {}
        previous = self.current.resolve() if self.current.exists() else None
        link(release, self.current)
        try:
            self.probe(release)
            self.publish_public(release / 'site')
            if verify:
                meta = self.release_metadata(release)
                report = eeai_operator.check_public(self.config, release / 'site', meta, content=True)
                if report['result'] != 'verified':
                    raise RuntimeError(f"Public verification failed: {report['result']}")
                receipt = dict(verified=True, public_url=report['url'], frontend_commit=meta['frontend_commit'],
                               data_snapshot_sha256=meta['data_snapshot']['sha256'])
        except Exception:
            if previous:
                link(previous, self.current)
                if verify:
                    self.publish_public(previous / 'site')
            else:
                self.current.unlink()
            raise
        if previous and previous != release:
            link(previous, self.root / 'previous')
        write_json(self.root / 'last-deploy.json', {**receipt, 'release': release.name, 'previous': previous.name if previous else None, 'at': datetime.now(timezone.utc).isoformat()})
        self.publish_stats(quiet=True)

        return receipt

    def publish_frontend(self, code, site, *, source=None):
        if source is None and not self.current.exists():
            raise RuntimeError('No published data snapshot; initialize with --publish-data or an explicit publication import')
        source = source or self.current / 'site'
        self.verify_site(source)
        prior = json.loads((source / 'release.json').read_text())
        snapshot = data_snapshot(source, self.dashboard.downloads)
        previous = prior.get('data_snapshot', {})
        if previous.get('sha256', snapshot['sha256']) != snapshot['sha256']:
            raise RuntimeError('Published data snapshot changed unexpectedly')
        project = code / self.dashboard.project
        if self.dashboard.assembled:
            template = (project / self.dashboard.assembled).read_bytes()
        else:
            web = project / self.dashboard.web
            template = page.render(web, dict.fromkeys(page.manifest(web)['blobs'])).encode()
        html = frontend_html(template, (source / 'index.html').read_bytes())
        shutil.copytree(source, site)
        (site / 'index.html').write_bytes(html)
        for asset, dest in self.dashboard.assets:
            assets = project / asset
            if assets.exists():
                target = site / dest
                if target.exists():
                    shutil.rmtree(target)
                shutil.copytree(assets, target)
        self.verify_site(site)
        if data_snapshot(site, self.dashboard.downloads) != snapshot:
            raise RuntimeError('Frontend deployment changed published data')
        return {**snapshot,
                'origin_commit': previous.get('origin_commit', prior.get('publication_commit')),
                'source_release': previous.get('source_release', prior.get('release'))}

    def builder(self, code):
        """The candidate's own copy of this script, if it can build a release.
        A release is built by the code it carries, so a commit that moves files
        or changes the build deploys without the live release knowing how."""
        script = code / LAUNCHER
        if not self.config_path or not script.is_file():
            return None
        try:
            usage = output([sys.executable, script, '--help'])
        except (subprocess.CalledProcessError, OSError):
            return None
        if self.name != 'airo' and 'run-dashboard' not in usage:
            raise RuntimeError('Candidate predates multi-dashboard deployment')
        return (script, '--concurrent-build' in usage) if 'build-release' in usage else None

    def deploy(self, requested=None, keep_publication=False, publish_data=False, wait=False):
        if keep_publication and publish_data:
            raise ValueError('Choose either preserved publication or new data publication')
        with self.deployment_lock() as deploy_fd, ExitStack() as locks:
            if wait:
                requested = self.merged_sha(requested, wait=True)
            if publish_data:
                # This explicit rebuild reads the mutable forecast and refresh inputs.
                locks.enter_context(self.lane_lock('forecast'))
                locks.enter_context(self.lane_lock('refresh'))
            concurrent = self.queue_enabled()
            if not concurrent:
                locks.enter_context(self.lock())
            with self.lock() if concurrent else nullcontext():
                self.prune_locked()
                self.require_space(publish_data=publish_data)
            sha = self.merged_sha(requested)
            name = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S') + '-' + sha[:12]
            release = self.root / 'releases' / name
            code = release / 'code'
            pass_fds = [deploy_fd]
            with self.lock() if concurrent else nullcontext():
                release.mkdir()
                pass_fds.append(locks.enter_context(self.pin(release)))
                pass_fds.append(locks.enter_context(self.pin(self.root / 'sites' / name)))
            try:
                run(['git', 'clone', '--no-hardlinks', self.mirror, code], pass_fds=pass_fds)
                run(['git', '-C', code, 'checkout', '--detach', sha], pass_fds=pass_fds)
                builder = self.builder(code)
                if concurrent and (not builder or not builder[1]):
                    raise RuntimeError('Stop the queue workers and disable the job queue before deploying a release without queue support')
                if builder:
                    script, _ = builder
                    run([sys.executable, script, '--config', self.config_path, 'build-release',
                         '--release', name, '--commit', sha,
                         *(['--wait'] if wait else []),
                         *(['--keep-publication'] if keep_publication else []),
                         *(['--publish-data'] if publish_data else []),
                         *(['--concurrent-build'] if concurrent else [])], pass_fds=pass_fds)
                elif wait:
                    raise RuntimeError('Candidate does not support verified deployment')
                else:   # a commit from before releases built themselves
                    self.build_release(name, sha, keep_publication=keep_publication, publish_data=publish_data,
                                       concurrent=concurrent)
            except Exception:
                # Keep the candidate and logs for diagnosis; never switch on failure.
                write_json(release / 'failed.json', {'at': datetime.now(timezone.utc).isoformat()})
                raise

    def build_release(self, name, sha, keep_publication=False, publish_data=False, wait=False, *, concurrent=False):
        """Install and activate a checked-out candidate. Legacy callers hold the operation lock."""
        if keep_publication and publish_data:
            raise ValueError('Choose either preserved publication or new data publication')
        if not re.fullmatch(r'\d{8}T\d{6}-[0-9a-f]{12}', name or '') or not re.fullmatch(r'[0-9a-f]{40}', sha or ''):
            raise ValueError('Expected a release name and its full commit SHA')
        release = self.root / 'releases' / name
        code = release / 'code'
        self.jobs(code)
        env = os.environ.copy()
        env.update(PATH=self.config['path'], TMPDIR=str(self.root / 'tmp'))
        run(['python3', '-m', 'venv', code / '.venv'], env=env)
        extras_by_project = {d.project: d.extras for d in DASHBOARDS.values() if d.extras}

        def editable(project):
            target = str(code / project)
            extras = extras_by_project.get(project, ())
            return f"{target}[{','.join(extras)}]" if extras else target

        projects = PROJECTS if self.name == 'airo' else (FORECASTER, 'packages/dashboard', self.dashboard.project)
        run([code / '.venv/bin/pip', 'install', *(arg for project in projects for arg in ('-e', editable(project)))], env=env)
        run(['npm', 'ci', '--prefix', code / FORECASTER], env=env)
        (release / 'python-packages.txt').write_text(output([code / '.venv/bin/pip', 'freeze']))
        # A release whose failures would reach nobody does not go live.
        run([code / '.venv/bin/python', '-m', 'fri_forecaster.alert', 'check'], cwd=code, env=self.environment(code, self.root / 'tmp'))
        self.stage_data(code, copy_results=publish_data)
        with ExitStack() as pins:
            with self.lock() if concurrent else nullcontext():
                prior_release = self.current.resolve()
                prior_site = (prior_release / 'site').resolve()
                if concurrent and self.current.exists():
                    pins.enter_context(self.pin(prior_release))
                    if prior_site.parent == self.root / 'sites':
                        pins.enter_context(self.pin(prior_site))
            receipt = self.prepare_release(release, sha, prior_release, prior_site,
                                           keep_publication, publish_data, wait, concurrent)
        print(json.dumps({'deployed': name, 'commit': sha, **(receipt or {})}))

    def prepare_release(self, release, sha, prior_release, prior_site, keep_publication, publish_data, wait, concurrent):
        code = release / 'code'
        name = release.name
        site = self.root / 'sites' / name
        metadata = {'dashboard': self.name, 'release': name, 'commit': sha, 'publication': 'frontend', 'publication_commit': sha, 'frontend_commit': sha}
        if keep_publication:
            source = prior_site if prior_release != self.current else Path(self.config['bootstrap_publication'])
            self.verify_site(source)
            shutil.copytree(source, site)
            prior = json.loads((source / 'release.json').read_text()) if (source / 'release.json').exists() else {}
            if self.name != 'airo':
                # Imported publications predate our release metadata. Record their data boundary.
                published = data_snapshot(site, self.dashboard.downloads)
                if prior.get('data_snapshot', published)['sha256'] != published['sha256']:
                    raise RuntimeError('Imported publication disagrees with its recorded snapshot')
                metadata['data_snapshot'] = published
            metadata.update(publication='preserved', publication_commit=prior.get('publication_commit', prior.get('commit')),
                            frontend_commit=prior.get('frontend_commit', prior.get('publication_commit')))
            if 'data_snapshot' in prior:
                metadata['data_snapshot'] = prior['data_snapshot']
        elif publish_data:
            site.mkdir()
            self.build_data(code, site, self.environment(code, site))
            self.verify_site(site)
            metadata.update(publication='rebuilt', data_snapshot={**data_snapshot(site, self.dashboard.downloads), 'origin_commit': sha, 'source_release': name})
        else:
            if prior_release == self.current:
                raise RuntimeError('No published data snapshot; initialize with --publish-data or an explicit publication import')
            metadata['data_snapshot'] = self.publish_frontend(code, site, source=prior_site)
        self.verify_site(site)
        write_json(site / 'release.json', metadata)
        link(site, release / 'site')
        write_json(release / 'release.json', metadata)
        with self.lock() if concurrent else nullcontext():
            if concurrent:
                self.require_publication_base(prior_release, prior_site)
            if publish_data and self.name == 'airo':
                # The rebuilt curve/status supersede the old cache; attach_state
                # normally seeds only missing files and would restore stale ones.
                for filename in ('eci_trend_current.json', 'eci_trend_status.json'):
                    source = code / AIRO / 'data' / filename
                    if source.is_file():
                        write_json(self.state / 'data' / filename, json.loads(source.read_text()))
            self.attach_state(code)
            receipt = self.activate(release, verify=True) if wait else self.activate(release)
            try:
                self.prune_locked()
            except (OSError, RuntimeError) as exc:
                print(f'Retention needs attention: {exc}', file=sys.stderr)
        return receipt

    def rollback(self):
        with self.deployment_lock(), self.lock():
            release = (self.root / 'previous').resolve(strict=True)
            if self.queue_enabled():
                builder = self.builder(release / 'code')
                if not builder or not builder[1]:
                    raise RuntimeError('Stop the queue workers and disable the job queue before rolling back to a release without queue support')
            self.verify_site(release / 'site')
            self.activate(release)
            print(json.dumps({'rolled_back': release.name}))

    def require_publication_base(self, release, prior_site):
        if (self.current.resolve() != release
                or (release / 'site').resolve() != prior_site):
            raise RuntimeError('Active publication changed while the candidate was being prepared')

    def publish_economic_site(self, release, site, receipt, set_stage):
        """Select the candidate only after the web host serves the exact files."""
        old_site = (release / 'site').resolve(strict=True)
        previous = self.release_metadata(release)
        current_snapshot = (previous.get('data_snapshot') or {}).get('sha256')
        url = eeai_operator.public_url(self.config)
        try:
            has_publisher = self.has_public_publisher()
        except ValueError:
            set_stage('publish_preflight')
            receipt['public_verification'] = {'url': url, 'result': 'unverifiable',
                                              'reason': 'invalid publisher configuration'}
            raise
        if not has_publisher or not url:
            set_stage('publish_preflight')
            reason = ('HTTPS public_url required' if not url else 'external public_publisher required')
            receipt['public_verification'] = {'url': url, 'result': 'unverifiable', 'reason': reason}
            raise RuntimeError(f'EEAI verified refresh: {reason}')
        self.verify_site(old_site)
        if not (old_site / 'release.json').is_file():
            raise RuntimeError('Previous publication lacks release.json for recovery')
        if current_snapshot and current_snapshot != data_snapshot(old_site, self.dashboard.downloads)['sha256']:
            raise RuntimeError('Previous publication differs from its recorded snapshot')
        metadata = {**previous, 'publication': 'rebuilt', 'publication_commit': previous['commit'],
                    'frontend_commit': previous['commit'],
                    'data_snapshot': {**data_snapshot(site, self.dashboard.downloads),
                                      'origin_commit': previous['commit'], 'source_release': site.name}}
        write_json(site / 'release.json', metadata)
        receipt.update(candidate_snapshot=metadata['data_snapshot']['sha256'], previous_snapshot=current_snapshot,
                       previous_publication=old_site.name)
        set_stage('transfer')
        try:
            try:
                self.publish_public(site, quiet=True)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                receipt['public_verification'] = {'url': url, 'source': 'public_publisher',
                                                  'result': 'unverifiable', 'reason': 'transfer failed'}
                raise RuntimeError(f'EEAI public_publisher transfer failed ({type(exc).__name__})') from None
            set_stage('verify_public')
            report = eeai_operator.check_public(self.config, site, metadata, content=True)
            receipt['public_verification'] = report
            if report['result'] != 'verified':
                raise RuntimeError(f"EEAI {report['source']} {report['url']}: {report['result']}")
            set_stage('select_publication')
            link(Path('site/release.json'), release / 'release.json')
            link(site, release / 'site')
        except Exception:
            # The old local selection is authoritative. Restore it publicly even
            # when the legacy publisher may already have rolled itself back.
            try:
                self.publish_public(old_site, quiet=True)
                old_report = eeai_operator.check_public(self.config, old_site, previous, content=True)
                receipt['recovery'] = ('restored' if old_report['result'] == 'verified'
                                       else 'republished_unverified')
            except Exception:
                receipt['recovery'] = 'failed'
            raise
        receipt.update(verified_at=datetime.now(timezone.utc).isoformat(),
                       data_snapshot_sha256=metadata['data_snapshot']['sha256'],
                       frontend_commit=metadata['frontend_commit'])

    def economic_refresh(self, release, site, env, receipt, set_stage, retry, *, prior_site, pass_fds):
        code = release / 'code'
        if retry:
            set_stage('load_retry')
            prior = json.loads((self.root / 'runs' / (retry + '.json')).read_text())
            saved = self.root / 'sites' / ('job-' + retry)
            with self.lock(), self.pin(saved):
                self.require_publication_base(release, prior_site)
                if (prior.get('kind') != 'refresh' or prior.get('status') != 'failed'
                        or prior.get('stage') not in ('transfer', 'verify_public', 'select_publication')
                        or prior.get('release') != release.name or prior.get('previous_publication') != prior_site.name
                        or prior.get('previous_snapshot') != (self.release_metadata(release).get('data_snapshot') or {}).get('sha256')):
                    raise RuntimeError('Retry requires a failed transfer or verification against the still-selected publication')
                if data_snapshot(saved, self.dashboard.downloads)['sha256'] != prior.get('candidate_snapshot'):
                    raise RuntimeError('Saved retry candidate differs from its receipt')
                shutil.copytree(saved, site, dirs_exist_ok=True)
        else:
            with (self.root / 'logs' / (receipt['key'] + '.log')).open('a') as log:
                set_stage('upstream')
                # Keep the invoking service's bypass semantics for the FRED fetch.
                fred_env = {k: v for k, v in env.items() if k not in ('NO_PROXY', 'no_proxy')}
                fred_env.update({k: os.environ[k] for k in ('NO_PROXY', 'no_proxy') if k in os.environ})
                run([code / '.venv/bin/python', *self.dashboard.refresh],
                    cwd=code / self.dashboard.project, env=fred_env, stdout=log, stderr=subprocess.STDOUT,
                    pass_fds=pass_fds)
                set_stage('build')
                self.build_data(code, site, env, stdout=log, stderr=subprocess.STDOUT, pass_fds=pass_fds)
        set_stage('validate')
        receipt['baseline'] = self.verify_economic_site(site)
        set_stage('select_base')
        with self.lock():
            self.require_publication_base(release, prior_site)
            self.publish_economic_site(release, site, receipt, set_stage)

    def schedule_enabled_at(self, scheduled_at):
        try:
            return self.queue_enabled_since() <= scheduled_at
        except FileNotFoundError:
            return False

    def resolve_resume_attempt(self, resume, job):
        """Find the saved attempt directory and partial run_id for a failed or interrupted survey job."""
        root_key = resume
        seen = set()
        while True:
            if root_key in seen:
                raise ValueError(f'Circular resume reference: {resume}')
            seen.add(root_key)
            prior_path = self.root / 'runs' / (root_key + '.json')
            if not prior_path.is_file():
                break
            prior = json.loads(prior_path.read_text())
            if prior.get('status') in ('succeeded', 'running'):
                raise ValueError(f"Cannot resume {root_key}: status is {prior.get('status')}")
            if prior.get('instrument') != job.get('instrument'):
                raise ValueError(f"Cannot resume {root_key}: instrument mismatch")
            parent = prior.get('resume_of')
            if not parent:
                break
            root_key = parent
        attempt_dir = self.state / 'attempts' / root_key
        if not attempt_dir.is_dir():
            raise ValueError(f'No saved attempt directory for {resume}')
        artifacts = sorted(p for p in attempt_dir.iterdir()
                           if (p.is_dir() and (p / 'answers.jsonl').is_file()) or (p.is_file() and p.suffix == '.jsonl'))
        if len(artifacts) != 1:
            raise ValueError(f'Expected one partial run to resume under {attempt_dir}')
        artifact, = artifacts
        run_id = artifact.stem if artifact.is_file() else artifact.name
        return attempt_dir, run_id

    def execute_job(self, key, job, scheduled_minute=None, *, retry=None, resume=None, latest_start=None, scheduled_at=None):
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', key):
            raise ValueError('Unsafe run key')
        if retry and (job['kind'] != 'refresh' or not re.fullmatch(r'[a-zA-Z0-9_-]+', retry) or retry == key):
            raise ValueError('Invalid refresh retry ID')
        if resume and (job['kind'] != 'forecast' or self.name == 'airo'
                       or not re.fullmatch(r'[a-zA-Z0-9_-]+', resume) or resume == key):
            raise ValueError('Invalid forecast resume ID')
        with ExitStack() as pins:
            with self.lock():
                receipt = self.root / 'runs' / (key + '.json')
                now = datetime.now(timezone.utc)
                if (latest_start is not None and now >= latest_start
                        or scheduled_minute is not None and now.replace(second=0, microsecond=0) != scheduled_minute):
                    return False
                if receipt.exists():
                    return False  # Includes interrupted/failed runs: no surprise paid retries.
                release = self.current.resolve(strict=True)
                code = release / 'code'
                changed = latest_start is not None and job not in self.jobs(code)
                disabled = scheduled_at is not None and not self.schedule_enabled_at(scheduled_at)
                if changed or disabled:
                    reason = 'Schedule disabled after this occurrence' if disabled else 'Scheduled job changed before launch'
                    skipped = {'key': key, 'job': job['id'], 'release': release.name,
                               'status': 'skipped', 'reason': reason,
                               'started': now.isoformat(), 'finished': now.isoformat()}
                    write_json(receipt, skipped)
                    return True
                survey_job = job['kind'] == 'forecast' and self.name != 'airo'
                instrument_spec = self.dashboard.forecast_instrument(job.get('instrument')) if survey_job else None
                resume_target = self.resolve_resume_attempt(resume, job) if resume else None
                site = self.root / 'sites' / ('job-' + key)
                prior_site = (release / 'site').resolve()
                pin_paths = [release, site]
                if prior_site.parent == self.root / 'sites':
                    pin_paths.append(prior_site)
                pass_fds = [pins.enter_context(self.pin(path)) for path in pin_paths]
                env = self.environment(code, site)
                started = {'key': key, 'job': job['id'], 'release': release.name,
                           'status': 'running', 'started': now.isoformat()}
                if survey_job and job.get('instrument'):
                    started['instrument'] = job['instrument']
                if resume:
                    started['resume_of'] = resume
                refresh = self.name == 'eeai' and job['kind'] == 'refresh'
                if refresh:
                    started.update(kind='refresh', stage='preflight')
                    if retry:
                        started['retry_of'] = retry
                write_json(receipt, started)
            ledger = self.root / 'runs' / (key + '.alerts.jsonl')
            airo = code / AIRO
            argv = {'refresh': [code / '.venv/bin/python', *self.dashboard.refresh],
                    'forecast': ['bash', airo / 'code/cron_run.sh'],
                    'news-poll': [code / '.venv/bin/python', airo / 'code/recent_news.py', 'poll'],
                    'forecastbench': ['bash', code / FORECASTBENCH / 'scripts/fb_cron.sh', job.get('due', '')],
                    'smoke': [code / '.venv/bin/python', '-c', 'import redlines, eeai, forecastbench, fri_forecaster, dashboard; print("scheduled runtime smoke passed")']}.get(job['kind'])
            if job['kind'] == 'smoke' and self.name != 'airo':
                argv = [code / '.venv/bin/python', *self.dashboard.forecast[:2], '--help']
            cwd = code if job['kind'] in ('forecastbench', 'smoke') else code / self.dashboard.project
            stage = 'preflight FAILED'
            launched = False

            def set_refresh_stage(value):
                started['stage'] = value
                write_json(receipt, started)

            try:
                env['FRI_ALERT_LEDGER'] = str(ledger)
                if job.get('paired_rationale_on') and key == job['id'] + '-' + date.fromisoformat(job['paired_rationale_on']).strftime('%Y%m%d'):
                    env['AIRO_PAIRED_RATIONALE'] = '1'
                due = ''
                if job['kind'] == 'forecast' and not survey_job:
                    due = output([code / '.venv/bin/python', '-m', 'redlines.experiments', 'due'], cwd=airo, env=env)
                    if not due.strip():
                        started.update(status='skipped', reason='No forecast conditions due')
                        return True
                expects_site = job['kind'] == 'refresh' or survey_job or any(len(row.split()) > 1 and row.split()[1] == 'publish'
                                   for row in due.splitlines())
                if job['kind'] == 'forecast' or (refresh and not retry):
                    with self.lock():
                        self.prune_locked()
                if job['kind'] != 'smoke':
                    self.require_space(publish_data=expects_site, job_kind=job['kind'])
                site.mkdir()
                if refresh:
                    self.economic_refresh(release, site, env, started, set_refresh_stage, retry,
                                          prior_site=prior_site, pass_fds=pass_fds)
                    started.update(status='succeeded', stage='verified')
                    return True
                stage = 'run FAILED'
                with (self.root / 'logs' / (key + '.log')).open('a') as log:
                    if job['kind'] == 'forecast':
                        run([code / '.venv/bin/python', '-m', 'fri_forecaster.panel_refresh'],
                            cwd=code, env=env, stdout=log, stderr=subprocess.STDOUT, pass_fds=pass_fds)
                        env['FRI_PANEL_REFRESHED'] = '1'
                        env['DASHBOARD_SCHEDULED_FORECAST'] = '1'
                    if survey_job:
                        if resume_target:
                            incoming, resume_run_id = resume_target
                            argv = [*self.project_command(code, instrument_spec.forecast, site, incoming),
                                    '--resume', resume_run_id]
                        else:
                            incoming = self.state / 'attempts' / key
                            argv = self.project_command(code, instrument_spec.forecast, site, incoming)
                    launched = True
                    try:
                        run(argv, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, pass_fds=pass_fds)
                    except subprocess.CalledProcessError as exc:
                        if job['kind'] != 'forecast' or exc.returncode != resolutions.NO_OPEN_TARGETS:
                            raise
                        started.update(status='skipped', reason='no open forecast targets')
                        return True
                if job['kind'] == 'forecastbench':
                    self.forecastbench_status(job['due'], require_uploaded=True, code=code, pass_fds=pass_fds)
                stage = 'publish FAILED'   # the run succeeded; what follows only publishes it
                if survey_job:
                    # The runners produce one file (EEAI) or directory (RSI/EEAI v0.2).
                    # Failed attempts stay private; later builds read completed runs only.
                    artifacts = list(incoming.iterdir())
                    if len(artifacts) != 1:
                        raise RuntimeError('Expected one completed survey run')
                    artifact, = artifacts
                    if instrument_spec.post_run:
                        run_id = artifact.stem if artifact.is_file() else artifact.name
                        post_argv = self.project_command(code, instrument_spec.post_run, site, incoming, run_id=run_id)
                        with (self.root / 'logs' / (key + '.log')).open('a') as log:
                            run(post_argv, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, pass_fds=pass_fds)
                    results = self.state / 'results'
                    results.mkdir(parents=True, exist_ok=True)
                    target = results / artifact.name
                    if target.exists():
                        raise RuntimeError(f'Run already exists: {artifact.name}')
                    artifact.rename(target)
                    with (self.root / 'logs' / (key + '.log')).open('a') as log:
                        self.build_data(code, site, env, stdout=log, stderr=subprocess.STDOUT, pass_fds=pass_fds)
                if expects_site or (site / 'index.html').exists():
                    self.verify_site(site)
                    snapshot = data_snapshot(site, self.dashboard.downloads)
                    with self.lock():
                        self.require_publication_base(release, prior_site)
                        meta = self.release_metadata(release)
                        meta.update(publication='rebuilt', publication_commit=meta['commit'], frontend_commit=meta['commit'],
                                    data_snapshot={**snapshot, 'origin_commit': meta['commit'], 'source_release': 'job-' + key})
                        write_json(site / 'release.json', meta)
                        self.publish_public(site)
                        link(Path('site/release.json'), release / 'release.json')
                        link(site, release / 'site')
                started.update(status='succeeded')
            except Exception as exc:
                failed_stage = started['stage'] if refresh else stage
                started.update(status='failed', error=type(exc).__name__, stage=failed_stage)
                # Keep the reason in the private log, including failures before launch.
                with (self.root / 'logs' / (key + '.log')).open('a') as log:
                    print(f'{failed_stage}: {type(exc).__name__}: {exc}', file=log)
                # Queued news-poll attempts are reconciled in finish_queued_job so
                # transient failures scheduled for retry do not emit noisy alerts.
                deferred_news_retry = job['kind'] == 'news-poll' and latest_start is not None
                if job['kind'] != 'smoke' and not deferred_news_retry and not paged(ledger):  # the job's own page says more than this one
                    failure = 'failed'
                    if job['kind'] == 'forecast':
                        failure = 'failed to publish dashboard' if stage == 'publish FAILED' else 'failed to produce forecast'
                    retry_note = 'It is not retried automatically.' if refresh else 'It is not retried.'
                    self.alert(job, f"{key}: {failure} ({type(exc).__name__}). {retry_note}",
                               log=self.root / 'logs' / (key + '.log'),
                               title=f'{failed_stage} FAILED' if refresh else stage)
                raise
            finally:
                try:
                    if launched and self.name == 'airo' and job['kind'] in ('forecast', 'forecastbench'):
                        with self.lock():
                            self.save_generated_data(code)
                    if launched and job['kind'] == 'forecast':
                        # A failed copy pages. It does not change the job status.
                        log_path = self.root / 'logs' / (key + '.log')
                        try:
                            with log_path.open('a') as log:
                                self.backup(stdout=log, stderr=subprocess.STDOUT)
                        except Exception as exc:
                            self.alert(job, f'{key}: results not copied to the bucket ({type(exc).__name__}). '
                                            'The next forecast job repeats the copy.', log=log_path, title='backup FAILED')
                finally:
                    started['finished'] = datetime.now(timezone.utc).isoformat()
                    write_json(receipt, started)
                    self.publish_stats(quiet=True)
            return True

    def report_unrun(self, jobs, now):
        """Page, once each, for a job that died mid-run and for one whose minute
        passed with no start (the scheduler was down, or busy with another job:
        jobs run one at a time). Neither is run late; the receipt says what happened."""
        with self.lock():   # held, so no job is running: a receipt that says so is a dead one
            runs = self.root / 'runs'
            for receipt in runs.glob('*.json'):
                if now.timestamp() - receipt.stat().st_mtime > 7 * 86400:
                    continue
                record = json.loads(receipt.read_text())
                if record.get('status') != 'running':
                    continue
                record.update(status='interrupted', finished=now.isoformat())
                write_json(receipt, record)
                job = next((j for j in jobs if j['id'] == record.get('job')), None)
                if job and job['kind'] != 'smoke':
                    self.alert(job, f"{record['key']} was running when the scheduler stopped. It is not resumed.",
                               log=self.root / 'logs' / (record['key'] + '.log'))
            # Only since this release and schedule were switched on: a job added with a past time was never due here.
            since = max(datetime.fromtimestamp(max(os.lstat(self.current).st_mtime, (self.root / 'jobs-enabled').stat().st_mtime), timezone.utc),
                        now - timedelta(days=2))
            for key, job, at in scheduled_between(jobs, since, now.replace(second=0, microsecond=0)):
                receipt = runs / (key + '.json')
                if receipt.exists():
                    continue
                if job['kind'] == 'forecast' and self.name == 'airo':
                    code = self.current.resolve(strict=True) / 'code'
                    try:
                        due = output([code / '.venv/bin/python', '-m', 'redlines.experiments',
                                      'due', '--date', at.date().isoformat()],
                                     cwd=code / AIRO, env=self.environment(code, self.root / 'tmp'))
                    except Exception as exc:
                        log = self.root / 'logs' / (key + '.log')
                        log.write_text(f'preflight FAILED: {type(exc).__name__}: {exc}\n')
                        write_json(receipt, {'key': key, 'job': job['id'], 'status': 'failed',
                                            'stage': 'preflight FAILED', 'error': type(exc).__name__,
                                            'started': at.isoformat(), 'finished': now.isoformat()})
                        self.alert(job, f'{key}: could not check the forecast schedule. It is not run late.',
                                   log=log, title='preflight FAILED')
                        continue
                    if not due.strip():
                        write_json(receipt, {'key': key, 'job': job['id'], 'status': 'skipped',
                                            'reason': 'No forecast conditions due',
                                            'started': at.isoformat(), 'finished': now.isoformat()})
                        continue
                write_json(receipt, {'key': key, 'job': job['id'], 'status': 'missed', 'started': at.isoformat(), 'finished': now.isoformat()})
                self.alert(job, f"{key} was due at {at:%Y-%m-%d %H:%M} UTC and never started: "
                           'the scheduler was not running, or was busy with another job. It is not run late.')

    def expire_job(self, row):
        job = row['job']
        key = row['key']
        if job['kind'] in RETIRED_KINDS:
            return 'skipped', 'Job kind retired'
        receipt = self.root / 'runs' / f'{key}.json'
        if receipt.exists():
            saved = json.loads(receipt.read_text())
            status, reason = saved['status'], saved.get('reason', row['reason'])
            if (job['kind'] == 'news-poll' and row['attempt'] > 0
                    and status in ('failed', 'interrupted')):
                sent = self.alert(job, f"{key} could no longer start within its retry window.",
                                  title='scheduled retry expired', require_delivery=True)
                return ('expired', row['reason']) if sent else None
            # An existing legacy execution already carries its own outcome.
            # Only receipts produced by this expiry reporter need a notice.
            if status != 'expired' and saved.get('scheduled') != row['scheduled']:
                return (status if status in TERMINAL_STATES else 'expired'), reason
        else:
            status, reason = 'expired', row['reason']
            if job['kind'] == 'forecast' and self.name == 'airo':
                code = self.current.resolve(strict=True) / 'code'
                try:
                    scheduled_date = datetime.fromisoformat(row['scheduled']).date().isoformat()
                    due = output([code / '.venv/bin/python', '-m', 'redlines.experiments',
                                  'due', '--date', scheduled_date],
                                 cwd=code / AIRO, env=self.environment(code, self.root / 'tmp'), timeout=30)
                except Exception as exc:
                    status, reason = 'failed', f'Could not check forecast schedule ({type(exc).__name__})'
                else:
                    if not due.strip():
                        status, reason = 'skipped', 'No forecast conditions due'
            write_json(receipt, {'key': key, 'job': job['id'], 'status': status, 'reason': reason,
                                 'scheduled': row['scheduled'], 'finished': row['finished']})
        if status != 'skipped' and not self.alert(
                job, f"{key} was due at {row['scheduled']}. {reason}. It never started.",
                title='scheduled job expired' if status == 'expired' else 'preflight FAILED',
                require_delivery=True):
            return None
        return status, reason

    def queue_tick(self, jobs, now):
        queue = self.job_queue()
        try:
            enabled_since = self.queue_enabled_since()
            active_since = datetime.fromtimestamp(os.lstat(self.current).st_mtime, timezone.utc)
        except FileNotFoundError:
            return
        since = max(active_since, enabled_since, now - timedelta(days=2))
        queue.discover(now, jobs, scheduled_between, self.root / 'runs', since, enabled_since=enabled_since)
        queue.expire(now)

    def report_queue_notices(self, now):
        queue = self.job_queue()
        if not queue.path.exists():
            return
        with (self.root / 'queue-notices.lock').open('a+') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            lock.seek(0)
            last_pass = lock.read().strip()
            try:
                if last_pass and now - datetime.fromisoformat(last_pass) < timedelta(minutes=1):
                    return
            except ValueError:
                pass  # A stopped worker may have left a partial timestamp.
            pending = queue.pending_expirations()
            if not pending:
                return
            lock.seek(0)
            lock.truncate()
            lock.write(now.isoformat())
            lock.flush()
            for row in pending:
                result = self.expire_job(row)
                if result is None:  # Leave this notice pending until a channel receives it.
                    break
                status, reason = result
                queue.mark_expiry_reported(row['key'], now, status=status, reason=reason)

    def tick(self):
        if not self.current.exists() or not (self.root / 'jobs-enabled').exists():
            return
        jobs = self.jobs(self.current / 'code')
        now = datetime.now(timezone.utc)
        if self.queue_enabled():
            self.queue_tick(jobs, now)
            return
        # During rollout legacy job launches and manual commands still share
        # the same lane locks. The queue becomes active after all releases upgrade.
        with self.lane_lock('forecast'), self.lane_lock('refresh'):
            if not (self.root / 'jobs-enabled').is_file():
                return
            if not self.queue_enabled():
                self.report_unrun(jobs, now)
                for key, job in due_jobs(jobs, now):
                    self.execute_job(key, job, scheduled_minute=now.replace(second=0, microsecond=0))
                return
        self.queue_tick(self.jobs(self.current / 'code'), datetime.now(timezone.utc))

    def attempt_key(self, row):
        return row['key'] if row['attempt'] == 1 else f"{row['key']}-retry-{row['attempt']}"

    def finish_queued_job(self, row):
        """Reconcile an execution receipt, including after a worker restart."""
        queue = self.job_queue()
        receipt = self.root / 'runs' / f'{self.attempt_key(row)}.json'
        if not receipt.is_file():
            return False
        result = json.loads(receipt.read_text())
        status = result['status']
        if status not in TERMINAL_STATES:
            return False
        now = datetime.now(timezone.utc)
        reason = result.get('reason', result.get('error'))
        if status in ('failed', 'interrupted') and queue.retry(row['key'], now, reason):
            return True
        if status == 'interrupted':
            key = self.attempt_key(row)
            self.alert(row['job'], f"{key}: {reason}. Inspect its saved results.",
                       log=self.root / 'logs' / f'{key}.log', title='run interrupted')
        elif status == 'failed' and row['job']['kind'] == 'news-poll':
            key = self.attempt_key(row)
            ledger = self.root / 'runs' / f'{key}.alerts.jsonl'
            if not paged(ledger):
                failed_stage = result.get('stage') or 'run FAILED'
                detail = result.get('error') or reason or 'failed'
                self.alert(row['job'],
                           f"{key}: failed ({detail}) after {row['attempt']} attempt(s). No further retries.",
                           log=self.root / 'logs' / f'{key}.log',
                           title=failed_stage)
        queue.finish(row['key'], status, now, reason)
        return True

    def recover_worker(self, lane):
        """Reconcile abandoned queue claims and manual runs under the lane lock."""
        now = datetime.now(timezone.utc)
        queue = self.job_queue()
        rows = queue.list(['running'])
        attempts = {self.attempt_key(row) for row in rows}
        live = False
        for row in rows:
            if row['lane'] != lane or self.finish_queued_job(row):
                continue
            key = self.attempt_key(row)
            if self.pinned(self.root / 'sites' / f'job-{key}'):
                live = True
                continue
            path = self.root / 'runs' / f'{key}.json'
            result = json.loads(path.read_text()) if path.is_file() else {
                'key': key, 'job': row['job']['id'], 'kind': row['job']['kind'], 'started': row['started']}
            result.update(status='interrupted', finished=now.isoformat(),
                          reason='Worker exited during the run')
            write_json(path, result)
            self.finish_queued_job(row)

        # Receipts also cover authorized manual runs and pre-queue executions.
        # Examine recent files only. Older IDs still cannot launch a second run.
        known_jobs = None
        for path in (self.root / 'runs').glob('*.json'):
            if path.stem in attempts or now.timestamp() - path.stat().st_mtime > 7 * 86400:
                continue
            result = json.loads(path.read_text())
            if result.get('status') != 'running':
                continue
            kind = result.get('kind')
            if kind is None:
                if known_jobs is None:
                    try:
                        known_jobs = {job['id']: job['kind'] for job in self.jobs(self.current / 'code')}
                    except FileNotFoundError:
                        known_jobs = {}
                kind = known_jobs.get(result.get('job'))
                if kind is None and result.get('job') == self.name:
                    kind = 'forecast'
            if kind is None or lane_for({'kind': kind}) != lane:
                continue
            if self.pinned(self.root / 'sites' / f'job-{path.stem}'):
                live = True
                continue
            result.update(status='interrupted', finished=now.isoformat(), reason='Run process exited')
            write_json(path, result)
            if kind != 'smoke':
                self.alert({'kind': kind}, f'{path.stem}: Run process exited. Inspect its saved results.',
                           log=self.root / 'logs' / f'{path.stem}.log', title='run interrupted')
        return live

    def work_once(self, lane, *, recover=True):
        """Claim and handle one occurrence while the caller owns the lane lock."""
        if not self.current.exists() or not (self.root / 'jobs-enabled').is_file() or not self.queue_enabled():
            return False
        if recover and self.recover_worker(lane):
            return False
        queue = self.job_queue()
        row = queue.claim(lane, datetime.now(timezone.utc))
        if not row:
            return False
        job, key = row['job'], row['key']
        scheduled_at = datetime.fromisoformat(row['scheduled'])
        try:
            enabled = scheduled_at >= self.queue_enabled_since()
        except FileNotFoundError:
            enabled = False
        if not enabled:
            queue.finish(key, 'skipped', datetime.now(timezone.utc), 'Schedule disabled after this occurrence')
            return True
        if job['kind'] in RETIRED_KINDS:
            queue.finish(key, 'skipped', datetime.now(timezone.utc), 'Job kind retired')
            return True
        try:
            started = self.execute_job(self.attempt_key(row), job, scheduled_at=scheduled_at,
                                       latest_start=datetime.fromisoformat(row['latest_start']))
        except Exception:
            # The runner writes and alerts on an execution failure itself.
            if not self.finish_queued_job(row):
                raise
        else:
            if not self.finish_queued_job(row):
                if started:
                    raise RuntimeError(f'{key}: execution returned with no terminal receipt')
                queue.finish(key, 'expired', datetime.now(timezone.utc), 'Latest start time passed')
        return True

    def worker_runtimes(self):
        directory = Path(os.environ.get('DASHBOARD_CONFIG_DIR', '/etc/fri-dashboards'))
        runtimes = [self]
        for path in sorted(directory.glob('*.json')):
            if path.stem == self.name or path.is_dir():
                continue
            try:
                config = json.loads(path.read_text())
                if not isinstance(config, dict) or (
                        'dashboard' not in config
                        and not (path.stem == 'airo' and isinstance(config.get('root'), str) and config['root'].strip())):
                    continue
                if config.get('dashboard', 'airo') != path.stem:
                    raise ValueError('Dashboard differs from its runtime configuration')
                runtime = Runtime(config, config_path=path)
                if runtime.queue_authority() == self.queue_authority():
                    runtimes.append(runtime)
            except (OSError, ValueError, KeyError, TypeError) as error:
                print(f'Skipping dashboard configuration {path.name}: {error}', file=sys.stderr, flush=True)
        return runtimes

    def worker_pass(self, lane, *, maintain):
        """Check all associated runtimes and dispatch one ready job from each."""
        runtimes = self.worker_runtimes()
        ready = []
        now = datetime.now(timezone.utc)
        for runtime in runtimes:
            try:
                if runtime.job_queue().has_work(lane, now):
                    ready.append(runtime)
            except Exception as error:
                print(f'{runtime.name} {lane} queue: {error}', file=sys.stderr, flush=True)
        if not ready and not maintain:
            return False

        lane_busy = False
        for runtime in runtimes:
            try:
                lane_busy = runtime.recover_worker(lane) or lane_busy
            except Exception as error:
                print(f'{runtime.name} {lane} recovery: {error}', file=sys.stderr, flush=True)
                if runtime in ready:
                    ready.remove(runtime)
        if lane_busy:
            return False

        handled = False
        for runtime in ready:
            try:
                handled = runtime.work_once(lane, recover=False) or handled
            except Exception as error:
                # Queue claims are reconciled on the next pass.
                print(f'{runtime.name} {lane} worker: {error}', file=sys.stderr, flush=True)
        return handled

    def worker_notices(self):
        for runtime in self.worker_runtimes():
            try:
                runtime.report_queue_notices(datetime.now(timezone.utc))
            except Exception as error:
                print(f'{runtime.name} scheduled notice: {error}', file=sys.stderr, flush=True)

    def worker(self, lane, *, once=False):
        release = Path(__file__).resolve().parents[2]
        maintenance_due = 0
        notices = None
        while True:
            handled = False
            if self.queue_enabled():
                active_code = self.current.resolve(strict=True) / 'code'
                if active_code != release:
                    if notices is not None and notices.is_alive():
                        notices.join(timeout=2)
                        continue
                    # Load current scheduler code between jobs. It then pins
                    # the release selected for each job while that job executes.
                    argv = [sys.executable, str(active_code / LAUNCHER), '--config', str(self.config_path),
                            'worker', '--lane', lane]
                    if once:
                        argv.append('--once')
                    os.execv(sys.executable, argv)
                maintain = time.monotonic() >= maintenance_due
                with self.lane_lock(lane, wait=False) as owns_lane:
                    if owns_lane:
                        handled = self.worker_pass(lane, maintain=maintain)
                if maintain:
                    if once:
                        self.worker_notices()
                    elif notices is None or not notices.is_alive():
                        notices = Thread(target=self.worker_notices, daemon=True)
                        notices.start()
                    maintenance_due = time.monotonic() + 60
            else:
                maintenance_due = 0
            if once:
                return
            if not handled:
                time.sleep(2)

    def refresh(self, key, retry):
        try:
            jobs = [job for job in self.jobs(self.current / 'code') if job['kind'] == 'refresh']
        except FileNotFoundError:
            jobs = []
        if len(jobs) != 1:
            raise ValueError('Select an active EEAI release with one registered economic refresh job')
        key = key or 'eeai-refresh-' + uuid.uuid4().hex[:12]
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', key):
            raise ValueError('Invalid refresh run ID')
        if retry and (not re.fullmatch(r'[a-zA-Z0-9_-]+', retry) or retry == key):
            raise ValueError('Invalid refresh retry ID')
        receipt = self.root / 'runs' / (key + '.json')
        try:
            with self.lane_lock('refresh'):
                self.execute_job(key, jobs[0], retry=retry)
        except Exception:
            if not receipt.is_file():
                raise RuntimeError('Unable to create the EEAI refresh receipt') from None
        result = json.loads(receipt.read_text())
        if result.get('job') != jobs[0]['id'] or result.get('retry_of') != retry:
            raise ValueError('Refresh run ID already belongs to a different request')
        print(json.dumps(result, indent=2))
        return result.get('stage') == 'verified' and result['status'] == 'succeeded'

    def doctor(self):
        report = {'hostname': socket.gethostname(), 'project': self.name}
        scheduler, route, env_source = eeai_operator.scheduler(self.config)
        scheduler.update(jobs_enabled=(self.root / 'jobs-enabled').exists(), environment_source=env_source)
        scheduler['installation_matches'] = eeai_operator.installation_matches(route, self.config_path, self.name)
        report['scheduler'] = scheduler
        worker_ok = True
        if self.queue_enabled():
            worker, route, source = eeai_operator.refresh_worker(self.config)
            worker['environment_source'] = source
            worker['installation_matches'] = eeai_operator.installation_matches(route, self.config_path, self.name)
            report['refresh_worker'] = worker
            worker_ok = worker['active'] and worker['enabled'] and worker['installation_matches'] is True
        report['https_proxy_settings'] = 'unknown'
        report['fred'] = {'destination': eeai_operator.FRED_HOST, 'route': 'unknown', 'result': 'unverifiable'}
        if route is not None:
            report['https_proxy_settings'] = ('matched' if eeai_operator.proxy_settings(route)
                                                == eeai_operator.proxy_settings(os.environ) else 'mismatched')
            report['fred'] = eeai_operator.check_fred(route)
        report['completed_runs'] = {'source': 'state/results',
                                    'result': ('run_files_present' if any(p.is_file() for pattern in ('*.jsonl', '*/answers.jsonl')
                                                                         for p in (self.state / 'results').glob(pattern))
                                               else 'missing_run_files')}
        try:
            active = self.current.resolve(strict=True)
            metadata = self.release_metadata(active)
            if metadata.get('dashboard') != self.name:
                raise ValueError('Selected release belongs to another runtime')
            report['release'] = {'release': active.name, 'code_commit': metadata.get('commit'),
                                 'frontend_commit': eeai_operator.frontend_commit(metadata),
                                 'data_snapshot_sha256': (metadata.get('data_snapshot') or {}).get('sha256')}
        except (AttributeError, OSError, TypeError, ValueError):
            metadata = {}
            report['release'] = None
        report['public_delivery'] = eeai_operator.check_public(self.config, None, metadata)
        print(json.dumps(report, indent=2))
        return (report['release'] is not None and report['https_proxy_settings'] == 'matched'
                and report['fred']['result'] == 'missing_key_response'
                and report['public_delivery']['result'] == 'verified'
                and report['completed_runs']['result'] == 'run_files_present'
                and scheduler['timer_dispatches_service'] is True and scheduler['timer_activity'] == 'active'
                and scheduler['timer_enablement'] in ('enabled', 'enabled-runtime')
                and scheduler['jobs_enabled'] and scheduler['installation_matches'] is True
                and scheduler['minute_calendar'] is True and worker_ok)

    def economic_status(self, release, site, jobs, enabled, receipts, now):
        baseline = {'source': 'unknown', 'as_of': None}
        if site:
            try:
                baseline = self.published_baseline(site)
            except (KeyError, OSError, RuntimeError, TypeError, ValueError):
                pass  # Imported publications may predate the EEAI data block.
        economic_jobs = [job for job in jobs if job['kind'] == 'refresh']
        ids = {'eeai-economic-data', *(job['id'] for job in economic_jobs)}
        refreshes = [r for r in receipts if r.get('kind') == 'refresh' or r.get('job') in ids]
        verified = max((r for r in refreshes if r.get('status') == 'succeeded' and r.get('verified_at')
                        and r.get('stage') == 'verified'), key=lambda r: r['verified_at'], default=None)
        failed = next((r for r in refreshes if r.get('status') in ('failed', 'missed', 'expired', 'interrupted')), None)
        timer, triggers = eeai_operator.scheduler_timer(self.config)
        state, upcoming = 'disabled', None
        if enabled:
            service = self.config.get('scheduler_service', 'fri-dashboard-tick.service')
            if (timer['timer_activity'] == 'unknown'
                    or (timer['timer_activity'] == 'active' and (not triggers or timer['minute_calendar'] is not True))):
                state = 'unknown'
            elif timer['timer_activity'] == 'active' and service in triggers:
                unit = eeai_operator.unit_properties(service, ('ExecStart', 'LoadState'))
                _, runs_tick = eeai_operator.tick_command(unit)
                if runs_tick:
                    recurring = [job for job in economic_jobs if 'at' not in job]
                    future = [at for _, _, at in scheduled_between(recurring, now, now + timedelta(days=8))]
                    future.extend(at for job in economic_jobs if 'at' in job
                                  and (at := datetime.fromisoformat(job['at'].replace('Z', '+00:00'))) > now)
                    state = 'scheduled' if future else 'unscheduled'
                    upcoming = min(future).isoformat() if future else None
                else:
                    state = 'unknown'
        return {'frontend_commit': eeai_operator.frontend_commit(release or {}), 'published_baseline': baseline,
                'latest_verified_refresh': verified, 'latest_refresh_failure': failed,
                'economic_schedule': {**timer, 'state': state, 'next_scheduled_utc': upcoming}}

    def alert_home(self):
        return self.queue_authority() / 'home'

    def alert_log_paths(self):
        """Configured JSONL file alert channel paths, or fallback alerts.jsonl if present."""
        paths = []
        seen = set()

        def add(path):
            resolved = Path(path)
            key = str(resolved)
            if key not in seen:
                seen.add(key)
                paths.append(resolved)

        home = self.alert_home()
        candidates = []
        if os.environ.get('FRI_ALERTS_FILE'):
            candidates.append(Path(os.environ['FRI_ALERTS_FILE']).expanduser())
        candidates.append(home / '.config/fri-forecaster/alerts.json')
        for alerts_file in candidates:
            try:
                if not alerts_file.is_file():
                    continue
                data = json.loads(alerts_file.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            found = False
            for ch in data.get('channels') or []:
                if isinstance(ch, dict) and ch.get('kind') == 'file':
                    raw = ch.get('path')
                    if isinstance(raw, str) and raw.strip():
                        raw = raw.strip()
                        add(home / raw[2:] if raw.startswith('~/') else Path(raw).expanduser())
                        found = True
            if found:
                return paths
        for fallback in (self.root / 'alerts.jsonl', self.queue_authority() / 'alerts.jsonl'):
            if fallback.is_file():
                add(fallback)
        return paths

    def recent_alerts(self, *, receipts=None, scheduled_runs=None, now=None,
                      since_hours=ALERT_STATUS_WINDOW_HOURS, limit=ALERT_STATUS_LIMIT):
        """Recent alerts for this dashboard from configured JSONL file channels.

        Suppresses job-failure alerts whose occurrence later recovered on a retry,
        while keeping soft/exit-0 alerts (backup FAILED, publish FAILED, ECI trend,
        ensemble changed, missing API key, etc.) and unrecovered page alerts.
        """
        now = now or datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=since_hours)
        receipts = list(receipts or [])
        scheduled_runs = list(scheduled_runs or [])

        failed_keys = set()
        succeeded_keys = set()
        recovered_occurrences = set()
        retried_succeeded_occurrences = set()
        known_keys = set()
        known_occurrences = set()

        for run in (*receipts, *scheduled_runs):
            if not isinstance(run, dict):
                continue
            key = run.get('key')
            run_status = run.get('status')
            if isinstance(key, str) and key:
                known_keys.add(key)
                occ = alert_occurrence_key(key)
                known_occurrences.add(occ)
                if run_status in ('failed', 'missed', 'interrupted', 'expired'):
                    failed_keys.add(key)
                elif run_status == 'succeeded':
                    succeeded_keys.add(key)
                    recovered_occurrences.add(occ)
                    if key != occ or int(run.get('attempt') or 0) > 1:
                        retried_succeeded_occurrences.add(occ)
            retry_of = run.get('retry_of')
            if isinstance(retry_of, str) and retry_of:
                known_keys.add(retry_of)
                occ = alert_occurrence_key(retry_of)
                known_occurrences.add(occ)
                if run_status == 'succeeded':
                    recovered_occurrences.add(occ)
                    retried_succeeded_occurrences.add(occ)

        for key in failed_keys:
            occ = alert_occurrence_key(key)
            if occ in recovered_occurrences:
                retried_succeeded_occurrences.add(occ)

        def extract_run_key(entry):
            log = entry.get('log')
            if isinstance(log, str) and log.strip():
                stem = Path(log.strip()).stem
                if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', stem):
                    return stem
            message = entry.get('message')
            if isinstance(message, str) and message:
                match = ALERT_KEY_PREFIX.match(message.strip())
                if match:
                    candidate = match.group(1)
                    if candidate in known_keys or alert_occurrence_key(candidate) in known_occurrences:
                        return candidate
            return None

        def matches_dashboard(entry):
            deployment = entry.get('deployment')
            severity = entry.get('severity')
            if deployment == self.name or deployment == 'panel':
                return True
            if self.name == 'airo' and deployment == 'forecastbench' and severity == 'page':
                return True
            return False

        collected = []
        for path in self.alert_log_paths():
            try:
                lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
            except OSError:
                continue
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict) or not matches_dashboard(entry):
                    continue
                at = parse_alert_time(entry.get('at'))
                if at is None or at < cutoff:
                    continue
                severity = entry.get('severity')
                title = entry.get('title')
                if severity not in ('page', 'notice') or not isinstance(title, str) or not title.strip():
                    continue
                title = ' '.join(title.split())[:120]
                run_key = extract_run_key(entry)
                if run_key and title not in SOFT_ALERT_TITLES:
                    occ = alert_occurrence_key(run_key)
                    if occ in retried_succeeded_occurrences and (
                        run_key in failed_keys or run_key not in succeeded_keys
                    ):
                        continue
                item = {
                    'at': at.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                    'deployment': entry['deployment'],
                    'severity': severity,
                    'title': title,
                }
                if title == 'ensemble changed':
                    change = parse_ensemble_change(entry.get('message'))
                    if change:
                        item['was'] = change['was']
                        item['now'] = change['now']
                if run_key:
                    item['run_key'] = run_key
                collected.append((at, item))

        collected.sort(key=lambda pair: pair[0], reverse=True)
        deduped = []
        seen_items = set()
        for _, item in collected:
            dedupe_key = (item['deployment'], item['severity'], item['title'],
                          alert_occurrence_key(item['run_key']) if 'run_key' in item else None)
            if dedupe_key in seen_items:
                continue
            seen_items.add(dedupe_key)
            deduped.append(item)
            if len(deduped) >= limit:
                break
        return deduped

    def ensemble_key_status(self):
        """Read-only Rule B API-key preflight for all dashboards (AIRO, EEAI, RSI).

        Returns public-safe metadata (model/lab/ECI/env var names, never key
        values or paths), or None when no ECI snapshot is present.
        """
        authority = self.queue_authority()
        panel_dir = authority / 'state' / 'data'
        if not panel_dir.is_dir():
            return None
        forecaster_dir = str(Path(__file__).resolve().parents[1] / 'forecaster')
        if forecaster_dir not in sys.path:
            sys.path.insert(0, forecaster_dir)
        from fri_forecaster import eci as eci_mod, keys as keys_mod, panel as panel_mod
        snaps = eci_mod.snapshots(panel_dir)
        if not snaps:
            return None
        day, path = snaps[-1]
        env_file = authority / 'home' / '.config' / 'fri-forecaster' / 'env'
        present = {k: bool(v) for k, v in keys_mod.parse_env(env_file).items() if v}
        check = panel_mod.validate_ensemble_keys(
            eci_mod.ranked(path),
            panel_mod.models(snapshot_dir=panel_dir),
            snapshot_name=path.name,
            rule=panel_mod.RULE_LAB,
            env=present,
        )
        return {
            'ok': check['ok'],
            'rule': check['rule'],
            'snapshot': day.isoformat(),
            'missing': [
                {
                    'model': item['model'],
                    'lab': item['lab'],
                    'eci': round(float(item['eci']), 2),
                    'env_vars': list(item['env_vars']),
                }
                for item in check['missing_keys']
            ],
        }

    def forecast_service_status(self, *, now=None):
        """Read-only, public-safe health check for forecast-prod's shared job service.

        Runs on AIRO (where the shared forecast service is expected in production)
        or any dashboard whose runtime config explicitly sets
        `forecast_service_config`. Set `forecast_service_config` to `false` (or
        `FRI_FORECAST_SERVICE_CONFIG=disabled`) to opt out on installations
        without the forecast service.
        """
        try:
            configured = self.config.get('forecast_service_config')
            if configured is False:
                return None
            if configured is not None:
                if not isinstance(configured, str) or not configured.strip():
                    return {'ok': False, 'config_error': 'invalid_config'}
                cfg_path = Path(configured.strip())
            elif self.name == 'airo':
                env_val = os.environ.get('FRI_FORECAST_SERVICE_CONFIG')
                if env_val is not None:
                    stripped = env_val.strip()
                    if stripped.lower() in ('0', 'false', 'off', 'none', 'disabled'):
                        return None
                    cfg_path = Path(stripped) if stripped else service_health.DEFAULT_SERVICE_CONFIG
                else:
                    cfg_path = service_health.DEFAULT_SERVICE_CONFIG
            else:
                return None
            return service_health.collect_service_health(config_path=cfg_path, now=now)
        except OSError:
            return {'ok': False, 'config_error': 'unreadable_config'}
        except Exception:  # noqa: BLE001 - never break dashboard status; surface public-safe failure
            return {'ok': False, 'config_error': 'check_failed'}

    def status(self):
        active = self.current.resolve() if self.current.exists() else None
        site = (active / 'site').resolve() if active else None
        release, jobs = None, []
        if active:
            try:
                release = self.release_metadata(active, site)
                if self.name == 'eeai' and release.get('dashboard') != self.name:
                    release = None
            except (AttributeError, OSError, TypeError, ValueError):
                if self.name != 'eeai':
                    raise
                release = None
            try:
                jobs = self.jobs(active / 'code')
            except FileNotFoundError:
                if self.name != 'eeai':
                    raise
        enabled = (self.root / 'jobs-enabled').exists()
        receipts = sorted((json.loads(p.read_text()) for p in (self.root / 'runs').glob('*.json')),
                          key=lambda receipt: receipt.get('started', ''), reverse=True)
        now = datetime.now(timezone.utc)
        scheduled_runs = self.job_queue().list()
        status = {'storage': self.storage_status() if self.root.exists() else None, 'release': release,
                  'jobs_enabled': enabled, 'jobs': jobs, 'recent_runs': receipts[:10],
                  'scheduled_runs': scheduled_runs,
                  'recent_alerts': self.recent_alerts(receipts=receipts, scheduled_runs=scheduled_runs, now=now)}
        ensemble_keys = self.ensemble_key_status()
        if ensemble_keys is not None:
            status['ensemble_keys'] = ensemble_keys
        forecast_service = self.forecast_service_status(now=now)
        if forecast_service is not None:
            status['forecast_service'] = forecast_service
        if self.name == 'eeai':
            status.update(self.economic_status(release, site, jobs, enabled, receipts, now))
        print(json.dumps(status, indent=2))

    def sync_secrets(self, *, config_path=None, dry_run=False, best_effort=False):
        import sync_gcp_secrets
        cfg_path = config_path or sync_gcp_secrets.DEFAULT_CONFIG_PATH
        result = sync_gcp_secrets.sync_secrets(
            config_path=cfg_path,
            airo_config=self.config_path,
            env_file=self.home / '.config/fri-forecaster/env',
            dry_run=dry_run,
            best_effort=best_effort,
        )
        stream = sys.stderr if result.status in ('error', 'fallback') else sys.stdout
        print(sync_gcp_secrets._format_human_summary(result), file=stream)
        return result.status != 'error'

    def serve(self):
        runtime = self
        class Handler(SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                # Pin the whole HTTP response to one publication, even during activation.
                root = (runtime.current / 'site').resolve()
                super().__init__(*args, directory=str(root), **kwargs)
            def address_string(self):
                return 'ingress'
            def list_directory(self, path):
                self.send_error(404)
            def log_message(self, *args):
                pass
        sock = Path(self.config['socket'])
        sock.unlink(missing_ok=True)
        server = ThreadingUnixStreamServer(str(sock), Handler)
        os.chmod(sock, 0o660)
        server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default=os.environ.get('AIRO_RUNTIME_CONFIG', str(Path.home() / '.config/airo/runtime.json')))
    parser.add_argument('command', choices=['deploy', 'rollback', 'status', 'tick', 'worker', 'serve', 'smoke', 'probe', 'prune', 'storage', 'build-release',
                                            'configure-forecastbench', 'forecastbench-status', 'check-forecastbench-upload', 'run-dashboard', 'republish',
                                            'publish-stats', 'doctor', 'refresh', 'backup', 'sync-secrets'])
    parser.add_argument('--upload-prefix', help='configure-forecastbench: gs://bucket/team-prefix/binary; key JSON on stdin')
    parser.add_argument('--once', action='store_true', help='worker: make one pass without waiting')
    parser.add_argument('--lane', choices=('forecast', 'refresh'), help='worker: select a scheduled job lane')
    parser.add_argument('--history', action='store_true', help='forecastbench-status: show per-set events')
    parser.add_argument('--due', help='check-forecastbench-upload: round folder date for a .txt access probe')
    parser.add_argument('--commit')
    parser.add_argument('--wait', action='store_true', help='EEAI deploy: wait for required checks and verify the served release')
    parser.add_argument('--release', help='build-release only (deploy runs it in the candidate): the checked-out release to build')
    parser.add_argument('--concurrent-build', action='store_true',
                        help='build-release: parent deploy preserves the candidate while jobs run')
    publication = parser.add_mutually_exclusive_group()
    publication.add_argument('--keep-publication', action='store_true', help='Retain the entire website while deploying code and schedules')
    publication.add_argument('--publish-data', action='store_true', help='Rebuild and validate forecast data as part of deployment; never launches forecast jobs')
    parser.add_argument('--run-id', help='unique durable receipt ID (required for a paid manual run)')
    parser.add_argument('--instrument', help='run-dashboard: optional forecast instrument (e.g. composed for EEAI)')
    parser.add_argument('--resume', metavar='RUN_ID', help='run-dashboard: resume a failed or incomplete forecast attempt without paying for finished models again')
    parser.add_argument('--verify', action='store_true', help='refresh: require verification of the served publication')
    parser.add_argument('--dry-run', action='store_true', help='probe/sync-secrets: check without calling models or writing env file')
    parser.add_argument('--best-effort', action='store_true', help='sync-secrets: keep existing local env file and exit 0 if Secret Manager is unavailable')
    parser.add_argument('--secrets-config', help='sync-secrets: override path to secrets-sync.json')
    parser.add_argument('--retry', metavar='RUN_ID', help='refresh: retry publication of a failed verified-refresh candidate')
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text())
    if args.wait and (config.get('dashboard') != 'eeai' or args.command not in ('deploy', 'build-release')):
        parser.error('--wait applies to EEAI deployment only')
    if args.command in ('doctor', 'refresh') and config.get('dashboard') != 'eeai':
        parser.error('This operator command is available only for EEAI')
    if args.command == 'refresh' and not args.verify:
        parser.error('EEAI refresh requires --verify')
    if args.command != 'refresh' and (args.verify or args.retry):
        parser.error('--verify and --retry apply to EEAI refresh')
    if args.command != 'run-dashboard' and (args.instrument or args.resume):
        parser.error('--instrument and --resume apply to run-dashboard')
    read_only = config.get('dashboard') == 'eeai' and args.command in ('doctor', 'status')
    if args.dry_run and args.command not in ('probe', 'sync-secrets'):
        parser.error('--dry-run applies to probe and sync-secrets')
    if (args.best_effort or args.secrets_config) and args.command != 'sync-secrets':
        parser.error('--best-effort and --secrets-config apply to sync-secrets')
    if args.command == 'sync-secrets' and config.get('dashboard', 'airo') != 'airo':
        parser.error('sync-secrets is managed by the AIRO runtime')
    if args.once and args.command != 'worker':
        parser.error('--once applies to worker')
    if (args.command == 'worker') != bool(args.lane):
        parser.error('--lane is required for worker and applies only to worker')
    if args.history and args.command != 'forecastbench-status':
        parser.error('--history applies to forecastbench-status')
    runtime = Runtime(config, config_path=args.config, read_only=read_only or args.command in ('forecastbench-status', 'sync-secrets'))
    if args.command == 'deploy': runtime.deploy(args.commit, keep_publication=args.keep_publication, publish_data=args.publish_data, wait=args.wait)
    elif args.command == 'build-release':
        runtime.build_release(args.release, args.commit, keep_publication=args.keep_publication,
                              publish_data=args.publish_data, wait=args.wait, concurrent=args.concurrent_build)
    elif args.command == 'run-dashboard':
        if not args.run_id:
            parser.error('run-dashboard requires --run-id')
        job = {'id': runtime.name, 'kind': 'forecast'}
        if args.instrument:
            try:
                runtime.dashboard.forecast_instrument(args.instrument)
            except ValueError as exc:
                parser.error(str(exc))
            job['instrument'] = args.instrument
        with runtime.lane_lock('forecast'):
            runtime.execute_job(args.run_id, job, resume=args.resume)
        receipt = json.loads((runtime.root / 'runs' / (args.run_id + '.json')).read_text())
        print(json.dumps(receipt, indent=2))
        if receipt.get('status') not in ('succeeded', 'skipped'):
            raise SystemExit(1)
    elif args.command == 'smoke':
        with runtime.lane_lock('forecast'):
            runtime.execute_job(args.run_id or 'smoke-' + uuid.uuid4().hex[:12], {'id': 'smoke', 'kind': 'smoke'})
    elif args.command == 'worker': runtime.worker(args.lane, once=args.once)
    elif args.command in ('configure-forecastbench', 'check-forecastbench-upload', 'forecastbench-status') and runtime.name != 'airo':
        parser.error('ForecastBench is managed by the AIRO runtime')
    elif args.command == 'configure-forecastbench': runtime.configure_forecastbench(args.upload_prefix, json.load(sys.stdin))
    elif args.command == 'check-forecastbench-upload': runtime.check_forecastbench_upload(args.due)
    elif args.command == 'forecastbench-status': runtime.forecastbench_status(args.due, args.history)
    elif args.command == 'publish-stats':
        ok = runtime.publish_stats(strict=True)
        if not ok:
            print('r2_publish not configured; stats not uploaded', file=sys.stderr)
            raise SystemExit(1)
    elif args.command == 'doctor': raise SystemExit(0 if runtime.doctor() else 1)
    elif args.command == 'probe': raise SystemExit(0 if runtime.probe_panel(args.dry_run) else 1)
    elif args.command == 'sync-secrets':
        ok = runtime.sync_secrets(config_path=args.secrets_config, dry_run=args.dry_run, best_effort=args.best_effort)
        raise SystemExit(0 if ok else 1)
    elif args.command == 'refresh':
        try:
            ok = runtime.refresh(args.run_id, args.retry)
        except ValueError as exc:
            parser.error(str(exc))
        raise SystemExit(0 if ok else 1)
    else: getattr(runtime, args.command)()


if __name__ == '__main__':
    main()
