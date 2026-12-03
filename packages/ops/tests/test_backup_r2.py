"""packages/ops/backup_r2.sh, with a stand-in restic that records what it was asked to do."""
import os
import subprocess
from pathlib import Path

import pytest

OPS = Path(__file__).parents[1]
RESTIC = """#!/usr/bin/env bash
echo "$*" >> "$RESTIC_LOG"
case "$1" in
    snapshots) [ -e "$RESTIC_REPO_EXISTS" ] ;;
    init) touch "$RESTIC_REPO_EXISTS" ;;
esac
"""


@pytest.fixture
def backup(tmp_path):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    (bin_dir / 'restic').write_text(RESTIC)
    (bin_dir / 'restic').chmod(0o755)
    state, home, missing = tmp_path / 'state', tmp_path / 'home-config', tmp_path / 'missing'
    state.mkdir()
    home.mkdir()
    env_file = tmp_path / 'backup.env'
    log = tmp_path / 'restic.log'
    repo = tmp_path / 'repo-exists'

    def run(*args, paths=f'{state} {missing}', exists=True):
        lines = ['AWS_ACCESS_KEY_ID=k', 'AWS_SECRET_ACCESS_KEY=s', 'RESTIC_REPOSITORY=s3:x', 'RESTIC_PASSWORD=p']
        if paths is not None:
            lines.append(f'BACKUP_PATHS="{paths}"')
        env_file.write_text('\n'.join(lines) + '\n')
        log.write_text('')
        repo.unlink(missing_ok=True)
        if exists:
            repo.touch()
        env = {'PATH': f"{bin_dir}:{os.environ['PATH']}", 'RESTIC_LOG': str(log), 'RESTIC_REPO_EXISTS': str(repo)}
        done = subprocess.run([str(OPS / 'backup_r2.sh'), str(env_file), *args], env=env, capture_output=True, text=True, timeout=60)
        return done, log.read_text().splitlines()

    return run, state, home, missing


def test_backs_up_the_paths_in_backup_paths(backup):
    run, state, home, missing = backup
    done, calls = run(paths=f'{state} {home} {missing}')
    assert done.returncode == 0, done.stderr
    assert calls[1] == f'backup --one-file-system --exclude-caches {state} {home}'
    assert calls[2].startswith('forget --prune ')
    assert f'skipped: {missing}' in done.stderr


def test_a_repository_that_cannot_be_read_is_never_initialised(backup):
    # A network error or a wrong passphrase looks the same as "no repository" to `restic snapshots`.
    run, *_ = backup
    done, calls = run(exists=False)
    assert done.returncode == 3
    assert calls == ['snapshots --json']
    assert 'nothing was backed up' in done.stderr and '--init' in done.stderr


def test_init_is_explicit_and_leaves_an_existing_repository_alone(backup):
    run, state, *_ = backup
    done, calls = run('--init', exists=False)
    assert done.returncode == 0, done.stderr
    assert calls[:3] == ['snapshots --json', 'init', 'snapshots --json'] and calls[3].startswith('backup ')
    done, calls = run('--init', exists=True)
    assert done.returncode == 0 and 'init' not in calls


def test_no_paths_and_bad_arguments(backup):
    run, _, _, missing = backup
    done, calls = run(paths=str(missing))
    assert done.returncode == 1 and calls == []
    done, calls = run('--force')
    assert done.returncode == 64 and calls == []
    # A glob in BACKUP_PATHS is not expanded into whatever happens to match.
    done, calls = run(paths='/*')
    assert done.returncode == 1 and calls == []


def test_default_paths_leave_out_provider_logins():
    text = (OPS / 'backup_r2.sh').read_text()
    default = next(line for line in text.splitlines() if line.startswith('default_paths='))
    assert 'home' not in default and '.config' not in default
    assert default.split('"')[1].split() == [
        '/srv/forecast/airo/state', '/srv/forecast/rsi/state', '/srv/forecast/eeai/state', '/etc/fri-dashboards']
