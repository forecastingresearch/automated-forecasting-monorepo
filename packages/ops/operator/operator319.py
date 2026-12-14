#!/usr/bin/python3 -I
"""Root-owned forced SSH command and fixed sudo entry points."""
import collections
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import syslog
import tempfile

SELF = '/usr/local/sbin/forecast-operator'
UNITS = {'api': 'fri-forecastd.service', 'worker': 'fri-forecast-worker.service'}
READ = ('status', 'logs')
EXTENDED = ('stop-tunnel', 'start-tunnel', 'check-restore', 'recover', 'deploy-service', 'rollback-service')
CHANGE = ('verify', 'preserve', 'stop-api', 'stop-worker', 'start-api', 'start-worker') + EXTENDED
ROOT = Path('/srv/forecasts')
JOBS = ROOT / 'jobs'
VAULT = Path('/var/lib/forecast-evidence')


def check(*args):
    return subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=120).decode()


def status(*, inventory=False):
    # Keep tunnel controls separate from the API and worker routes.
    units = dict(UNITS)
    properties = 'LoadState,ActiveState,NRestarts,TasksCurrent'
    if inventory:
        units['tunnel'] = 'cloudflared-forecastd.service'
        properties += ',UnitFileState,NeedDaemonReload'
    result = {}
    for name, unit in units.items():
        fields = dict(line.split('=', 1) for line in check(
            '/usr/bin/systemctl', 'show', '-p', properties,
            unit).splitlines())
        if name == 'tunnel' and fields.get('LoadState') != 'loaded':
            result[name] = {'state': 'unknown'}
            continue
        if fields['LoadState'] != 'loaded' or fields['ActiveState'] not in (
                'active', 'inactive', 'failed', 'activating', 'deactivating', 'reloading'):
            raise ValueError
        result[name] = dict(state=fields['ActiveState'], restarts=int(fields['NRestarts']),
                            tasks=int(fields['TasksCurrent']) if fields['TasksCurrent'].isdigit() else None)
        if inventory:
            row = result[name]
            row['disabled'] = fields.get('UnitFileState') == 'disabled'
            row['reload_pending'] = fields.get('NeedDaemonReload') != 'no'
            if name in UNITS:
                # Only classify the first executable. Never emit arguments.
                binary = unit.removesuffix('.service')
                expected = '/srv/dashboards/airo/current/code/.venv/bin/' + binary
                command = check('/usr/bin/systemctl', 'show', '--value', '-p', 'ExecStart', unit)
                service = str(ROOT / 'selected/code/.venv/bin' / binary)
                row['service_path'] = (command.startswith('{ path=' + service + ' ; ')
                                       and command.count('{ path=') == 1)
                row['airo_path'] = (command.startswith('{ path=' + expected + ' ; ')
                                    and command.count('{ path=') == 1)
    return result


def logs():
    result = {}
    for name, unit in UNITS.items():
        counts = collections.Counter()
        for line in check('/usr/bin/journalctl', '--no-pager', '-q', '-u', unit,
                          '--since=-1h', '-n', '500', '-o', 'cat').splitlines():
            for label, pattern in [('malformed', 'database disk image is malformed'),
                                   ('reconcile', 'reconcile_dead_running_jobs'),
                                   ('locked', 'database is locked'), ('traceback', 'Traceback'),
                                   ('restart', 'Scheduled restart job'), ('http500', ' 500 ')]:
                if pattern in line:
                    counts[label] += 1
        result[name] = dict(counts)
    return result


def preserve():
    def held():
        if any(row['state'] != 'inactive' or row['tasks'] not in (None, 0)
               for row in status().values()):
            raise ValueError
    held()
    # Never read forecast-controlled paths as root. No dereference or extraction.
    prefix = ('/usr/sbin/runuser', '-u', 'forecast', '--')
    # GNU stat checks the entry itself, including a possible symlink.
    kinds = check(*prefix, '/usr/bin/env', 'LC_ALL=C', '/usr/bin/stat', '-c', '%F',
                  str(JOBS), str(JOBS / 'queue.db')).splitlines()
    if kinds != ['directory', 'regular file']:
        raise ValueError
    size = int(check(*prefix, '/usr/bin/du', '-sb', str(JOBS)).split()[0])
    fs = os.statvfs(VAULT)
    if fs.f_bavail * fs.f_frsize < 2 * size + 5 * 1024**3:
        raise ValueError
    folder = Path(tempfile.mkdtemp(dir=VAULT))
    archive = folder / 'jobs.tar.partial'
    tar = [*prefix, '/usr/bin/tar', '-cf', '-', '-C', str(JOBS), '.']
    with archive.open('xb') as out:
        subprocess.run(tar,
                       stdout=out, stderr=subprocess.DEVNULL, check=True, timeout=900)
        os.fsync(out.fileno())
    held()
    digest = hashlib.sha256()
    with archive.open('rb') as src:
        for chunk in iter(lambda: src.read(1024**2), b''):
            digest.update(chunk)
    held()
    archive.rename(folder / 'jobs.tar')
    (folder / 'SHA256SUMS').write_text(digest.hexdigest() + '  jobs.tar\n')
    # Verify the published pair locally without exposing a path or accepting
    # a filename from the caller. Never unpack forecast-controlled content.
    verify_archive(folder, digest.hexdigest())
    held()
    return {'sha256': digest.hexdigest()}


