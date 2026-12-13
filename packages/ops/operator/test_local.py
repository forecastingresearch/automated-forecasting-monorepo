import os
from pathlib import Path
import subprocess
import tarfile
from unittest import mock
import unittest
import tempfile

import operator319 as op


class Tests(unittest.TestCase):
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
