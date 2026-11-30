#!/usr/bin/python3 -I
"""`dashboardctl` for a host whose dashboards run inside a systemd-nspawn container.

The deploy gate (deploy_gate.py) runs `dashboardctl DASHBOARD COMMAND [OPTIONS]`
on the machine that accepts the SSH connection. When production lives in a
container on that machine, the real launcher is inside it and only root can
start a process there. Install this file root-owned as
`/usr/local/bin/dashboardctl` on the host (see HANDOFF.md) and it carries the
gate's request across:

    gate (unprivileged account) -> this file -> sudo -n this file (root)
        -> systemd-run --machine=CONTAINER --uid=GUEST_USER -- LAUNCHER DASHBOARD COMMAND [OPTIONS]

The account's sudoers entry permits this one path with any arguments, so the
file checks the arguments itself, before and after sudo, and accepts exactly
what the gate can produce: one of three dashboards, one of six commands and
their fixed options. Everything is passed as an argument list; no shell reads
any of it, on the host or in the container. The process in the container runs
as the unprivileged guest user, never as root.

Where the container, guest user and launcher are is installation detail and is
read from a root-owned file, never from the arguments or the environment:

    /etc/dashboard-gate/container.json
    {"machine": "NAME", "user": "GUEST_USER", "launcher": "/absolute/path/in/container"}

Standard library only. The shebang's -I keeps Python from reading PYTHON*
variables or user site directories when it runs as root.
"""
import json
import os
import re
import stat
import sys

DASHBOARDS = ('airo', 'eeai', 'rsi')
VERBS = ('status', 'deploy', 'rollback', 'republish', 'smoke', 'probe')
CONFIG = '/etc/dashboard-gate/container.json'
SUDO = '/usr/bin/sudo'
SYSTEMD_RUN = '/usr/bin/systemd-run'
COMMIT = re.compile(r'[0-9a-f]{40}')
RUN_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}')
MACHINE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}')
USER = re.compile(r'[a-z_][a-z0-9_-]{0,31}')
# An absolute path of plain components (a leading dot is allowed, as in ~/.local):
# nothing systemd-run could read as an option, a specifier or a variable, and no
# `.` or `..` component.
LAUNCHER = re.compile(r'(/(?!\.{1,2}(?:/|$))[A-Za-z0-9_.][A-Za-z0-9_.-]*)+')
USAGE = 'usage: dashboardctl <airo|eeai|rsi> <status|deploy|rollback|republish|smoke|probe> [OPTIONS]'
# A fixed environment for sudo and systemd-run; nothing is inherited from the caller.
HOST_ENV = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C.UTF-8'}


class Refused(ValueError):
    """The arguments are not a request the gate can make, or the installation is unsafe."""


def check(args):
    """Return `args` as a list if it is exactly a request deploy_gate.py can produce."""
    args = list(args)
    if len(args) < 2:
        raise Refused(USAGE)
    dashboard, verb, *options = args
    if dashboard not in DASHBOARDS:
        raise Refused(f'unknown dashboard {dashboard!r}')
    if verb not in VERBS:
        raise Refused(f'unknown command {verb!r}')
    expected = []
    rest = list(options)
    if verb == 'deploy':
        if rest[:1] == ['--commit']:
            if len(rest) < 2 or not COMMIT.fullmatch(rest[1]):
                raise Refused('--commit takes a full 40-character lowercase hex SHA')
            expected += rest[:2]
            rest = rest[2:]
        if rest[:1] in (['--publish-data'], ['--keep-publication']):
            expected.append(rest.pop(0))
        if rest[:1] == ['--wait']:
            if dashboard != 'eeai':
                raise Refused('--wait applies to EEAI deployment only')
            expected.append(rest.pop(0))
    elif verb == 'smoke':
        if len(rest) != 2 or rest[0] != '--run-id' or not RUN_ID.fullmatch(rest[1]):
            raise Refused('smoke takes --run-id ID')
        expected, rest = rest, []
    elif verb == 'probe':
        if rest[:1] == ['--dry-run']:
            expected.append(rest.pop(0))
    if rest:
        raise Refused(f'unexpected argument {rest[0]!r} for {verb}')
    return [dashboard, verb, *expected]


def settings(path=CONFIG, *, trusted_owner=0):
    """Read where the container is. The file must be root's and writable by nobody else."""
    try:
        with open(path, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != trusted_owner or info.st_mode & 0o022:
                raise Refused(f'{path} must be a regular file owned by root and not writable by group or others')
            data = json.loads(handle.read(65536).decode('utf-8'))
    except (OSError, ValueError) as error:
        if isinstance(error, Refused):
            raise
        raise Refused(f'cannot read {path}: {error.__class__.__name__}') from None
    if not isinstance(data, dict) or set(data) != {'machine', 'user', 'launcher'} \
            or not all(isinstance(value, str) for value in data.values()):
        raise Refused(f'{path} must hold exactly "machine", "user" and "launcher" strings')
    if not MACHINE.fullmatch(data['machine']):
        raise Refused('unsupported container name')
    if not USER.fullmatch(data['user']) or data['user'] == 'root':
        raise Refused('the guest user must be a named unprivileged account')
    if not LAUNCHER.fullmatch(data['launcher']):
        raise Refused('the launcher must be a plain absolute path')
    return data


def container_argv(config, request):
    """The systemd-run call that starts the launcher in the container as the guest user."""
    home = f'/home/{config["user"]}'
    return [SYSTEMD_RUN, f'--machine={config["machine"]}', '--quiet', '--wait', '--collect',
            # --pipe hands this process's stdin, stdout and stderr to the launcher unchanged.
            '--pipe', '--expand-environment=no', '--service-type=exec',
            f'--uid={config["user"]}', f'--working-directory={home}',
            f'--setenv=HOME={home}', '--setenv=PATH=/usr/local/bin:/usr/bin:/bin',
            '--', config['launcher'], *request]


def main(argv=None, *, euid=None, execve=os.execve, config_path=CONFIG, this_file=None):
    argv = sys.argv[1:] if argv is None else argv
    euid = os.geteuid() if euid is None else euid
    try:
        request = check(argv)
        if euid != 0:
            # sudoers names this exact path; the root copy checks the request again.
            this_file = os.path.abspath(__file__) if this_file is None else this_file
            command = [SUDO, '-n', '--', this_file, *request]
        else:
            command = container_argv(settings(config_path), request)
    except Refused as reason:
        print(f'dashboardctl: refused: {reason}', file=sys.stderr)
        return 2
    execve(command[0], command, dict(HOST_ENV))
    return 127   # only reached when execve is replaced in a test


if __name__ == '__main__':
    sys.exit(main())