def verify_archive(folder, expected):
    if (folder / 'SHA256SUMS').read_bytes() != (expected + '  jobs.tar\n').encode():
        raise ValueError
    actual = check('/usr/bin/sha256sum', str(folder / 'jobs.tar')).split()[0]
    if actual != expected:
        raise ValueError


def require(ok):
    if not ok:
        raise ValueError


def trusted(path, *, directory=True):
    info = path.lstat()
    require(info.st_uid == 0 and not info.st_mode & 0o022)
    require((stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode))


def offline():
    rows = status(inventory=True)
    for row in rows.values():
        require(row['state'] == 'inactive' and row['disabled']
                and not row['reload_pending'] and row['tasks'] in (0, None))
    return rows


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def verify_release(revision):
    release = ROOT / 'releases' / revision
    for path in (release, release / '.venv', release / '.venv/bin'):
        trusted(path)
    for unit in UNITS.values():
        launcher = release / '.venv/bin' / unit.removesuffix('.service')
        trusted(launcher, directory=False)
        require(launcher.stat().st_mode & 0o001)
    marker = release / 'approved-commit'
    trusted(marker, directory=False)
    require(marker.read_bytes() == (revision + '\n').encode())


def select_release(action, target):
    # A selection contains both the active and the previous revision. Publish
    # both in one rename. Never run release code as the operator.
    require(re.fullmatch('[0-9a-f]{40}-[0-9a-f]{40}', target))
    current, new = target.split('-')
    require(new != current)
    selected = ROOT / 'selected'
    old = os.readlink(selected)
    require(re.fullmatch('selections/' + current + '-[0-9a-f]{40}', old))
    if action == 'rollback-service':
        require(old.endswith('-' + new))
    for parent in ('selections', 'releases', old):
        trusted(ROOT / parent)
    require(os.readlink(ROOT / old / 'code') == '../../releases/' + current)
    # A deployment must leave a usable rollback target as well.
    for revision in (current, new):
        verify_release(revision)
    pair = ROOT / 'selections' / (new + '-' + current)

    pair.mkdir(mode=0o755, exist_ok=True)
    trusted(pair)
    # The operator umask is 077. The service must be able to traverse this.
    pair.chmod(0o755)
    code = pair / 'code'
    link = '../../releases/' + new
    if not code.is_symlink():
        code.symlink_to(link)
    require(os.readlink(code) == link)
    sync_dir(pair)
    sync_dir(pair.parent)
    rows = offline()
    require(all(rows[name]['service_path'] for name in UNITS))
    require(os.readlink(selected) == old)
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
        staged = Path(tmp) / 'selected'
        staged.symlink_to(pair.relative_to(ROOT))
        os.replace(staged, selected)
    sync_dir(ROOT)
    require(os.readlink(selected) == str(pair.relative_to(ROOT)))
    return {'selected': new, 'previous': current}


def tree_digest():
    # Called only as the unprivileged service user, inside the staged copy.
    # No SQLite parser, tar extraction, network, or production queue reads.
    digest = hashlib.sha256()
    root = os.stat('.')
    require(root.st_uid == os.getuid() and stat.S_IMODE(root.st_mode) == 0o700)
    def fail(error):
        raise error
    for base, dirs, files, fd in os.fwalk('.', onerror=fail):
        dirs.sort()
        if base == '.':
            require('queue.db' in files)
            require(not set(files) & {'queue.db-wal', 'queue.db-shm', 'queue.db-journal'})
        for name in dirs + sorted(files):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            require(info.st_dev == root.st_dev and info.st_uid == root.st_uid
                    and not info.st_mode & 0o077)
            record = [base, name, info.st_mode]
            if name in dirs:
                require(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700)
            else:
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                        and stat.S_IMODE(info.st_mode) == 0o600)
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOATIME
                with os.fdopen(os.open(name, flags, dir_fd=fd), 'rb') as stream:
                    require(os.path.samestat(info, os.fstat(stream.fileno())))
                    if base == '.' and name == 'queue.db':
                        require(info.st_size > 0)
                    record.append(hashlib.file_digest(stream, 'sha256').hexdigest())
                    require(info.st_mtime_ns == os.fstat(stream.fileno()).st_mtime_ns)
            digest.update(json.dumps(record, ensure_ascii=True).encode() + b'\n')
    return digest.hexdigest()


