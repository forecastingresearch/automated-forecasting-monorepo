import os
from pathlib import Path
import subprocess
import tarfile
from unittest import mock
import unittest
import tempfile

import operator319 as op


class Tests(unittest.TestCase):
    def setUp(self):
        sandbox = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(op, 'ROOT', sandbox))
        original = op.check
        def no_services(*args):
            if args[0] in ('/usr/bin/systemctl', '/usr/bin/journalctl'):
                raise AssertionError('live service access')
            return original(*args)
        self.enterContext(mock.patch.object(op, 'check', no_services))

    def fixture(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.multiple(op, ROOT=root, JOBS=root / 'jobs'))
        self.enterContext(mock.patch.object(op, 'trusted', side_effect=lambda path, **kw:
            op.require(not path.is_symlink() and not path.stat().st_mode & 0o022)))
        rows = {name: dict(state='inactive', disabled=True, tasks=0, reload_pending=False,
                           service_path=True) for name in ('api', 'worker', 'tunnel')}
        self.enterContext(mock.patch.object(op, 'status', return_value=rows))
        return root, rows

    def test_tunnel(self):
        root, rows = self.fixture()
        def control(*args):
            self.assertEqual(args[0], '/usr/bin/systemctl')
            self.assertEqual(args[2], 'cloudflared-forecastd.service')
            rows['tunnel']['state'] = {'stop': 'inactive', 'start': 'active'}[args[1]]
        with mock.patch.object(op, 'check', side_effect=control) as run:
            self.assertRaises(ValueError, op.execute, 'start-tunnel')
            run.assert_not_called()
            rows['api']['state'] = 'active'
            self.assertEqual(op.execute('start-tunnel')['tunnel']['state'], 'active')
            rows['api']['state'] = 'failed'
            self.assertEqual(op.execute('stop-tunnel')['tunnel']['state'], 'inactive')

    def test_release_outage(self):
        root, rows = self.fixture()
        a, b, c = (x * 40 for x in 'abc')
        for sha in (a, b, c):
            release = root / 'releases' / sha
            bins = release / '.venv/bin'
            bins.mkdir(parents=True)
            for unit in op.UNITS.values():
                launcher = bins / unit.removesuffix('.service')
                launcher.write_text('fiction')
                launcher.chmod(0o755)
            (release / 'approved-commit').write_text(sha + '\n')
        pair = root / 'selections' / (a + '-' + c)
        pair.mkdir(parents=True)
        (pair / 'code').symlink_to('../../releases/' + a)
        selected = root / 'selected'
        selected.symlink_to(pair.relative_to(root))
        target = a + '-' + b
        rows['worker']['state'] = 'active'
        self.assertRaises(ValueError, op.execute, 'deploy-service', target)
        rows['worker']['state'] = 'inactive'
        rows['api']['service_path'] = False
        self.assertRaises(ValueError, op.execute, 'deploy-service', target)
        rows['api']['service_path'] = True
        with mock.patch.object(op.os, 'replace', side_effect=OSError):
            self.assertRaises(OSError, op.execute, 'deploy-service', target)
        self.assertEqual(selected.resolve(), pair)
        marker = root / 'releases' / a / 'approved-commit'
        marker.write_text('invalid')
        self.assertRaises(ValueError, op.execute, 'deploy-service', target)
        marker.write_text(a + '\n')
        self.assertEqual(op.execute('deploy-service', target)['selected'], b)
        self.assertEqual((selected / 'code').resolve(), root / 'releases' / b)
        self.assertRaises(ValueError, op.execute, 'deploy-service', target)
        self.assertRaises(ValueError, op.execute, 'rollback-service', b + '-' + c)
        self.assertEqual(op.execute('rollback-service', b + '-' + a)['selected'], a)
        self.assertEqual((selected / 'code').resolve(), root / 'releases' / a)

    def staged(self):
        root, rows = self.fixture()
        vault = root / 'recovery'
        vault.mkdir(mode=0o700)
        stage = vault / 'stage'
        candidate = stage / 'jobs'
        candidate.mkdir(parents=True, mode=0o700)
        (root / 'jobs').mkdir()
        (root / 'jobs/queue.db').write_text('original')
        db = candidate / 'queue.db'
        import sqlite3
        import contextlib
        import validate_restore
        with contextlib.closing(sqlite3.connect(db)) as conn:
            for name in ('jobs', 'job_models', 'job_approvals', 'approval_csrf', 'usage_ledger'):
                conn.execute(f'CREATE TABLE {name}(status TEXT)')
            conn.commit()
        db.chmod(0o600)
        with contextlib.chdir(candidate):
            digest = validate_restore.validate()
        runner = subprocess.check_output
        def hash_copy(args, *, cwd, **kwargs):
            self.assertEqual(args[:4], ['/usr/sbin/runuser', '-u', 'forecast', '--'])
            self.assertEqual(args[-1], 'hash-staged')
            if os.getuid() == 0:
                with contextlib.chdir(cwd):
                    return (op.tree_digest() + '\n').encode()
            return runner([*args[4:7], str(Path(op.__file__).resolve()), args[-1]], cwd=cwd, **kwargs)
        self.enterContext(mock.patch.object(op.subprocess, 'check_output', side_effect=hash_copy))
        slot = 'd' * 64
        stage.chmod(0o700)
        stage.rename(vault / slot)
        (vault / slot / 'cleared').write_text(digest + '\n')
        return root, rows, slot

    def test_recovery_outage(self):
        root, rows, digest = self.staged()
        self.assertTrue(op.execute('check-restore', digest)['staged_match'])
        self.assertEqual((root / 'jobs/queue.db').read_text(), 'original')
        rows['tunnel']['disabled'] = False
        self.assertRaises(ValueError, op.execute, 'recover', digest)
        rows['tunnel']['disabled'] = True
        self.assertTrue(op.execute('recover', digest)['exchanged'])
        self.assertTrue((root / 'jobs/queue.db').read_bytes().startswith(b'SQLite format 3'))
        prior = root / 'recovery' / ('used-' + digest) / 'jobs/queue.db'
        self.assertEqual(prior.read_text(), 'original')
        self.assertRaises(FileNotFoundError, op.execute, 'recover', digest)

    def test_restore_failures(self):
        root, rows, digest = self.staged()
        stage = root / 'recovery' / digest / 'jobs'
        for name in ('queue.db-wal', 'link'):
            (stage / name).symlink_to('queue.db')
            self.assertRaises((ValueError, subprocess.CalledProcessError), op.execute, 'recover', digest)
            (stage / name).unlink()
        (stage / 'queue.db').write_text('drift')
        self.assertRaises(ValueError, op.execute, 'recover', digest)
        self.assertEqual((root / 'jobs/queue.db').read_text(), 'original')

    def test_exchange_failure(self):
        root, rows, digest = self.staged()
        self.assertRaises(FileNotFoundError, op.execute, 'recover', digest)
        op.execute('check-restore', digest)
        with mock.patch.object(op.ctypes, 'CDLL') as lib:
            lib.return_value.renameat2.return_value = -1
            self.assertRaises(OSError, op.execute, 'recover', digest)
        self.assertEqual((root / 'jobs/queue.db').read_text(), 'original')
        self.assertRaises(FileNotFoundError, op.execute, 'recover', digest)

    def test_offline_validation(self):
        import contextlib
        import sqlite3
        import validate_restore
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            with contextlib.closing(sqlite3.connect('queue.db')) as db:
                Path('queue.db').chmod(0o600)
                for name in ('jobs', 'job_models', 'job_approvals', 'approval_csrf'):
                    db.execute(f'CREATE TABLE {name}(id INTEGER PRIMARY KEY, status TEXT)')
                db.execute('CREATE TABLE usage_ledger(job INTEGER REFERENCES jobs(id))')
                db.commit()
                self.assertEqual(validate_restore.validate(), op.tree_digest())
                db.execute("INSERT INTO jobs VALUES (1, 'queued')")
                db.commit()
                self.assertRaises(ValueError, validate_restore.validate)
                db.execute("UPDATE jobs SET status='failed'")
                db.execute("INSERT INTO usage_ledger VALUES (2)")
                db.commit()
                self.assertRaises(ValueError, validate_restore.validate)
            Path('queue.db').write_bytes(b'broken synthetic db')
            self.assertRaises(sqlite3.DatabaseError, validate_restore.validate)

    def test_bad_targets(self):
        self.fixture()
        for action in op.EXTENDED:
            for bad in ('../', 'a' * 64 + '\n', 'x;id', 'A' * 64):
                self.assertRaises(ValueError, op.execute, action, bad)

    def test_workflow_transport(self):
        import yaml
        path = Path(__file__).resolve().parents[3] / '.github/workflows/forecast-operator.yml'
        workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
        script = workflow['jobs']['operator']['steps'][-2]['run']
        with tempfile.TemporaryDirectory() as tmp:
            gate = Path(tmp) / 'packages/ops/gate_ssh.sh'
            gate.parent.mkdir(parents=True)
            gate.write_text('#!/bin/bash\nset -eu\ntest "$#" = 1\necho "$1"\ncat\n')
            gate.chmod(0o700)
            def send(action, target):
                return subprocess.run(
                    ['bash', '-eo', 'pipefail', '-c', script], cwd=tmp, text=True,
                    capture_output=True, env=dict(PATH=os.environ['PATH'], OP=action,
                        GATE_TRANSPORT='iap', GITHUB_STEP_SUMMARY=tmp + '/summary', TARGET=target))
            for action in op.EXTENDED:
                if action.endswith('service'):
                    target = 'a' * 40 + '-' + 'b' * 40
                elif action.endswith('tunnel'):
                    target = ''
                else:
                    target = 'c' * 64
                result = send(action, target)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout, action + '\n' + target + '\n')
                self.assertNotEqual(send(action, target + '\nother').returncode, 0)
            self.assertNotEqual(send('shell', '').returncode, 0)

    def test_routes(self):
        for role, allowed in [('observe', op.READ), ('operate', op.CHANGE), ('bad', ())]:
            for cmd in op.READ + op.CHANGE + ('status;id', 'logs\n', 'stop-api --now', 'shell', ''):
                if cmd in allowed:
                    self.assertEqual(op.route(role, cmd), ['/usr/bin/sudo', '-n', op.SELF, cmd])
                else:
                    self.assertRaises(ValueError, op.route, role, cmd)

    def test_workflow(self):
        import yaml
        path = Path(__file__).resolve().parents[3] / '.github/workflows/forecast-operator.yml'
        workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(list(workflow['on']), ['workflow_dispatch'])
        choices = workflow['on']['workflow_dispatch']['inputs']['operation']['options']
        self.assertEqual(choices, list(op.READ + op.CHANGE))
        self.assertEqual(set(workflow['jobs']), {'observer', 'operator'})
        for role, env, commands in [('observer', 'production-status', op.READ),
                                    ('operator', 'production', op.CHANGE)]:
            job = workflow['jobs'][role]
            predicate = ' || '.join(f"inputs.operation == '{cmd}'" for cmd in commands)
            self.assertTrue(job['if'].endswith(
                "github.ref == 'refs/heads/main' && github.run_attempt == 1 && (" + predicate + ")"))
            self.assertEqual(job['environment'], env)
            self.assertEqual(job['env']['GATE_HOST'], f'forecast-{role}@forecast-prod')
            self.assertIn('|'.join(commands) + ') ;;', job['steps'][-2]['run'])
            for step in job['steps']:
                if 'run' in step:
                    subprocess.run(['bash', '-n'], input=step['run'], text=True, check=True)
                else:
                    self.assertRegex(step['uses'], r'@[0-9a-f]{40}$')

    def test_service_calls(self):
        with mock.patch.object(op, 'check') as check, mock.patch.object(op, 'status') as status:
            op.execute('verify')
            check.assert_not_called()
            for verb, state in [('start', 'active'), ('stop', 'inactive')]:
                for name, unit in op.UNITS.items():
                    status.return_value = {name: {'state': state}}
                    op.execute(verb + '-' + name)
                    check.assert_called_once_with('/usr/bin/systemctl', verb, unit)
                    check.reset_mock()

    def test_inventory(self):
        def show(*args):
            self.assertEqual(args[:2], ('/usr/bin/systemctl', 'show'))
            unit = args[-1]
            if args[-2] == 'ExecStart':
                self.assertIn(unit, op.UNITS.values())
                path = '/srv/dashboards/airo/current/code/.venv/bin/' + unit.removesuffix('.service')
                if unit == op.UNITS['worker']:
                    path += '-other'
                return '{ path=' + path + ' ; argv[]=private ; }'
            return ('LoadState=loaded\nActiveState=inactive\nNRestarts=0\nTasksCurrent=[not set]\n'
                    'UnitFileState=disabled\nNeedDaemonReload=no\n')

        with mock.patch.object(op, 'check', side_effect=show):
            result = op.execute('status')
            self.assertEqual(set(result), {'api', 'worker', 'tunnel'})
            self.assertTrue(result['api']['airo_path'])
            self.assertFalse(result['worker']['airo_path'])
            self.assertNotIn('private', str(result))
            self.assertNotIn('/srv', str(result))
            self.assertTrue(result['tunnel']['disabled'])
            self.assertFalse(result['api']['reload_pending'])
            self.assertEqual(set(op.execute('verify')), {'api', 'worker'})
        for verb in ('start', 'stop'):
            self.assertRaises(ValueError, op.route, 'observe', verb + '-tunnel')

    def test_inventory_unknown(self):
        def show(*args):
            if args[-1] == 'cloudflared-forecastd.service':
                return 'LoadState=not-found'
            if args[-2] == 'ExecStart':
                return 'unknown format'
            return 'LoadState=loaded\nActiveState=active\nNRestarts=1\nTasksCurrent=2'
        with mock.patch.object(op, 'check', side_effect=show):
            result = op.execute('status')
            self.assertEqual(result['tunnel'], {'state': 'unknown'})
            self.assertFalse(result['api']['disabled'])
            self.assertTrue(result['api']['reload_pending'])
            self.assertFalse(result['worker']['airo_path'])

    def test_archive_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / 'jobs.tar').write_bytes(b'changed')
            digest = '0' * 64
            manifest = folder / 'SHA256SUMS'
            manifest.write_text(digest + '  jobs.tar\n')
            self.assertRaises(ValueError, op.verify_archive, folder, digest)
            manifest.write_text(digest + '  other\n')
            with mock.patch.object(op, 'check') as check:
                self.assertRaises(ValueError, op.verify_archive, folder, digest)
                check.assert_not_called()

    def test_logs(self):
        with mock.patch.object(op, 'check', return_value='private Traceback\nsecret'):
            self.assertEqual(op.logs(), {name: {'traceback': 1} for name in op.UNITS})

    def test_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / 'jobs'
            jobs.mkdir()
            for name in ['queue.db', 'queue.db-wal', 'queue.db-shm', 'checkpoint']:
                (jobs / name).write_text('fiction')
            run = subprocess.run
            def fake(args, **kwargs):
                if args[0] == "/usr/bin/sha256sum":
                    self.assertEqual(args[1:], (str(next(root.glob("*/jobs.tar"))),))
                    return run(args, **kwargs)
                assert list(args[:4]) == ['/usr/sbin/runuser', '-u', 'forecast', '--']
                return run(args[4:], **kwargs)
            with mock.patch.multiple(op, JOBS=jobs, VAULT=root), mock.patch.object(
                    op, 'status') as status, mock.patch.object(op.os, 'statvfs') as fs, mock.patch.object(
                        subprocess, 'run', fake):
                fs.return_value.f_bavail = 10**12
                fs.return_value.f_frsize = 1
                status.return_value = {'api': dict(state='active')}
                self.assertRaises(ValueError, op.preserve)
                status.return_value = {n: dict(state='inactive', tasks=0) for n in op.UNITS}
                fs.return_value.f_bavail = 0
                self.assertRaises(ValueError, op.preserve)
                fs.return_value.f_bavail = 10**12
                (jobs / 'queue.db').rename(jobs / 'original')
                (jobs / 'queue.db').symlink_to('original')
                self.assertRaises(ValueError, op.preserve)
                (jobs / 'queue.db').unlink()
                (jobs / 'original').rename(jobs / 'queue.db')
                op.preserve()
            archive = next(root.glob('*/jobs.tar'))
            run(['sha256sum', '-c', 'SHA256SUMS'], cwd=archive.parent, check=True)
            with tarfile.open(archive) as stream:
                for item in jobs.iterdir():
                    self.assertEqual(stream.extractfile('./' + item.name).read(), b'fiction')

    def test_bootstrap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, body in dict(ssh='cat > "$D/script"', gh='''
case "$2" in
  list) if [ -f "$D/$6.slot" ]; then cat "$D/$6.slot"; fi ;;
  set) cat >/dev/null; echo "$3" > "$D/$7.slot" ;;
  delete) grep -qx "$3" "$D/$7.slot" && rm "$D/$7.slot" ;;
  *) echo "${POLICY:-true}" ;;
esac''',
                                   **{'ssh-keygen': 'for last; do :; done; echo mock > "$last.pub"; touch "$last"'}).items():
                path = root / name
                path.write_text('#!/bin/bash\n' + body)
                path.chmod(0o700)
            blocked = subprocess.run(['bash', Path(__file__).with_name('bootstrap.sh'), 'install'],
                                     env=dict(PATH=tmp + ':' + os.environ['PATH'], D=tmp,
                                              GCP_PROJECT='sample', GCP_ZONE='example-zone1-a', POLICY='false'))
            self.assertNotEqual(blocked.returncode, 0)
            self.assertFalse((root / 'script').exists())
            for verb in ['install', 'revoke']:
                subprocess.run(['bash', Path(__file__).with_name('bootstrap.sh'), verb], check=True,
                               env=dict(os.environ, PATH=tmp + ':' + os.environ['PATH'], D=tmp, GCP_PROJECT='sample', GCP_ZONE='example-zone1-a', POLICY='true'))
                subprocess.run(['bash', '-n', root / 'script'], check=True)
                if verb == 'revoke':
                    self.assertFalse(list(root.glob('*.slot')))
                if verb == 'install':
                    self.assertEqual((root / 'production.slot').read_text().strip(), 'FORECAST_OPERATOR_KEY')
                    self.assertEqual((root / 'production-status.slot').read_text().strip(), 'FORECAST_OBSERVER_KEY')
                    script = (root / 'script').read_text()
                    self.assertEqual(script.count('restrict,command='), 2)
                    rule = script.split("<<'RULE'\n")[1].split('\nRULE')[0]
                    observer, operator = rule.splitlines()
                    self.assertTrue(observer.startswith('forecast-observer '))
                    self.assertTrue(operator.startswith('forecast-operator '))
                    self.assertEqual([c.split()[-1] for c in observer.split(',')], list(op.READ))
                    self.assertEqual([c.split()[-1] for c in operator.split(',')], list(op.CHANGE))
                    subprocess.run(['/usr/sbin/visudo', '-cf', '-'], input=rule+'\n', text=True, check=True)


if __name__ == '__main__':
    unittest.main()
