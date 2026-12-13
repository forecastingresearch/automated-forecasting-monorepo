#!/usr/bin/python3 -I
"""Root-owned forced SSH command and fixed sudo entry points."""
import collections
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import syslog
import tempfile

SELF = '/usr/local/sbin/forecast-operator'
UNITS = {'api': 'fri-forecastd.service', 'worker': 'fri-forecast-worker.service'}
READ = ('status', 'logs')
CHANGE = ('verify', 'preserve', 'stop-api', 'stop-worker', 'start-api', 'start-worker')
JOBS = Path('/srv/forecasts/jobs')
VAULT = Path('/var/lib/forecast-evidence')


def check(*args):
    return subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=120).decode()


def status():
    result = {}
    for name, unit in UNITS.items():
        fields = dict(line.split('=', 1) for line in check(
            '/usr/bin/systemctl', 'show', '-p', 'LoadState,ActiveState,NRestarts,TasksCurrent',
            unit).splitlines())
        if fields['LoadState'] != 'loaded' or fields['ActiveState'] not in (
                'active', 'inactive', 'failed', 'activating', 'deactivating', 'reloading'):
            raise ValueError
        result[name] = dict(state=fields['ActiveState'], restarts=int(fields['NRestarts']),
                            tasks=int(fields['TasksCurrent']) if fields['TasksCurrent'].isdigit() else None)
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
    return {'sha256': digest.hexdigest()}


def execute(action):
    if action not in READ + CHANGE:
        raise ValueError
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
    return status()


def route(role, command):
    if role not in ('observe', 'operate') or command not in (READ if role == 'observe' else CHANGE):
        raise ValueError
    return ['/usr/bin/sudo', '-n', SELF, command]


def main(arg):
    if os.getuid():
        argv = route(arg, os.environ.get('SSH_ORIGINAL_COMMAND', ''))
        os.execv(argv[0], argv)
    if arg not in READ + CHANGE:
        raise ValueError
    os.umask(0o077)
    with open('/run/forecast-operator.lock', 'a') as lock:
        if arg in CHANGE:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        syslog.syslog('forecast-operator begin ' + arg)
        print(json.dumps(execute(arg)))
        syslog.syslog('forecast-operator complete ' + arg)


if __name__ == '__main__':
    try:
        main(sys.argv[1])
    except Exception:
        syslog.syslog('forecast-operator denied or failed')
        sys.exit(1)