def restore(action, target):
    require(re.fullmatch('[0-9a-f]{64}', target))
    vault = ROOT / 'recovery'
    trusted(vault)
    require(vault.stat().st_mode & 0o077 == 0)
    slot = vault / target
    trusted(slot)
    require(stat.S_IMODE(slot.stat().st_mode) == 0o700)
    candidate = slot / 'jobs'
    require(stat.S_ISDIR(candidate.lstat().st_mode))
    marker = slot / 'cleared'
    trusted(marker, directory=False)
    expected = marker.read_bytes()
    require(re.fullmatch(rb'[0-9a-f]{64}\n', expected))
    actual = subprocess.check_output(
        ['/usr/sbin/runuser', '-u', 'forecast', '--', '/usr/bin/python3',
         '-I', '-B', SELF, 'hash-staged'], cwd=candidate,
        stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=900)
    require(actual == expected)
    receipt = slot / 'verified'
    if action == 'check-restore':
        with receipt.open('xb') as out:
            out.write(expected)
            out.flush()
            os.fsync(out.fileno())
        sync_dir(slot)
        return {'staged_match': True}
    trusted(receipt, directory=False)
    require(receipt.read_bytes() == expected)
    offline()
    require(stat.S_ISDIR(JOBS.lstat().st_mode))
    require(JOBS.stat().st_dev == candidate.stat().st_dev)
    # Consume the clearance first. A failed exchange needs private inspection.
    used = vault / ('used-' + target)
    require(not os.path.lexists(used))
    slot.rename(used)
    sync_dir(vault)
    exchange = ctypes.CDLL(None, use_errno=True).renameat2
    # Linux AT_FDCWD, RENAME_EXCHANGE. No two-step fallback.
    if exchange(-100, os.fsencode(used / 'jobs'), -100, os.fsencode(JOBS), 2):
        raise OSError(ctypes.get_errno())
    sync_dir(used)
    sync_dir(ROOT)
    return {'exchanged': True}


def extended(action, target):
    if action in ('start-tunnel', 'stop-tunnel'):
        require(not target)
        verb = action.split('-')[0]
        if verb == 'start':
            rows = status(inventory=True)
            require(rows['api']['state'] == 'active' and rows['tunnel']['state'] == 'inactive')
            require(not rows['api']['reload_pending'] and not rows['tunnel']['reload_pending'])
        check('/usr/bin/systemctl', verb, 'cloudflared-forecastd.service')
        rows = status(inventory=True)
        require(rows['tunnel']['state'] == ('active' if verb == 'start' else 'inactive'))
        return rows
    trusted(ROOT)
    offline()
    if action in ('check-restore', 'recover'):
        return restore(action, target)
    require(action in ('deploy-service', 'rollback-service'))
    return select_release(action, target)


def execute(action, target=""):
    if action not in READ + CHANGE:
        raise ValueError
    if action in EXTENDED:
        return extended(action, target)
    if action == 'verify':
        return status()
    if action == 'logs':
        return logs()
    if action == 'preserve':
        return preserve()
    if action != 'status':
        verb, name = action.split('-')
        check('/usr/bin/systemctl', verb, UNITS[name])
        result = status()
        if result[name]['state'] != {'start': 'active', 'stop': 'inactive'}[verb]:
            raise ValueError
        return result
    result = status(inventory=True)
    if (ROOT / 'selected').is_symlink():
        pair = os.readlink(ROOT / 'selected')
        if re.fullmatch('selections/[0-9a-f]{40}-[0-9a-f]{40}', pair):
            result['selected'], result['previous'] = pair.split('/')[1].split('-')
    return result


def route(role, command):
    if role not in ('observe', 'operate') or command not in (READ if role == 'observe' else CHANGE):
        raise ValueError
    return ['/usr/bin/sudo', '-n', SELF, command]


def main(arg):
    if os.getuid():
        if arg == 'hash-staged':
            print(tree_digest())
            return
        argv = route(arg, os.environ.get('SSH_ORIGINAL_COMMAND', ''))
        os.execv(argv[0], argv)
    if arg not in READ + CHANGE:
        raise ValueError
    os.umask(0o077)
    with open('/run/forecast-operator.lock', 'a') as lock:
        if arg in CHANGE:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        syslog.syslog('forecast-operator begin ' + arg)
        target = ''
        if arg in EXTENDED:
            line = sys.stdin.buffer.readline(84)
            if not line.endswith(b'\n'):
                raise ValueError
            target = line[:-1].decode('ascii')
        print(json.dumps(execute(arg, target)))
        syslog.syslog('forecast-operator complete ' + arg)


if __name__ == '__main__':
    try:
        main(sys.argv[1])
    except Exception:
        syslog.syslog('forecast-operator denied or failed')
        sys.exit(1)
