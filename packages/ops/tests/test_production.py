"""Release and scheduler failure tests; never call a provider or GitHub."""
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

spec = importlib.util.spec_from_file_location('production', Path(__file__).parents[1] / 'production.py')
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(p.shutil, 'disk_usage', lambda _: type('Disk', (), {
        'total': 50*1024**3, 'used': 10*1024**3, 'free': 40*1024**3})())
    return p.Runtime({'root': str(tmp_path), 'path': '/usr/bin:/bin', 'socket': str(tmp_path / 'site.sock')})


def release(runtime, name):
    r = runtime.root / 'releases' / name
    (r / 'code' / p.AIRO / 'data').mkdir(parents=True)
    p.write_json(r / 'release.json', {'release': name, 'commit': 'a' * 40})
    return r


def test_activation_rolls_back_when_serving_process_rejects_candidate(runtime, monkeypatch):
    old, new = release(runtime, 'old'), release(runtime, 'new')
    p.link(old, runtime.current)
    def reject(candidate):
        assert runtime.current.resolve() == new
        raise RuntimeError('unhealthy')
    monkeypatch.setattr(runtime, 'probe', reject)
    with pytest.raises(RuntimeError, match='unhealthy'):
        runtime.activate(new)
    assert runtime.current.resolve() == old
    assert not (runtime.root / 'last-deploy.json').exists()


def test_initial_failure_leaves_no_active_release(runtime, monkeypatch):
    new = release(runtime, 'new')
    monkeypatch.setattr(runtime, 'probe', lambda _: (_ for _ in ()).throw(RuntimeError('unhealthy')))
    with pytest.raises(RuntimeError):
        runtime.activate(new)
    assert not runtime.current.exists()


def test_rollback_selects_previous_code_and_site_without_resetting_data(runtime, monkeypatch):
    old, new = release(runtime, 'old'), release(runtime, 'new')
    runtime.state.mkdir()
    data = runtime.state / 'accrued.jsonl'
    data.write_text('latest forecast\n')
    monkeypatch.setattr(runtime, 'probe', lambda _: None)
    monkeypatch.setattr(runtime, 'verify_site', lambda _: None)
    runtime.activate(old)
    runtime.activate(new)
    runtime.rollback()
    assert runtime.current.resolve() == old
    assert data.read_text() == 'latest forecast\n'
    assert (runtime.root / 'previous').resolve() == new


def test_staging_build_cannot_modify_accrued_data(runtime):
    (runtime.state / 'results').mkdir(parents=True)
    (runtime.state / 'data').mkdir()
    raw = runtime.state / 'results/runs.jsonl'
    raw.write_text('accrued\n')
    (runtime.state / 'data/epoch_capabilities_index_2030-01-01.csv').write_text('live')
    r = release(runtime, 'candidate')
    runtime.stage_data(r / 'code')
    (r / 'code' / p.AIRO / 'results/runs.jsonl').write_text('bad build')
    assert raw.read_text() == 'accrued\n'
    runtime.attach_state(r / 'code')
    assert (r / 'code' / p.AIRO / 'results/runs.jsonl').read_text() == 'accrued\n'


def test_job_receipt_prevents_duplicate_after_process_restart(runtime, monkeypatch):
    r = release(runtime, 'old')
    p.link(r, runtime.current)
    calls = []
    monkeypatch.setattr(p, 'run', lambda *args, **kw: calls.append(args))
    assert runtime.execute_job('unique-minute', {'id': 'smoke', 'kind': 'smoke'})
    restarted = p.Runtime(runtime.config)
    assert not restarted.execute_job('unique-minute', {'id': 'smoke', 'kind': 'smoke'})
    assert len(calls) == 1
    assert json.loads((runtime.root / 'runs/unique-minute.json').read_text())['status'] == 'succeeded'


def test_failed_or_interrupted_paid_job_is_not_automatically_retried(runtime, monkeypatch):
    r = release(runtime, 'old')
    p.link(r, runtime.current)
    def fail(*args, **kw):
        raise subprocess.CalledProcessError(1, 'job')
    monkeypatch.setattr(p, 'run', fail)
    with pytest.raises(subprocess.CalledProcessError):
        runtime.execute_job('failed', {'id': 'smoke', 'kind': 'smoke'})
    assert json.loads((runtime.root / 'runs/failed.json').read_text())['status'] == 'failed'
    assert not runtime.execute_job('failed', {'id': 'smoke', 'kind': 'smoke'})
    p.write_json(runtime.root / 'runs/interrupted.json', {'status': 'running'})
    assert not runtime.execute_job('interrupted', {'id': 'smoke', 'kind': 'smoke'})


def test_scheduler_has_explicit_year_and_no_reboot_catchup():
    jobs = [{'id': 'round', 'kind': 'forecastbench', 'at': '2030-11-08T00:05:00Z', 'due': '2030-11-08'}]
    assert len(list(p.due_jobs(jobs, datetime(2030, 11, 8, 0, 5, 40, tzinfo=timezone.utc)))) == 1
    assert not list(p.due_jobs(jobs, datetime(2031, 11, 8, 0, 5, tzinfo=timezone.utc)))
    assert not list(p.due_jobs(jobs, datetime(2030, 11, 8, 0, 6, tzinfo=timezone.utc)))


def test_scheduler_rejects_ambiguous_or_duplicate_schedules():
    with pytest.raises(ValueError):
        p.validate_jobs([{'id': 'bad', 'kind': 'forecast', 'at': '2030-11-08T00:05:00'}])
    job = {'id': 'duplicate', 'kind': 'forecast', 'daily_utc': '12:00'}
    with pytest.raises(ValueError):
        p.validate_jobs([job, job])


def test_partial_publication_and_symlink_are_rejected(runtime, tmp_path):
    site = tmp_path / 'test-site'
    site.mkdir()
    (site / 'index.html').write_text('<html>ready</html>')
    with pytest.raises(RuntimeError, match='Incomplete'):
        runtime.verify_site(site)
    for name in ('forecasts.csv', 'rationales.csv', 'redlines-data.zip'):
        (site / name).write_text('data')
    runtime.verify_site(site)
    (site / 'private').symlink_to('/etc/passwd')
    with pytest.raises(RuntimeError, match='symlinks'):
        runtime.verify_site(site)


def test_failed_build_never_activates_or_modifies_live_data(runtime, monkeypatch):
    old = release(runtime, 'old')
    p.link(old, runtime.current)
    runtime.state.mkdir()
    data = runtime.state / 'raw.jsonl'
    data.write_text('preserved')
    monkeypatch.setattr(runtime, 'merged_sha', lambda _: 'a' * 40)
    def fail(*args, **kw):
        raise subprocess.CalledProcessError(1, 'install failed')
    monkeypatch.setattr(p, 'run', fail)
    with pytest.raises(subprocess.CalledProcessError):
        runtime.deploy()
    assert runtime.current.resolve() == old
    assert data.read_text() == 'preserved'


def test_newest_failed_check_cannot_be_hidden_by_previous_pass(runtime, monkeypatch):
    runtime.config.update(repository='https://example.invalid/repo.git', github_repository='example/project')
    checks = [{'id': i, 'name': name, 'status': 'completed', 'conclusion': 'success', 'app': {'slug': 'github-actions'}} for i, name in enumerate(p.REQUIRED_CHECKS)]
    checks.append({'id': 100, 'name': 'reproduce', 'status': 'completed', 'conclusion': 'failure', 'app': {'slug': 'github-actions'}})
    monkeypatch.setattr(p, 'run', lambda *a, **kw: None)
    monkeypatch.setattr(p, 'output', lambda args, **kw: json.dumps({'check_runs': checks}) if args[0] == 'gh' else 'a' * 40)
    with pytest.raises(RuntimeError, match='reproduce'):
        runtime.merged_sha()


def test_forecast_environment_uses_proxy_and_separate_agent_directory(runtime, monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'coding-session-key')
    env = runtime.environment(runtime.root / 'code', runtime.root / 'site')
    assert env['NODE_USE_ENV_PROXY'] == '1'
    assert env['PI_CODING_AGENT_DIR'] == str(runtime.home / 'pi-agent')
    assert env['HOME'] == str(runtime.home)
    assert 'OPENAI_API_KEY' not in env


def test_uploader_setup_keeps_credentials_private_and_outside_release(runtime, monkeypatch):
    selected = release(runtime, 'uploader')
    p.link(selected, runtime.current)
    key = {'type': 'service_account', 'client_email': 'uploader@example.iam.gserviceaccount.com',
           'private_key': '-----BEGIN PRIVATE KEY-----\nexample',
           'token_uri': 'https://oauth2.googleapis.com/token'}
    calls = []
    def verify(argv, **kwargs):
        candidate = Path(kwargs['env']['FB_UPLOAD_KEY_FILE'])
        assert json.loads(candidate.read_text()) == key
        assert candidate.stat().st_mode & 0o777 == 0o600
        calls.append(argv)
    monkeypatch.setattr(p, 'run', verify)
    runtime.configure_forecastbench('gs://bucket/team/binary', key)
    private = runtime.home / '.config/forecastbench-uploader'
    assert json.loads((private / 'key.json').read_text()) == key
    assert private.stat().st_mode & 0o777 == 0o700
    assert (private / 'key.json').stat().st_mode & 0o777 == 0o600
    assert json.loads((private / 'settings.json').read_text()) == {
        'prefix': 'gs://bucket/team/binary', 'account': key['client_email']}
    assert not (private / 'candidate-key.json').exists()
    assert len(calls) == 1
    monkeypatch.setattr(p, 'run', lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('auth failed')))
    with pytest.raises(RuntimeError, match='auth failed'):
        runtime.configure_forecastbench('gs://bucket/other/binary', dict(key, private_key='-----BEGIN PRIVATE KEY-----\nreplacement'))
    assert json.loads((private / 'key.json').read_text()) == key
    assert not (private / 'candidate-key.json').exists()


def test_uploader_setup_refuses_personal_credentials(runtime):
    with pytest.raises(ValueError, match='service-account JSON key'):
        runtime.configure_forecastbench('gs://bucket/team/binary', {'type': 'authorized_user'})


def test_preserved_publication_requires_explicit_request_and_keeps_its_provenance(runtime, monkeypatch):
    runtime.config['repository'] = 'https://example.invalid/repo.git'
    runtime.config['github_repository'] = 'example/project'
    source = runtime.root / 'imported-site'
    source.mkdir()
    for name in ('forecasts.csv', 'rationales.csv', 'redlines-data.zip'):
        (source / name).write_text('published data')
    (source / 'index.html').write_text('<html>last good publication</html>')
    p.write_json(source / 'release.json', {'commit': 'b' * 40})
    runtime.config['bootstrap_publication'] = str(source)
    monkeypatch.setattr(runtime, 'merged_sha', lambda _: 'a' * 40)
    def fake_run(argv, **kw):
        if argv[:2] == ['git', 'clone']:
            code = Path(argv[-1])
            (code / 'packages/ops').mkdir(parents=True)
            (code / 'packages/ops/jobs.json').write_text('[]')
        if 'publish_dashboard.sh' in str(argv):
            raise AssertionError('Preserve must not rebuild data')
    monkeypatch.setattr(p, 'run', fake_run)
    monkeypatch.setattr(p, 'output', lambda *a, **kw: 'dependency inventory')
    monkeypatch.setattr(runtime, 'stage_data', lambda code, copy_results: None)
    monkeypatch.setattr(runtime, 'attach_state', lambda _: None)
    monkeypatch.setattr(runtime, 'probe', lambda _: None)
    runtime.deploy(keep_publication=True)
    meta = json.loads((runtime.current / 'release.json').read_text())
    assert meta['commit'] == 'a' * 40
    assert meta['publication'] == 'preserved'
    assert meta['publication_commit'] == 'b' * 40
    assert (runtime.current / 'site/index.html').read_bytes() == (source / 'index.html').read_bytes()


def dashboard(label, value, name='TIMELINE'):
    return ('<html><head><!--' + name + '_DATA-->\n<script>window.__' + name + '__ = ' +
            json.dumps({'value': value, 'instrument': 'published-version'}) +
            ';</script>\n<!--/' + name + '_DATA--></head><body>' + label + '</body></html>').encode()


def published_release(runtime):
    old = release(runtime, 'published')
    site = old / 'site'
    site.mkdir()
    (site / 'index.html').write_bytes(dashboard('old dot layout', 10))
    for name in p.DATA_FILES:
        (site / name).write_bytes(b'published forecast bytes\x00\xff')
    p.write_json(site / 'release.json', {'release': 'published', 'commit': 'b' * 40, 'publication_commit': 'b' * 40})
    p.link(old, runtime.current)
    return old


def fake_install(runtime, monkeypatch, publication=None):
    monkeypatch.setattr(runtime, 'merged_sha', lambda _: 'a' * 40)
    def command(argv, **kw):
        if argv[:2] == ['git', 'clone']:
            code = Path(argv[-1])
            (code / 'packages/ops').mkdir(parents=True)
            (code / 'packages/ops/jobs.json').write_text('[]')
            (code / p.AIRO).mkdir(parents=True)
            (code / p.AIRO / 'index.html').write_bytes(dashboard('aligned dots', 999))
        if 'publish_dashboard.sh' in str(argv):
            if publication is None:
                raise AssertionError('Frontend deployment must not build new forecast data')
            publication(Path(kw['env']['REDLINES_DOCROOT']))
    monkeypatch.setattr(p, 'run', command)
    monkeypatch.setattr(p, 'output', lambda *a, **kw: 'dependencies')
    monkeypatch.setattr(runtime, 'stage_data', lambda code, copy_results: None)
    monkeypatch.setattr(runtime, 'attach_state', lambda _: None)
    monkeypatch.setattr(runtime, 'probe', lambda _: None)


def test_frontend_deploy_publishes_new_ui_with_exact_existing_data_and_exports(runtime, monkeypatch):
    old = published_release(runtime)
    fake_install(runtime, monkeypatch)
    runtime.deploy()
    site = runtime.current / 'site'
    assert b'aligned dots' in (site / 'index.html').read_bytes()
    assert p.data_blocks((site / 'index.html').read_bytes()) == p.data_blocks((old / 'site/index.html').read_bytes())
    for name in p.DATA_FILES:
        assert (site / name).read_bytes() == (old / 'site' / name).read_bytes()
    meta = json.loads((site / 'release.json').read_text())
    assert meta['publication'] == 'frontend'
    assert meta['frontend_commit'] == 'a' * 40
    assert meta['data_snapshot']['origin_commit'] == 'b' * 40
    assert meta['data_snapshot']['sha256'] == p.data_snapshot(old / 'site')['sha256']
    assert (runtime.root / 'previous').resolve() == old


def test_data_publication_failure_cannot_fall_back_or_change_current_site(runtime, monkeypatch):
    old = published_release(runtime)
    def reject(_):
        raise subprocess.CalledProcessError(1, 'publication integrity check')
    fake_install(runtime, monkeypatch, reject)
    with pytest.raises(subprocess.CalledProcessError):
        runtime.deploy(publish_data=True)
    assert runtime.current.resolve() == old
    assert b'old dot layout' in (old / 'site/index.html').read_bytes()


def test_explicit_validated_data_publication_updates_data_provenance(runtime, monkeypatch):
    published_release(runtime)
    def publish(site):
        (site / 'index.html').write_bytes(dashboard('aligned dots', 20))
        for name in p.DATA_FILES:
            (site / name).write_text('new validated forecast data')
    fake_install(runtime, monkeypatch, publish)
    runtime.deploy(publish_data=True)
    meta = json.loads((runtime.current / 'site/release.json').read_text())
    assert meta['publication'] == 'rebuilt'
    assert meta['data_snapshot']['origin_commit'] == 'a' * 40
    assert b'20' in (runtime.current / 'site/index.html').read_bytes()


def test_frontend_requires_existing_publication_and_compatible_markers(runtime, monkeypatch):
    fake_install(runtime, monkeypatch)
    with pytest.raises(RuntimeError, match='No published data snapshot'):
        runtime.deploy()
    assert not runtime.current.exists()
    with pytest.raises(RuntimeError, match='data blocks changed'):
        p.frontend_html(dashboard('new', 5, 'DIFFERENT'), dashboard('old', 3))


@pytest.mark.parametrize('bad', [
    b'<html>no data</html>',
    dashboard('old', 1).replace(b'<!--/TIMELINE_DATA-->', b''),
    dashboard('old', 1) + dashboard('old', 1),
    dashboard('old', 1).replace(b'window.__TIMELINE__', b'window.__OTHER__'),
    dashboard('old', 1).replace(b'<script>', b'<script>bad();'),
])
def test_frontend_rejects_malformed_or_ambiguous_data_boundaries(bad):
    with pytest.raises((RuntimeError, ValueError)):
        p.frontend_html(dashboard('new', 2), bad)


def test_frontend_detects_corrupt_snapshot_and_retains_original_provenance(runtime):
    old = published_release(runtime)
    source = old / 'site'
    meta = json.loads((source / 'release.json').read_text())
    meta.update(publication_commit='c' * 40, data_snapshot={**p.data_snapshot(source), 'origin_commit': None, 'source_release': 'imported'})
    p.write_json(source / 'release.json', meta)
    code = runtime.root / 'candidate-code'
    (code / p.AIRO).mkdir(parents=True)
    (code / p.AIRO / 'index.html').write_bytes(dashboard('aligned dots', 999))
    snapshot = runtime.publish_frontend(code, runtime.root / 'candidate-site')
    assert snapshot['origin_commit'] is None
    assert snapshot['source_release'] == 'imported'
    (source / 'forecasts.csv').write_text('unexpected alteration')
    with pytest.raises(RuntimeError, match='changed unexpectedly'):
        runtime.publish_frontend(code, runtime.root / 'another-site')


def test_frontend_updates_static_assets_without_changing_the_previous_site(runtime):
    old = published_release(runtime)
    code = runtime.root / 'candidate-code'
    (code / p.AIRO / 'web/img').mkdir(parents=True)
    (code / p.AIRO / 'index.html').write_bytes(dashboard('new', 999))
    (code / p.AIRO / 'web/img/logo.svg').write_text('<svg>new logo</svg>')
    site = runtime.root / 'candidate-site'
    runtime.publish_frontend(code, site)
    assert (site / 'web/img/logo.svg').read_text() == '<svg>new logo</svg>'
    assert not (old / 'site/web/img/logo.svg').exists()


def test_scheduled_publication_records_new_data_snapshot(runtime, monkeypatch):
    old = published_release(runtime)
    before = (old / 'site').resolve()
    # Production sites live outside releases; mirror that layout in this fixture.
    saved = runtime.root / 'sites/before'
    before.rename(saved)
    p.link(saved, old / 'site')
    monkeypatch.setattr(p, 'output', lambda *a, **kw: 'fixture publish')
    def publish(argv, **kw):
        site = Path(kw['env']['REDLINES_DOCROOT'])
        (site / 'index.html').write_bytes(dashboard('new forecast', 25))
        for name in p.DATA_FILES:
            (site / name).write_text('validated new forecast')
    monkeypatch.setattr(p, 'run', publish)
    runtime.execute_job('fixture-new-data', {'id': 'forecast', 'kind': 'forecast'})
    meta = json.loads((old / 'site/release.json').read_text())
    assert meta['publication'] == 'rebuilt'
    assert meta['data_snapshot']['sha256'] == p.data_snapshot(old / 'site')['sha256']
    assert meta['data_snapshot']['source_release'] == 'job-fixture-new-data'
    assert b'old dot layout' in (saved / 'index.html').read_bytes()


def test_news_poll_is_free_standalone_job_with_persistent_private_state(runtime, monkeypatch):
    r = release(runtime, 'news')
    p.link(r, runtime.current)
    calls = []
    monkeypatch.setattr(p, 'run', lambda *args, **kw: calls.append((args, kw)))
    jobs = p.validate_jobs([{'id': 'recent-news-poll', 'kind': 'news-poll', 'daily_utc': '11:45'}])
    assert len(list(p.due_jobs(jobs, datetime(2026, 10, 23, 11, 45, tzinfo=timezone.utc)))) == 1
    assert not list(p.due_jobs(jobs, datetime(2026, 10, 23, 12, 0, tzinfo=timezone.utc)))
    assert runtime.execute_job('news-poll-test', jobs[0])
    args, kw = calls[0]
    assert [str(x) for x in args[0]][-2:] == [str(r / 'code' / p.AIRO / 'code/recent_news.py'), 'poll']
    assert kw['env']['AIRO_NEWS_DIR'] == str(runtime.state / 'recent-news')
    assert runtime.current.resolve() == r


def test_retention_keeps_rollback_job_site_and_accrued_data(runtime):
    names = [f'20300101T00000{i}-' + 'a' * 12 for i in range(5)]
    versions = [release(runtime, name) for name in names]
    for r in versions:
        site = runtime.root / 'sites' / r.name
        site.mkdir()
        (site / 'index.html').write_text(r.name)
        p.link(site, r / 'site')
    p.link(versions[1], runtime.current)
    p.link(versions[0], runtime.root / 'previous')
    job = runtime.root / 'sites/job-active'
    job.mkdir()
    p.link(job, versions[1] / 'site')
    runtime.state.mkdir()
    (runtime.state / 'raw').write_text('do not remove')
    (runtime.root / 'runs/job.json').write_text('{}')
    (runtime.root / 'logs/job.log').write_text('diagnostic')
    # A failed candidate without its final site symlink retains its partial site.
    (versions[-1] / 'site').unlink()
    runtime.prune()
    assert all(r.exists() for r in [versions[0], versions[1], versions[4]])
    assert not versions[2].exists() and not versions[3].exists()
    assert job.exists()
    assert (runtime.root / 'sites' / names[-1]).exists()
    assert not (runtime.root / 'sites' / names[2]).exists()
    assert (runtime.state / 'raw').read_text() == 'do not remove'
    assert (runtime.root / 'runs/job.json').exists()
    assert (runtime.root / 'logs/job.log').exists()


def test_retention_never_follows_external_symlinks(runtime, tmp_path):
    external = tmp_path / 'external'
    external.mkdir()
    (external / 'precious').write_text('keep')
    (runtime.root / 'releases/20300101T000000-aaaaaaaaaaaa').symlink_to(external)
    (runtime.root / 'sites/job-external').symlink_to(external)
    runtime.prune()
    assert (external / 'precious').read_text() == 'keep'
    p.link(external, runtime.current)
    with pytest.raises(RuntimeError, match='escapes'):
        runtime.prune()


def test_low_disk_preflight_does_not_fetch_install_or_change_current(runtime, monkeypatch):
    old = release(runtime, 'old')
    p.link(old, runtime.current)
    monkeypatch.setattr(p.shutil, 'disk_usage', lambda _: type('Disk', (), {'total': 10*1024**3, 'used': 9*1024**3, 'free': 1024**3})())
    monkeypatch.setattr(runtime, 'merged_sha', lambda _: pytest.fail('must not fetch'))
    with pytest.raises(RuntimeError, match='Insufficient deployment storage'):
        runtime.deploy()
    assert runtime.current.resolve() == old
    assert list((runtime.root / 'releases').iterdir()) == [old]
    assert not runtime.storage_status()['healthy']


def test_low_disk_records_and_pages_preflight_failure_without_paid_work(runtime, monkeypatch):
    p.link(release(runtime, "old"), runtime.current)
    monkeypatch.setattr(p, "output", lambda *a, **kw: "airo publish none")
    sent = alerts(runtime, monkeypatch)
    def no_space(**kw):
        raise RuntimeError('Insufficient deployment storage')
    monkeypatch.setattr(runtime, 'require_space', no_space)
    monkeypatch.setattr(p, 'run', lambda *a, **kw: pytest.fail('must not run paid work'))
    with pytest.raises(RuntimeError, match='Insufficient'):
        runtime.execute_job('paid', {'id': 'forecast', 'kind': 'forecast'})
    receipt = json.loads((runtime.root / 'runs/paid.json').read_text())
    assert receipt['status'] == 'failed'
    assert receipt['stage'] == 'preflight FAILED'
    assert receipt['finished']
    assert 'Insufficient deployment storage' in (runtime.root / 'logs/paid.log').read_text()
    assert len(sent) == 1 and sent[0][1] == 'preflight FAILED'
    assert not runtime.execute_job('paid', {'id': 'forecast', 'kind': 'forecast'})
    assert len(sent) == 1


def test_inode_exhaustion_blocks_deployment(runtime, monkeypatch):
    monkeypatch.setattr(runtime, 'storage_status', lambda: {'free_bytes': 100*1024**3, 'min_free_bytes': 5*1024**3, 'inode_used_percent': 99})
    with pytest.raises(RuntimeError, match='inode usage 99'):
        runtime.require_space()


def test_status_lists_receipts_by_start_time_not_filename(runtime, capsys):
    # Alphabetical slicing previously hid airo-* behind news and smoke keys.
    for i in range(12):
        p.write_json(runtime.root / 'runs' / f'z-smoke-{i}.json',
                     {'key': f'z-smoke-{i}', 'started': f'2026-10-{i+1:02}T12:00:00Z'})
    p.write_json(runtime.root / 'runs/airo-latest.json',
                 {'key': 'airo-latest', 'started': '2026-10-28T12:00:00Z', 'status': 'failed'})
    runtime.status()
    receipts = json.loads(capsys.readouterr().out)['recent_runs']
    assert len(receipts) == 10
    assert receipts[0]['key'] == 'airo-latest'


def alerts(runtime, monkeypatch):
    sent = []
    monkeypatch.setattr(runtime, 'alert', lambda job, message, log=None, title='run FAILED': sent.append((job['id'], title, message)))
    return sent


def test_failed_job_pages_once_unless_the_job_already_paged(runtime, monkeypatch):
    p.link(release(runtime, 'old'), runtime.current)
    sent = alerts(runtime, monkeypatch)
    def fail(argv, **kw):
        raise subprocess.CalledProcessError(1, 'job')
    monkeypatch.setattr(p, 'run', fail)
    monkeypatch.setattr(p, 'output', lambda *a, **kw: 'airo publish none')
    job = {'id': 'airo', 'kind': 'forecast', 'daily_utc': '12:00'}
    with pytest.raises(subprocess.CalledProcessError):
        runtime.execute_job('quiet-job', job)
    assert [(j, t) for j, t, _ in sent] == [('airo', 'run FAILED')]
    def page_then_fail(argv, **kw):   # the job says what went wrong itself, through the shared sender's ledger
        Path(kw['env']['FRI_ALERT_LEDGER']).write_text(json.dumps({'severity': 'page', 'title': 'run FAILED'}) + '\n')
        raise subprocess.CalledProcessError(1, 'job')
    monkeypatch.setattr(p, 'run', page_then_fail)
    with pytest.raises(subprocess.CalledProcessError):
        runtime.execute_job('loud-job', job)
    assert len(sent) == 1


def test_a_run_that_succeeds_but_cannot_publish_is_a_publish_failure(runtime, monkeypatch):
    p.link(release(runtime, 'old'), runtime.current)
    sent = alerts(runtime, monkeypatch)
    def run_and_write_a_bad_site(argv, **kw):
        (Path(kw['env']['REDLINES_DOCROOT']) / 'index.html').write_text('not a dashboard')
    monkeypatch.setattr(p, 'run', run_and_write_a_bad_site)
    monkeypatch.setattr(p, 'output', lambda *a, **kw: 'airo publish none')
    with pytest.raises(Exception):
        runtime.execute_job('bad-site', {'id': 'airo', 'kind': 'forecast', 'daily_utc': '12:00'})
    assert [(j, t) for j, t, _ in sent] == [('airo', 'publish FAILED')]


def test_a_failed_bucket_copy_pages_and_the_job_still_succeeds(runtime, monkeypatch):
    p.link(release(runtime, 'old'), runtime.current)
    runtime.config['results_bucket'] = 'gs://bucket/'
    sent = alerts(runtime, monkeypatch)
    copies = []
    def run_then_fail_the_copy(argv, **kw):
        if argv[0] == 'gcloud':
            copies.append(argv[-2:])
            raise subprocess.CalledProcessError(1, 'gcloud')
    monkeypatch.setattr(p, 'run', run_then_fail_the_copy)
    monkeypatch.setattr(p, 'output', lambda *a, **kw: 'airo')
    assert runtime.execute_job('copy-fails', {'id': 'airo', 'kind': 'forecast', 'daily_utc': '12:00'})
    assert copies == [[runtime.state / 'results', 'gs://bucket/airo/results']]
    assert [(j, t) for j, t, _ in sent] == [('airo', 'backup FAILED')]
    assert json.loads((runtime.root / 'runs/copy-fails.json').read_text())['status'] == 'succeeded'


def test_the_bucket_copy_leaves_out_rebuilt_files_and_adds_data_and_questions(runtime, monkeypatch):
    p.link(release(runtime, 'old'), runtime.current)
    (runtime.state / 'data').mkdir(parents=True)
    runtime.config['results_bucket'] = 'gs://bucket'
    calls = []
    monkeypatch.setattr(p, 'run', lambda argv, **kw: calls.append(argv[3:]))
    runtime.backup()
    rebuilt, questions = calls[0][2], calls[2][2]
    assert [c[-2:] for c in calls] == [[runtime.state / 'results', 'gs://bucket/airo/results'],
                                       [runtime.state / 'data', 'gs://bucket/airo/data'],
                                       [runtime.current.resolve() / 'code' / p.AIRO / 'data', 'gs://bucket/airo/questions']]
    assert calls[1] == ['--recursive', runtime.state / 'data', 'gs://bucket/airo/data']
    excluded = lambda regex, path: bool(re.match(regex, path))
    assert all(excluded(rebuilt, f) for f in ('graph1_data.json', 'forecasts.csv', 'redlines-data.zip'))
    assert not any(excluded(rebuilt, f) for f in ('runs/2026-11-30T1200Z.jsonl', 'conditional_runs_combined.jsonl',
                                                  'axes_runs/x.jsonl', 'graph3_data.json'))
    assert not any(excluded(questions, f) for f in ('instruments/legacy-2026-08-31/autoarc_ladder.json',
                                                    'autoarc_ladder.json', 'axes_conditions.json'))
    assert all(excluded(questions, f) for f in ('causal/x.csv', 'human_baselines.json', 'instruments_old.json'))


def test_a_failed_news_poll_is_a_notice_and_a_failed_run_a_page(runtime, monkeypatch):
    r = release(runtime, 'old')
    p.link(r, runtime.current)
    sent = []
    monkeypatch.setattr(p.subprocess, 'run', lambda argv, **kw: sent.append([str(a) for a in argv]))
    runtime.alert({'id': 'recent-news-poll', 'kind': 'news-poll'}, 'poll failed')
    runtime.alert({'id': 'airo', 'kind': 'forecast'}, 'run failed')
    runtime.alert({'id': 'round', 'kind': 'forecastbench'}, 'not ready')
    def args(argv):
        return [argv[argv.index(flag) + 1] for flag in ('--deployment', '--severity', '--title')]
    assert [args(a) for a in sent] == [['airo', 'notice', 'news fetch failed'], ['airo', 'page', 'run FAILED'],
                                      ['forecastbench', 'page', 'run FAILED']]


def test_missed_and_interrupted_jobs_page_once_and_are_not_run_late(runtime, monkeypatch):
    monkeypatch.setattr(p, "output", lambda *a, **kw: "airo publish none")
    p.link(release(runtime, 'old'), runtime.current)
    (runtime.root / 'jobs-enabled').touch()
    switched_on = datetime(2030, 11, 7, 18, 0, tzinfo=timezone.utc).timestamp()
    p.os.utime(runtime.root / 'jobs-enabled', (switched_on, switched_on))
    p.os.utime(runtime.current, (switched_on, switched_on), follow_symlinks=False)
    sent = alerts(runtime, monkeypatch)
    jobs = [{'id': 'airo', 'kind': 'forecast', 'daily_utc': '12:00'},
            {'id': 'round', 'kind': 'forecastbench', 'at': '2030-11-08T00:05:00Z', 'due': '2030-11-08'},
            {'id': 'old-round', 'kind': 'forecastbench', 'at': '2030-11-01T00:05:00Z', 'due': '2030-11-01'}]
    # The round ran all day (its receipt exists); the daily job's minute passed meanwhile.
    p.write_json(runtime.root / 'runs/round-20301108T0005.json', {'key': 'round-20301108T0005', 'job': 'round', 'status': 'succeeded'})
    now = datetime(2030, 11, 8, 23, 4, 20, tzinfo=timezone.utc)
    runtime.report_unrun(jobs, now)
    assert len(sent) == 1 and sent[0][0] == 'airo' and 'never started' in sent[0][2]   # not 11-07's (before switch-on), not the old round's
    assert json.loads((runtime.root / 'runs/airo-20301108.json').read_text())['status'] == 'missed'
    runtime.report_unrun(jobs, now)
    assert len(sent) == 1
    assert not runtime.execute_job('airo-20301108', jobs[0])
    # A job due this very minute is not missed: it is about to start.
    runtime.report_unrun(jobs, datetime(2030, 11, 9, 12, 0, 30, tzinfo=timezone.utc))
    assert len(sent) == 1
    # A receipt still `running` while nothing holds the lock is a job that died.
    receipt = runtime.root / 'runs/airo-20301109.json'
    p.write_json(receipt, {'key': 'airo-20301109', 'job': 'airo', 'status': 'running'})
    stamp = datetime(2030, 11, 9, 12, 0, tzinfo=timezone.utc).timestamp()
    p.os.utime(receipt, (stamp, stamp))
    runtime.report_unrun(jobs, datetime(2030, 11, 9, 12, 30, tzinfo=timezone.utc))
    assert len(sent) == 2 and 'was running when the scheduler stopped' in sent[1][2]
    assert json.loads(receipt.read_text())['status'] == 'interrupted'


def test_deployment_refuses_a_release_with_no_alert_channel(runtime, monkeypatch):
    published_release(runtime)
    fake_install(runtime, monkeypatch)
    install = p.run
    checked = []
    def command(argv, **kw):
        if [str(a) for a in argv[1:]] == ['-m', 'fri_forecaster.alert', 'check']:
            checked.append(1)
            raise subprocess.CalledProcessError(1, 'alert check')
        return install(argv, **kw)
    monkeypatch.setattr(p, 'run', command)
    before = runtime.current.resolve()
    with pytest.raises(subprocess.CalledProcessError):
        runtime.deploy('a' * 40)
    assert checked and runtime.current.resolve() == before


def test_a_candidate_that_can_build_releases_builds_itself(runtime, monkeypatch):
    """The live release clones and checks out; the candidate's own script does the rest."""
    published_release(runtime)
    fake_install(runtime, monkeypatch)
    runtime.config_path = '/private/runtime.json'
    install, handed = p.run, []
    def command(argv, **kw):
        install(argv, **kw)
        if argv[:2] == ['git', 'clone']:
            (Path(argv[-1]) / 'code').mkdir()
            (Path(argv[-1]) / 'code/production.py').write_text('# the candidate')
        if 'build-release' in argv:
            handed.append([str(a) for a in argv])
    monkeypatch.setattr(p, 'run', command)
    monkeypatch.setattr(p, 'output', lambda argv, **kw: 'usage: {deploy,build-release}' if '--help' in argv else 'dependencies')
    monkeypatch.setattr(runtime, 'build_release', lambda *a, **kw: pytest.fail('the live release built the candidate'))
    runtime.deploy('a' * 40, keep_publication=True)
    [argv] = handed
    name = argv[argv.index('--release') + 1]
    assert argv[1] == str(runtime.root / 'releases' / name / 'code/code/production.py')
    assert argv[2:4] == ['--config', '/private/runtime.json'] and argv[-3:] == ['--commit', 'a' * 40, '--keep-publication']


def test_a_candidate_without_a_builder_is_built_by_the_live_release(runtime, monkeypatch):
    old = published_release(runtime)
    fake_install(runtime, monkeypatch)
    runtime.config_path = '/private/runtime.json'
    install = p.run
    def command(argv, **kw):
        install(argv, **kw)
        if argv[:2] == ['git', 'clone']:
            (Path(argv[-1]) / 'code').mkdir()
            (Path(argv[-1]) / 'code/production.py').write_text('# an older commit')
    monkeypatch.setattr(p, 'run', command)
    monkeypatch.setattr(p, 'output', lambda argv, **kw: 'usage: {deploy,rollback}' if '--help' in argv else 'dependencies')
    runtime.deploy('a' * 40)
    assert runtime.current.resolve() != old and json.loads((runtime.current / 'release.json').read_text())['commit'] == 'a' * 40


def test_a_failed_handover_marks_the_candidate_and_keeps_the_live_release(runtime, monkeypatch):
    old = published_release(runtime)
    fake_install(runtime, monkeypatch)
    runtime.config_path = '/private/runtime.json'
    install = p.run
    def command(argv, **kw):
        if 'build-release' in argv:
            raise subprocess.CalledProcessError(1, 'build-release')
        install(argv, **kw)
        if argv[:2] == ['git', 'clone']:
            (Path(argv[-1]) / 'code').mkdir()
            (Path(argv[-1]) / 'code/production.py').write_text('# the candidate')
    monkeypatch.setattr(p, 'run', command)
    monkeypatch.setattr(p, 'output', lambda argv, **kw: 'usage: {deploy,build-release}' if '--help' in argv else 'dependencies')
    with pytest.raises(subprocess.CalledProcessError):
        runtime.deploy('a' * 40)
    assert runtime.current.resolve() == old
    assert [f.parent.name for f in (runtime.root / 'releases').glob('*/failed.json')]


def test_forecast_with_nothing_due_skips_before_storage_or_runner(runtime, monkeypatch):
    p.link(release(runtime, 'old'), runtime.current)
    sent = alerts(runtime, monkeypatch)
    monkeypatch.setattr(p, 'output', lambda *a, **kw: '')
    monkeypatch.setattr(runtime, 'require_space', lambda **kw: pytest.fail('off-day must not check forecast storage'))
    monkeypatch.setattr(p, 'run', lambda *a, **kw: pytest.fail('off-day must not launch runner'))
    monkeypatch.setattr(runtime, 'save_generated_data', lambda *a: pytest.fail('off-day must not copy data'))
    job = {'id': 'airo', 'kind': 'forecast'}
    assert runtime.execute_job('off-day', job)
    record = json.loads((runtime.root / 'runs/off-day.json').read_text())
    assert record['status'] == 'skipped'
    assert record['reason'] == 'No forecast conditions due'
    assert record['finished']
    assert not (runtime.root / 'sites/job-off-day').exists()
    assert not runtime.execute_job('off-day', job)
    assert sent == []


def test_unreadable_forecast_schedule_records_preflight_failure(runtime, monkeypatch):
    p.link(release(runtime, 'old'), runtime.current)
    sent = alerts(runtime, monkeypatch)
    def fail(*a, **kw):
        raise subprocess.CalledProcessError(1, 'experiments due')
    monkeypatch.setattr(p, 'output', fail)
    monkeypatch.setattr(runtime, 'require_space', lambda **kw: pytest.fail('schedule must be checked first'))
    monkeypatch.setattr(p, 'run', lambda *a, **kw: pytest.fail('must not launch runner'))
    with pytest.raises(subprocess.CalledProcessError):
        runtime.execute_job('bad-schedule', {'id': 'airo', 'kind': 'forecast'})
    record = json.loads((runtime.root / 'runs/bad-schedule.json').read_text())
    assert record['status'] == 'failed' and record['stage'] == 'preflight FAILED'
    assert len(sent) == 1 and sent[0][1] == 'preflight FAILED'


def test_scheduled_forecast_does_not_reserve_deployment_copies(runtime, monkeypatch):
    old = release(runtime, '20301108T000000-' + 'a' * 12)
    p.link(old, runtime.current)
    # Installed code and historical state are reused, not copied by a job.
    (old / 'code/large').write_bytes(b'x' * 4096)
    runtime.state.mkdir()
    (runtime.state / 'history').write_bytes(b'x' * 4096)
    (old / 'site').mkdir()
    (old / 'site/index.html').write_bytes(b'x' * 128)
    monkeypatch.setattr(runtime, 'storage_status', lambda: {
        'free_bytes': 2 * 1024**3 + 512, 'min_free_bytes': 0, 'inode_used_percent': 1})
    runtime.require_space(publish_data=True, job_kind='forecast')
    with pytest.raises(RuntimeError, match='Insufficient deployment storage'):
        runtime.require_space(publish_data=True)
    monkeypatch.setattr(runtime, 'storage_status', lambda: {
        'free_bytes': 2 * 1024**3 + 128, 'min_free_bytes': 0, 'inode_used_percent': 1})
    with pytest.raises(RuntimeError, match='Insufficient job storage'):
        runtime.require_space(publish_data=True, job_kind='forecast')


def test_due_forecast_prunes_before_storage_preflight(runtime, monkeypatch):
    p.link(release(runtime, 'old'), runtime.current)
    monkeypatch.setattr(p, 'output', lambda *a, **kw: 'airo aside shadow')
    order = []
    monkeypatch.setattr(runtime, 'prune_locked', lambda: order.append('prune'))
    monkeypatch.setattr(runtime, 'require_space', lambda **kw: order.append(('storage', kw)))
    monkeypatch.setattr(p, 'run', lambda argv, **kw: order.append('panel_refresh' if 'fri_forecaster.panel_refresh' in argv else 'run'))
    runtime.execute_job('due', {'id': 'airo', 'kind': 'forecast'})
    assert order == ['prune', ('storage', {'publish_data': False, 'job_kind': 'forecast'}), 'panel_refresh', 'run']


@pytest.mark.parametrize('schedule_fails', [False, True])
def test_missed_offday_checks_cadence_and_records_outcome_once(runtime, monkeypatch, schedule_fails):
    p.link(release(runtime, 'old'), runtime.current)
    stamp = datetime(2026, 11, 16, 11, 0, tzinfo=timezone.utc).timestamp()
    (runtime.root / 'jobs-enabled').touch()
    p.os.utime(runtime.root / 'jobs-enabled', (stamp, stamp))
    p.os.utime(runtime.current, (stamp, stamp), follow_symlinks=False)
    sent = alerts(runtime, monkeypatch)
    def schedule(argv, **kw):
        assert argv[-2:] == ['--date', '2026-11-16']
        if schedule_fails:
            raise subprocess.CalledProcessError(1, 'experiments due')
        return ''
    monkeypatch.setattr(p, 'output', schedule)
    job = {'id': 'airo', 'kind': 'forecast', 'daily_utc': '12:00'}
    now = datetime(2026, 11, 16, 12, 1, tzinfo=timezone.utc)
    runtime.report_unrun([job], now)
    runtime.report_unrun([job], now)
    record = json.loads((runtime.root / 'runs/airo-20261116.json').read_text())
    assert record['status'] == ('failed' if schedule_fails else 'skipped')
    assert len(sent) == int(schedule_fails)
    if sent:
        assert sent[0][1] == 'preflight FAILED'


@pytest.mark.parametrize("name,block,download", [("eeai", "EEAI", "eeai-data.zip"), ("rsi", "SURVEY", None)])
def test_survey_frontend_retains_its_publication(tmp_path, name, block, download):
    runtime = p.Runtime({"dashboard": name, "root": str(tmp_path), "path": "/usr/bin", "socket": str(tmp_path / "site.sock")})
    old = release(runtime, "old")
    site = old / "site"
    site.mkdir()
    (site / "index.html").write_bytes(dashboard("old UI", 21, block))
    if download:
        (site / download).write_bytes(b"old download")
    p.write_json(site / "release.json", {"dashboard": name, "commit": "a"*40})
    p.link(old, runtime.current)
    repo = Path(__file__).resolve().parents[3]
    new = tmp_path / "candidate"
    snapshot = runtime.publish_frontend(repo, new)
    assert p.data_blocks((new / "index.html").read_bytes()) == p.data_blocks((site / "index.html").read_bytes())
    assert b"old UI" not in (new / "index.html").read_bytes()
    assert snapshot["sha256"] == p.data_snapshot(site, runtime.dashboard.downloads)["sha256"]
    if download:
        assert (new / download).read_bytes() == b"old download"


def test_no_open_targets_skips_without_publishing(tmp_path, monkeypatch, runtime):
    runtime = p.Runtime({"dashboard": "eeai", "root": str(tmp_path), "path": "/usr/bin", "socket": str(tmp_path / "site.sock")})
    active = release(runtime, "active")
    p.link(active, runtime.current)
    refreshed = []

    def empty(argv, **kwargs):
        if "fri_forecaster.panel_refresh" in argv:
            refreshed.append(argv)
            return
        assert kwargs["env"]["DASHBOARD_SCHEDULED_FORECAST"] == "1"
        assert kwargs["env"]["FRI_PANEL_REFRESHED"] == "1"
        assert "--inline" not in argv and "--workspace" not in argv
        assert argv[argv.index("-m") + 1:argv.index("-m") + 4] == ["eeai", "run", "--out"]
        raise p.subprocess.CalledProcessError(p.resolutions.NO_OPEN_TARGETS, argv)
    monkeypatch.setattr(p, "run", empty)
    assert runtime.execute_job("all-settled", {"id": "eeai", "kind": "forecast"})
    assert len(refreshed) == 1
    receipt = json.loads((runtime.root / "runs/all-settled.json").read_text())
    assert receipt["status"] == "skipped"
    assert not (runtime.state / "results").exists()


def test_survey_job_failure_does_not_publish_partial_models(tmp_path, monkeypatch, runtime):
    runtime = p.Runtime({"dashboard": "eeai", "root": str(tmp_path), "path": "/usr/bin", "socket": str(tmp_path / "site.sock")})
    active = release(runtime, "active")
    p.link(active, runtime.current)
    calls = []

    def fail_after_one_model(argv, **kwargs):
        if "fri_forecaster.panel_refresh" in argv:
            return
        calls.append(argv)
        (Path(argv[-1]) / "partial.jsonl").write_text("partial row")
        raise RuntimeError("model failure")

    monkeypatch.setattr(p, "run", fail_after_one_model)
    monkeypatch.setattr(runtime, "alert", lambda *args, **kwargs: None)
    with pytest.raises(RuntimeError, match="model failure"):
        runtime.execute_job("attempt-one", {"id": "eeai", "kind": "forecast"})
    assert not (runtime.state / "results").exists()
    assert (runtime.state / "attempts/attempt-one/partial.jsonl").is_file()
    assert not runtime.execute_job("attempt-one", {"id": "eeai", "kind": "forecast"})
    assert len(calls) == 1


def test_survey_forecast_switches_site_and_keeps_results(tmp_path, monkeypatch, runtime):
    runtime = p.Runtime({"dashboard": "rsi", "root": str(tmp_path), "path": "/usr/bin", "socket": str(tmp_path / "site.sock")})
    active = release(runtime, "active")
    p.link(active, runtime.current)
    seen = {}
    def scripted(argv, **kw):
        if "fri_forecaster.panel_refresh" in argv:
            seen["refresh"] = argv
            return
        if "rsi_dashboard.run" in argv:
            seen["argv"] = argv
            seen["rsi_results"] = kw["env"].get("RSI_RESULTS")
            (Path(argv[-1]) / "dated-run").mkdir()
        else:
            results = Path(argv[argv.index("--results") + 1])
            assert (results / "dated-run").is_dir()
            (Path(argv[-1]) / "index.html").write_bytes(dashboard("survey", 42, "SURVEY"))
    monkeypatch.setattr(p, "run", scripted)
    assert runtime.execute_job("rsi-example", {"id": "rsi", "kind": "forecast"})
    assert seen["refresh"] == [active / "code/.venv/bin/python", "-m", "fri_forecaster.panel_refresh"]
    assert "--condition" in seen["argv"] and seen["argv"][seen["argv"].index("--condition") + 1] == "sees-last-forecast"
    assert "--inline" not in seen["argv"] and "--workspace" not in seen["argv"]
    assert "fri-blocked" not in seen["argv"] and "both" not in seen["argv"]
    assert seen["rsi_results"] == str(runtime.state / "results")
    assert (active / "site").resolve() == runtime.root / "sites/job-rsi-example"
    expected = p.data_snapshot(active / "site", ())
    assert json.loads((active / "release.json").read_text())["data_snapshot"]["sha256"] == expected["sha256"]


def test_runtime_dispatches_only_its_schedule(tmp_path):
    config = {"root": str(tmp_path/"rsi"), "dashboard": "rsi", "socket": "rsi.sock", "path": "/usr/bin"}
    rsi = p.Runtime(config)
    jobs = [{"id": "airo", "kind": "forecast", "daily_utc": "12:00"},
            {"id": "weekly-rsi", "dashboard": "rsi", "kind": "forecast", "at": "2030-01-01T12:00Z"}]
    p.write_json(tmp_path / p.JOBS, jobs)
    assert rsi.jobs(tmp_path) == jobs[1:]
    with pytest.raises(ValueError):
        p.validate_jobs([dict(jobs[1], kind="news-poll")])


def test_weekly_jobs_use_identical_live_and_missed_keys():
    job = {"id": "survey", "dashboard": "rsi", "kind": "forecast", "weekly_utc": "Fri 09:30"}
    at = datetime(2026, 11, 20, 9, 30, tzinfo=timezone.utc)
    key = "survey-20261120"
    assert list(p.due_jobs([job], at.replace(second=55))) == [(key, job)]
    assert not list(p.due_jobs([job], at.replace(day=21)))
    assert list(p.scheduled_between([job], at.replace(day=19), at.replace(day=21))) == [(key, job, at)]
    for bad in [dict(job, daily_utc="09:30"), dict(job, weekly_utc="Fri 25:00")]:
        with pytest.raises(ValueError):
            p.validate_jobs([bad])


@pytest.mark.parametrize("name", ["rsi", "eeai"])
def test_remote_publish_failure_pages_separately_from_survey_failure(runtime, monkeypatch, name):
    runtime.name = name
    runtime.dashboard = p.DASHBOARDS[name]
    p.link(release(runtime, 'old'), runtime.current)
    sent = alerts(runtime, monkeypatch)
    job = {'id': name + '-weekly', 'kind': 'forecast'}
    def forecast(argv, **kw):
        if 'stdout' in kw:
            raise RuntimeError('model unavailable')
    monkeypatch.setattr(p, 'run', forecast)
    with pytest.raises(RuntimeError, match='model unavailable'):
        runtime.execute_job('attempt', job)
    assert sent[-1][1] == 'run FAILED'
    assert 'failed to produce forecast' in sent[-1][2]
    def finish(argv, **kw):
        if 'fri_forecaster.panel_refresh' in argv:
            return
        out = runtime.state / 'attempts/completed'
        (out / 'result').write_text('completed')
    monkeypatch.setattr(p, 'run', finish)
    monkeypatch.setattr(runtime, 'build_data', lambda code, site, env, **kw: (site / 'index.html').write_text('site'))
    monkeypatch.setattr(runtime, 'verify_site', lambda site: None)
    monkeypatch.setattr(p, 'data_snapshot', lambda *args: {'sha256': '0'*64})
    def disconnected(site):
        assert (site / 'release.json').exists()
        raise OSError('edge offline')
    monkeypatch.setattr(runtime, 'publish_public', disconnected)
    with pytest.raises(OSError, match='edge offline'):
        runtime.execute_job('completed', job)
    assert sent[-1][1] == 'publish FAILED'
    assert 'failed to publish dashboard' in sent[-1][2]
    assert (runtime.state / 'results/result').read_text() == 'completed'


def test_economic_refresh_failure_keeps_publication(tmp_path, runtime, monkeypatch):
    runtime = p.Runtime({"dashboard": "eeai", "root": str(tmp_path), "path": "/usr/bin", "socket": "eeai.sock"})
    active = release(runtime, "active")
    old_site = active / "site"
    old_site.mkdir()
    (old_site / "index.html").write_text("prior publication")
    p.link(active, runtime.current)

    def unavailable(argv, **kwargs):
        assert argv[-3:] == ["-m", "eeai", "refresh"]
        assert kwargs["env"]["EEAI_RESULTS"] == str(runtime.state / "economic-data")
        raise RuntimeError("FRED unavailable")

    monkeypatch.setattr(p, "run", unavailable)
    monkeypatch.setattr(runtime, "alert", lambda *args, **kwargs: None)
    with pytest.raises(RuntimeError, match="FRED unavailable"):
        runtime.execute_job("eeai-refresh-example", {"id": "eeai-economic-data", "kind": "refresh"})
    assert (old_site / "index.html").read_text() == "prior publication"
    assert json.loads((runtime.root / "runs/eeai-refresh-example.json").read_text())["status"] == "failed"


def test_dashboard_refresh_registration_and_default_schedule(monkeypatch):
    from dataclasses import replace

    job = {"id": "survey-evidence", "dashboard": "rsi", "kind": "refresh"}
    with pytest.raises(ValueError, match="no registered refresh command"):
        p.validate_jobs([job])
    monkeypatch.setitem(p.DASHBOARDS, "rsi", replace(p.DASHBOARDS["rsi"], refresh=("-m", "example", "refresh")))
    at = datetime(2030, 1, 1, 15, 15, tzinfo=timezone.utc)
    assert list(p.due_jobs([job], at)) == [("survey-evidence-20300101", job)]
    override = dict(job, daily_utc="08:00")
    assert not list(p.due_jobs([override], at))
    assert list(p.due_jobs([override], at.replace(hour=8, minute=0))) == [("survey-evidence-20300101", override)]


def test_wait_polls_pinned_commit_until_required_checks_pass(runtime, monkeypatch):
    runtime.config.update(repository='test', github_repository='example/project')
    sha = 'b' * 40
    checks = [{'id': i, 'name': name, 'status': 'completed', 'conclusion': 'success',
               'app': {'slug': 'github-actions'}} for i, name in enumerate(p.REQUIRED_CHECKS)]
    replies = iter([[], checks])
    def answer(argv):
        if argv[0] == 'gh':
            assert sha in argv[2]
            return json.dumps({'check_runs': next(replies)})
        return sha
    monkeypatch.setattr(p, 'output', answer)
    monkeypatch.setattr(p, 'run', lambda *a: None)
    monkeypatch.setattr(p.time, 'sleep', lambda seconds: None)
    assert runtime.merged_sha(sha, wait=True) == sha


class _Reply:
    def __init__(self, checks):
        self.body = json.dumps({'check_runs': checks}).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


def _passing_checks():
    return [{'id': i, 'name': name, 'status': 'completed', 'conclusion': 'success',
             'app': {'slug': 'github-actions'}} for i, name in enumerate(sorted(p.REQUIRED_CHECKS))]


def _gate_without_gh(runtime, monkeypatch, replies, gh_exit=4):
    """merged_sha with gh failing as given and api.github.com answering from `replies`."""
    runtime.config.update(repository='test', github_repository='example/project')
    sha = 'c' * 40
    requests, sleeps = [], []

    def answer(argv, **kw):
        if argv[0] == 'gh':
            raise subprocess.CalledProcessError(gh_exit, argv)
        return sha

    def urlopen(req, timeout=None):
        requests.append(req)
        reply = replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return _Reply(reply)

    monkeypatch.setattr(p, 'output', answer)
    monkeypatch.setattr(p, 'run', lambda *a, **kw: None)
    monkeypatch.setattr(p.time, 'sleep', sleeps.append)
    monkeypatch.setattr(p.urllib.request, 'urlopen', urlopen)
    return sha, requests, sleeps


def test_checks_are_read_anonymously_when_gh_is_not_logged_in(runtime, monkeypatch):
    sha, requests, sleeps = _gate_without_gh(runtime, monkeypatch, [_passing_checks()])
    assert runtime.merged_sha(sha) == sha
    (req,) = requests
    assert req.full_url == f'https://api.github.com/repos/example/project/commits/{sha}/check-runs?per_page=100'
    assert not any(k.lower() == 'authorization' for k in req.headers)
    assert sleeps == []


@pytest.mark.parametrize('gh_exit', [1, 2, 127])
def test_any_other_gh_failure_still_stops_the_deploy(runtime, monkeypatch, gh_exit):
    sha, requests, _ = _gate_without_gh(runtime, monkeypatch, [_passing_checks()], gh_exit=gh_exit)
    with pytest.raises(subprocess.CalledProcessError):
        runtime.merged_sha(sha)
    assert requests == []


def test_the_anonymous_path_applies_the_same_rule_to_the_checks(runtime, monkeypatch):
    failing = _passing_checks() + [{'id': 100, 'name': 'reproduce', 'status': 'completed', 'conclusion': 'failure',
                                    'app': {'slug': 'github-actions'}}]
    sha, _, _ = _gate_without_gh(runtime, monkeypatch, [failing])
    with pytest.raises(RuntimeError, match='Required checks have not passed for this commit: reproduce'):
        runtime.merged_sha(sha)

    # A check of the right name from another app does not count.
    foreign = [dict(c, app={'slug': 'someone-else'}) for c in _passing_checks()]
    sha, _, _ = _gate_without_gh(runtime, monkeypatch, [foreign])
    with pytest.raises(RuntimeError, match='Required checks have not passed'):
        runtime.merged_sha(sha)

    # Missing or pending checks are not a pass, and without --wait there is no second look.
    for checks in ([], [dict(c, status='in_progress', conclusion=None) for c in _passing_checks()]):
        sha, requests, sleeps = _gate_without_gh(runtime, monkeypatch, [checks, _passing_checks()])
        with pytest.raises(RuntimeError, match='Required checks have not passed'):
            runtime.merged_sha(sha)
        assert len(requests) == 1 and sleeps == []


def test_anonymous_waiting_stays_inside_the_hourly_limit(runtime, monkeypatch):
    pending = [dict(c, status='in_progress', conclusion=None) for c in _passing_checks()]
    sha, requests, sleeps = _gate_without_gh(runtime, monkeypatch, [pending, pending, _passing_checks()])
    assert runtime.merged_sha(sha, wait=True) == sha
    assert len(requests) == 3
    assert sleeps == [p.ANONYMOUS_CHECK_POLL_SECONDS] * 2
    # The whole 30-minute wait makes fewer requests than one address is allowed in an hour.
    assert 1800 / p.ANONYMOUS_CHECK_POLL_SECONDS + 1 <= 30
    assert p.CHECK_POLL_SECONDS == 15


@pytest.mark.parametrize('code, text', [(403, 'hourly limit'), (429, 'hourly limit'), (404, 'not public'), (500, 'HTTP 500')])
def test_an_unreadable_anonymous_reply_is_a_clear_refusal(runtime, monkeypatch, code, text):
    error = p.urllib.error.HTTPError('https://api.github.com/x', code, 'no', {}, None)
    sha, _, _ = _gate_without_gh(runtime, monkeypatch, [error])
    with pytest.raises(RuntimeError, match='Required checks could not be read') as raised:
        runtime.merged_sha(sha, wait=True)
    assert text in str(raised.value) and 'Nothing was deployed' in str(raised.value)

    # Hitting the limit part-way through a wait is the same refusal, not a traceback from urllib.
    pending = [dict(c, status='in_progress', conclusion=None) for c in _passing_checks()]
    error = p.urllib.error.HTTPError('https://api.github.com/x', code, 'no', {}, None)
    sha, _, _ = _gate_without_gh(runtime, monkeypatch, [pending, error])
    with pytest.raises(RuntimeError, match='Required checks could not be read'):
        runtime.merged_sha(sha, wait=True)


def test_an_unreachable_github_is_a_refusal_too(runtime, monkeypatch):
    sha, _, _ = _gate_without_gh(runtime, monkeypatch, [p.urllib.error.URLError('timed out')])
    with pytest.raises(RuntimeError, match='could not be read.*timed out'):
        runtime.merged_sha(sha)


def test_forecastbench_status_uses_round_env_without_operation_lock(runtime, capfd):
    active = release(runtime, 'active')
    p.link(active, runtime.current)
    conf = runtime.home / '.config/fri-forecaster/round.env'
    conf.parent.mkdir(parents=True)
    conf.write_text('ROUNDS_DIR="$HOME/saved rounds"\nPY=/bin/echo\n')
    rounds = runtime.home / 'saved rounds'
    for name in ['2030-01-01', '2030-01-15', '2030-02-01-rehearsal']:
        (rounds / name).mkdir(parents=True)
    with runtime.lock():
        runtime.forecastbench_status(history=True)
    assert f'{rounds}/2030-01-15 --history' in capfd.readouterr().out
    runtime.forecastbench_status('2030-01-01', require_uploaded=True)
    assert f'{rounds}/2030-01-01 --require-uploaded' in capfd.readouterr().out


def test_upstream_eci_check_is_retired_from_the_schedule():
    shipped = json.loads((Path(__file__).parents[1] / 'jobs.json').read_text())
    p.validate_jobs(shipped)
    assert not [job for job in shipped if 'eci' in job['id'] or job['kind'] == 'eci-upstream']
    with pytest.raises(ValueError, match='Unknown job kind'):
        p.validate_jobs([{'id': 'eci-upstream', 'kind': 'eci-upstream', 'daily_utc': '11:30'}])


def test_eeai_weekly_schedule_in_shipped_jobs():
    shipped = json.loads((Path(__file__).parents[1] / 'jobs.json').read_text())
    p.validate_jobs(shipped)
    eeai_jobs = [job for job in shipped if job.get('dashboard') == 'eeai']
    weekly = [job for job in eeai_jobs if job['id'] == 'eeai-weekly']
    assert weekly == [{'id': 'eeai-weekly', 'dashboard': 'eeai', 'kind': 'forecast', 'weekly_utc': 'Thu 16:00'}]
    assert p.lane_for(weekly[0]) == 'forecast'
    week_start = datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc)
    week_end = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
    occurrences = list(p.scheduled_between(shipped, week_start, week_end))
    # Every scheduled slot across the week has a distinct UTC minute, and Thu EEAI forecast follows Thu FRED refresh.
    times = [at for _, _, at in occurrences]
    assert len(times) == len(set(times))
    thu_refresh = [at for _, job, at in occurrences if job['id'] == 'eeai-economic-data' and at.weekday() == 3]
    thu_forecast = [at for _, job, at in occurrences if job['id'] == 'eeai-weekly']
    assert thu_refresh == [datetime(2026, 12, 24, 15, 15, tzinfo=timezone.utc)]
    assert thu_forecast == [datetime(2026, 12, 24, 16, 0, tzinfo=timezone.utc)]


def test_eeai_weekly_forecast_publishes_v02_run_directory(tmp_path, monkeypatch):
    runtime = p.Runtime({"dashboard": "eeai", "root": str(tmp_path), "path": "/usr/bin", "socket": str(tmp_path / "eeai.sock")})
    active = release(runtime, "active")
    p.link(active, runtime.current)
    seen = {}

    def scripted(argv, **kw):
        if "fri_forecaster.panel_refresh" in argv:
            seen["refresh"] = argv
            return
        if "run" in argv:
            seen["run_argv"] = argv
            seen["run_env"] = kw["env"]
            run_dir = Path(argv[argv.index("--out") + 1]) / "2026-12-24T1600Z-direct"
            run_dir.mkdir(parents=True)
            (run_dir / "answers.jsonl").write_text('{"run_id": "2026-12-24T1600Z-direct"}\n')
        else:
            seen["build_argv"] = argv
            runs_dir = Path(argv[argv.index("--runs") + 1])
            assert (runs_dir / "2026-12-24T1600Z-direct" / "answers.jsonl").is_file()
            site = Path(argv[argv.index("--site") + 1])
            (site / "index.html").write_bytes(dashboard("eeai v0.2", 42, "EEAI"))
            (site / "eeai-data.zip").write_bytes(b"zip-bytes")

    monkeypatch.setattr(p, "run", scripted)
    job = {"id": "eeai-weekly", "dashboard": "eeai", "kind": "forecast", "weekly_utc": "Thu 16:00"}
    assert runtime.execute_job("eeai-weekly-20261224", job)
    assert seen["refresh"] == [active / "code/.venv/bin/python", "-m", "fri_forecaster.panel_refresh"]
    assert seen["run_argv"][seen["run_argv"].index("-m") + 1:seen["run_argv"].index("-m") + 4] == ["eeai", "run", "--out"]
    assert "--inline" not in seen["run_argv"] and "--workspace" not in seen["run_argv"]
    assert seen["run_env"]["DASHBOARD_SCHEDULED_FORECAST"] == "1"
    assert seen["run_env"]["FRI_PANEL_REFRESHED"] == "1"
    assert seen["run_env"]["EEAI_RESULTS"] == str(runtime.state / "economic-data")
    assert (runtime.state / "results/2026-12-24T1600Z-direct/answers.jsonl").is_file()
    assert (active / "site").resolve() == runtime.root / "sites/job-eeai-weekly-20261224"
    receipt = json.loads((runtime.root / "runs/eeai-weekly-20261224.json").read_text())
    assert receipt["status"] == "succeeded"
    assert receipt["job"] == "eeai-weekly"


def test_eeai_composed_schedule_in_shipped_jobs():
    shipped = json.loads((Path(__file__).parents[1] / 'jobs.json').read_text())
    p.validate_jobs(shipped)
    eeai_jobs = [job for job in shipped if job.get('dashboard') == 'eeai']
    composed = [job for job in eeai_jobs if job['id'] == 'eeai-composed-weekly']
    assert composed == [{
        'id': 'eeai-composed-weekly',
        'dashboard': 'eeai',
        'kind': 'forecast',
        'instrument': 'composed',
        'weekly_utc': 'Fri 16:00',
    }]
    assert p.lane_for(composed[0]) == 'forecast'
    week_start = datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc)
    week_end = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
    occurrences = list(p.scheduled_between(shipped, week_start, week_end))
    times = [at for _, _, at in occurrences]
    assert len(times) == len(set(times))
    fri_composed = [at for _, job, at in occurrences if job['id'] == 'eeai-composed-weekly']
    fri_refresh = [at for _, job, at in occurrences if job['id'] == 'eeai-economic-data' and at.weekday() == 4]
    fri_airo = [at for _, job, at in occurrences if job['id'] == 'airo' and at.weekday() == 4]
    fri_rsi = [at for _, job, at in occurrences if job['id'] == 'rsi-weekly']
    assert fri_rsi == [datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)]
    assert fri_airo == [datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)]
    assert fri_refresh == [datetime(2026, 12, 25, 15, 15, tzinfo=timezone.utc)]
    assert fri_composed == [datetime(2026, 12, 25, 16, 0, tzinfo=timezone.utc)]
    with pytest.raises(ValueError, match="Unknown forecast instrument"):
        p.validate_jobs([{'id': 'bad-inst', 'dashboard': 'eeai', 'kind': 'forecast',
                          'instrument': 'nonexistent', 'weekly_utc': 'Fri 16:00'}])
    with pytest.raises(ValueError, match="instrument applies only to forecast jobs"):
        p.validate_jobs([{'id': 'bad-kind', 'dashboard': 'eeai', 'kind': 'refresh',
                          'instrument': 'composed', 'daily_utc': '15:15'}])


def test_eeai_build_release_installs_composed_extra(tmp_path, monkeypatch):
    runtime = p.Runtime({"dashboard": "eeai", "root": str(tmp_path), "path": "/usr/bin", "socket": str(tmp_path / "eeai.sock")})
    old = release(runtime, "20261225T000000-" + "a" * 12)
    (old / "site").mkdir()
    (old / "site/index.html").write_bytes(dashboard("old eeai", 1, "EEAI"))
    (old / "site/eeai-data.zip").write_bytes(b"zip")
    p.write_json(old / "site/release.json", {"dashboard": "eeai", "commit": "a" * 40})
    p.link(old, runtime.current)

    name = "20261226T000000-" + "b" * 12
    cand = runtime.root / "releases" / name
    code = cand / "code"
    (code / "packages/ops").mkdir(parents=True)
    (code / p.JOBS).write_text("[]")

    pip_calls = []

    def fake_run(argv, **kw):
        if len(argv) >= 2 and str(argv[0]).endswith("/pip") and argv[1] == "install":
            pip_calls.append([str(x) for x in argv])

    monkeypatch.setattr(p, "run", fake_run)
    monkeypatch.setattr(p, "output", lambda *a, **kw: "numpy==2.0.0\n")
    monkeypatch.setattr(runtime, "prepare_release", lambda *a, **kw: {})
    runtime.build_release(name, "b" * 40)
    assert len(pip_calls) == 1
    assert any(arg.endswith("/dashboards/eeai[composed]") for arg in pip_calls[0])


def test_eeai_composed_forecast_runs_simulate_and_publishes(tmp_path, monkeypatch):
    runtime = p.Runtime({"dashboard": "eeai", "root": str(tmp_path), "path": "/usr/bin", "socket": str(tmp_path / "eeai.sock")})
    active = release(runtime, "active")
    p.link(active, runtime.current)
    order = []
    seen = {}

    def scripted(argv, **kw):
        sargv = [str(x) for x in argv]
        if "fri_forecaster.panel_refresh" in sargv:
            order.append("panel_refresh")
            return
        if "run" in sargv:
            order.append("run")
            seen["run_argv"] = sargv
            seen["run_env"] = kw["env"]
            run_dir = Path(sargv[sargv.index("--out") + 1]) / "2026-12-25T1600Z-composed"
            run_dir.mkdir(parents=True)
            (run_dir / "answers.jsonl").write_text('{"run_id": "2026-12-25T1600Z-composed"}\n')
        elif "simulate" in sargv:
            order.append("simulate")
            seen["sim_argv"] = sargv
            seen["sim_env"] = kw["env"]
            run_id = sargv[sargv.index("simulate") + 1]
            runs_dir = Path(sargv[sargv.index("--runs") + 1])
            assert (runs_dir / run_id / "answers.jsonl").is_file()
            (runs_dir / run_id / "simulation.json").write_text('{"systems": ["M1"]}\n')
        else:
            order.append("build")
            runs_dir = Path(sargv[sargv.index("--runs") + 1])
            assert (runs_dir / "2026-12-25T1600Z-composed" / "answers.jsonl").is_file()
            assert (runs_dir / "2026-12-25T1600Z-composed" / "simulation.json").is_file()
            site = Path(sargv[sargv.index("--site") + 1])
            (site / "index.html").write_bytes(dashboard("eeai composed", 42, "EEAI"))
            (site / "eeai-data.zip").write_bytes(b"zip-bytes")

    monkeypatch.setattr(p, "run", scripted)
    job = {"id": "eeai-composed-weekly", "dashboard": "eeai", "kind": "forecast",
           "instrument": "composed", "weekly_utc": "Fri 16:00"}
    assert runtime.execute_job("eeai-composed-weekly-20261225", job)
    assert order == ["panel_refresh", "run", "simulate", "build"]
    idx = seen["run_argv"].index("-m")
    assert seen["run_argv"][idx + 1:idx + 6] == ["eeai", "run", "--instrument", "composed", "--out"]
    sidx = seen["sim_argv"].index("-m")
    assert seen["sim_argv"][sidx + 1:sidx + 5] == ["eeai", "simulate", "2026-12-25T1600Z-composed", "--runs"]
    assert seen["run_env"]["EEAI_COMPOSED_BASELINES"] == str(runtime.state / "composed" / "baselines.csv")
    assert seen["run_env"]["EEAI_PI_DIR"] == str(runtime.state / "workspaces")
    assert seen["sim_env"]["EEAI_COMPOSED_BASELINES"] == str(runtime.state / "composed" / "baselines.csv")
    assert (runtime.state / "results/2026-12-25T1600Z-composed/answers.jsonl").is_file()
    assert (runtime.state / "results/2026-12-25T1600Z-composed/simulation.json").is_file()
    assert (active / "site").resolve() == runtime.root / "sites/job-eeai-composed-weekly-20261225"
    receipt = json.loads((runtime.root / "runs/eeai-composed-weekly-20261225.json").read_text())
    assert receipt["status"] == "succeeded"
    assert receipt["instrument"] == "composed"


def test_eeai_composed_failure_leaves_live_page_and_supports_resume(tmp_path, monkeypatch):
    runtime = p.Runtime({"dashboard": "eeai", "root": str(tmp_path), "path": "/usr/bin", "socket": str(tmp_path / "eeai.sock")})
    active = release(runtime, "active")
    prior_site = (active / "site").resolve()
    p.link(active, runtime.current)
    monkeypatch.setattr(runtime, "alert", lambda *a, **kw: None)

    run_calls = []
    other_calls = []

    def fail_incomplete(argv, **kw):
        sargv = [str(x) for x in argv]
        if "fri_forecaster.panel_refresh" in sargv:
            return
        if "run" in sargv:
            run_calls.append(sargv)
            run_dir = Path(sargv[sargv.index("--out") + 1]) / "2026-12-26T1600Z-composed"
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "answers.jsonl").write_text('{"run_id": "2026-12-26T1600Z-composed", "key": "m1"}\n')
            raise p.subprocess.CalledProcessError(1, sargv)
        other_calls.append(sargv)

    monkeypatch.setattr(p, "run", fail_incomplete)
    job = {"id": "eeai-composed-weekly", "dashboard": "eeai", "kind": "forecast", "instrument": "composed"}
    with pytest.raises(p.subprocess.CalledProcessError):
        runtime.execute_job("eeai-composed-attempt1", job)

    # Live site is untouched; partial answers stay private in state/attempts/.
    assert (active / "site").resolve() == prior_site
    assert not other_calls
    assert not (runtime.state / "results/2026-12-26T1600Z-composed").exists()
    partial = runtime.state / "attempts/eeai-composed-attempt1/2026-12-26T1600Z-composed/answers.jsonl"
    assert partial.is_file()
    r1 = json.loads((runtime.root / "runs/eeai-composed-attempt1.json").read_text())
    assert r1["status"] == "failed" and r1["stage"] == "run FAILED" and r1["instrument"] == "composed"

    # Resume runs with --resume against the saved attempt dir so finished models are not paid for twice.
    resumed_calls = []

    def complete_on_resume(argv, **kw):
        sargv = [str(x) for x in argv]
        if "fri_forecaster.panel_refresh" in sargv:
            return
        resumed_calls.append(sargv)
        if "run" in sargv:
            out_dir = Path(sargv[sargv.index("--out") + 1])
            rid = sargv[sargv.index("--resume") + 1]
            assert out_dir == runtime.state / "attempts/eeai-composed-attempt1"
            assert rid == "2026-12-26T1600Z-composed"
            with (out_dir / rid / "answers.jsonl").open("a") as f:
                f.write('{"run_id": "2026-12-26T1600Z-composed", "key": "m2"}\n')
        elif "simulate" in sargv:
            rid = sargv[sargv.index("simulate") + 1]
            runs_dir = Path(sargv[sargv.index("--runs") + 1])
            (runs_dir / rid / "simulation.json").write_text('{"systems": ["M1", "M2"]}\n')
        else:
            site = Path(sargv[sargv.index("--site") + 1])
            (site / "index.html").write_bytes(dashboard("eeai resumed", 99, "EEAI"))
            (site / "eeai-data.zip").write_bytes(b"zip-resumed")

    monkeypatch.setattr(p, "run", complete_on_resume)
    assert runtime.execute_job("eeai-composed-resume1", job, resume="eeai-composed-attempt1")
    assert len(resumed_calls) == 3
    assert (active / "site").resolve() == runtime.root / "sites/job-eeai-composed-resume1"
    final_answers = runtime.state / "results/2026-12-26T1600Z-composed/answers.jsonl"
    assert final_answers.is_file() and len(final_answers.read_text().splitlines()) == 2
    assert (runtime.state / "results/2026-12-26T1600Z-composed/simulation.json").is_file()
    r2 = json.loads((runtime.root / "runs/eeai-composed-resume1.json").read_text())
    assert r2["status"] == "succeeded" and r2["resume_of"] == "eeai-composed-attempt1"

    # Cannot resume a succeeded attempt (no receipt written, no model calls).
    with pytest.raises(ValueError, match="Cannot resume"):
        runtime.execute_job("eeai-composed-resume2", job, resume="eeai-composed-resume1")
    assert not (runtime.root / "runs/eeai-composed-resume2.json").exists()


def test_eeai_composed_simulate_failure_leaves_live_page_and_preserves_answers(tmp_path, monkeypatch):
    runtime = p.Runtime({"dashboard": "eeai", "root": str(tmp_path), "path": "/usr/bin", "socket": str(tmp_path / "eeai.sock")})
    active = release(runtime, "active")
    prior_site = (active / "site").resolve()
    p.link(active, runtime.current)
    monkeypatch.setattr(runtime, "alert", lambda *a, **kw: None)

    def fail_simulate(argv, **kw):
        sargv = [str(x) for x in argv]
        if "fri_forecaster.panel_refresh" in sargv:
            return
        if "run" in sargv:
            run_dir = Path(sargv[sargv.index("--out") + 1]) / "2026-12-26T1600Z-composed"
            run_dir.mkdir(parents=True)
            (run_dir / "answers.jsonl").write_text('{"run_id": "2026-12-26T1600Z-composed"}\n')
            return
        if "simulate" in sargv:
            raise p.subprocess.CalledProcessError(1, sargv)
        raise AssertionError("build should not run after simulate failure")

    monkeypatch.setattr(p, "run", fail_simulate)
    job = {"id": "eeai-composed-weekly", "dashboard": "eeai", "kind": "forecast", "instrument": "composed"}
    with pytest.raises(p.subprocess.CalledProcessError):
        runtime.execute_job("eeai-composed-simfail", job)
    assert (active / "site").resolve() == prior_site
    assert (runtime.state / "attempts/eeai-composed-simfail/2026-12-26T1600Z-composed/answers.jsonl").is_file()
    assert not (runtime.state / "results/2026-12-26T1600Z-composed").exists()
    receipt = json.loads((runtime.root / "runs/eeai-composed-simfail.json").read_text())
    assert receipt["status"] == "failed" and receipt["stage"] == "publish FAILED"


def test_run_dashboard_cli_accepts_instrument_and_resume(tmp_path, monkeypatch):
    cfg = tmp_path / "eeai.json"
    cfg.write_text(json.dumps({
        "dashboard": "eeai", "root": str(tmp_path / "rt"), "path": "/usr/bin",
        "socket": str(tmp_path / "eeai.sock"),
    }))
    seen = {}

    def fake_execute(self, key, job, scheduled_minute=None, *, retry=None, resume=None, **kw):
        seen.update(key=key, job=job, resume=resume)
        p.write_json(self.root / "runs" / f"{key}.json", {"key": key, "status": "succeeded"})
        return True

    monkeypatch.setattr(p.Runtime, "execute_job", fake_execute)
    monkeypatch.setattr(p.sys, "argv", [
        "production.py", "--config", str(cfg), "run-dashboard",
        "--run-id", "eeai-composed-r1", "--instrument", "composed", "--resume", "eeai-composed-first",
    ])
    p.main()
    assert seen == {
        "key": "eeai-composed-r1",
        "job": {"id": "eeai", "kind": "forecast", "instrument": "composed"},
        "resume": "eeai-composed-first",
    }

    monkeypatch.setattr(p.sys, "argv", [
        "production.py", "--config", str(cfg), "run-dashboard",
        "--run-id", "eeai-bad", "--instrument", "bogus",
    ])
    with pytest.raises(SystemExit):
        p.main()

    monkeypatch.setattr(p.sys, "argv", [
        "production.py", "--config", str(cfg), "status", "--instrument", "composed",
    ])
    with pytest.raises(SystemExit):
        p.main()


def test_eci_refresh_cache_survives_data_deployment(runtime, monkeypatch):
    published_release(runtime)
    runtime.state.joinpath('data').mkdir(parents=True)
    p.write_json(runtime.state / 'data/eci_trend_current.json', {'vintage': 'old'})
    def publication(site):
        (site / 'index.html').write_bytes(dashboard('new', 20))
        for name in p.DATA_FILES:
            (site / name).write_text('new')
    fake_install(runtime, monkeypatch, publication)
    original = runtime.build_data
    def build(code, site, env, **kw):
        original(code, site, env, **kw)
        p.write_json(code / p.AIRO / 'data/eci_trend_current.json', {'vintage': 'new'})
        p.write_json(code / p.AIRO / 'data/eci_trend_status.json', {'problems': []})
    monkeypatch.setattr(runtime, 'build_data', build)
    runtime.deploy(publish_data=True)
    assert json.loads((runtime.state / 'data/eci_trend_current.json').read_text()) == {'vintage': 'new'}


def tree(root):
    return sorted((str(path.relative_to(root)), path.stat().st_mtime_ns) for path in root.rglob('*')
                  if 'pins' not in path.parts)


@pytest.mark.parametrize('dry_run', [False, True])
def test_probe_runs_the_panel_check_in_the_live_release_without_locks_receipts_or_writes(runtime, monkeypatch, dry_run):
    live = release(runtime, 'live')
    runtime.current.symlink_to(live)
    before, seen = tree(runtime.root), {}

    def check(argv, **kw):
        seen.update(argv=argv, **kw)
        return subprocess.CompletedProcess(argv, 0)
    monkeypatch.setattr(p.subprocess, 'run', check)
    # Another process holds every lock a forecast or deploy takes; the probe must not wait for any.
    script = ('import fcntl, sys, time\nfor name in sys.argv[1:]:\n    fcntl.flock(open(name, "a"), fcntl.LOCK_EX)\n'
              'print("held", flush=True)\ntime.sleep(60)\n')
    holder = subprocess.Popen([sys.executable, '-c', script, str(runtime.root / 'operation.lock'),
                               str(runtime.queue_authority() / 'worker-forecast.lock'), str(runtime.root / 'deploy.lock')],
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline() == 'held\n'
        before = tree(runtime.root)
        assert runtime.probe_panel(dry_run) is True
    finally:
        holder.kill()
        holder.wait()
    code = live / 'code'
    assert seen['argv'] == [str(code / '.venv/bin/python'), '-m', 'fri_forecaster.autoreg', '--check', *(['--dry-run'] if dry_run else [])]
    assert seen['cwd'] == code and seen['env']['FORECASTER_ENV_FILE'] == str(runtime.home / '.config/fri-forecaster/env')
    assert len(seen['pass_fds']) == 1 and not runtime.pinned(live)   # pinned while it ran, released after
    assert 'stdout' not in seen and 'check' not in seen              # the JSON line goes straight to the caller
    assert tree(runtime.root) == before and not list((runtime.root / 'runs').iterdir())


def test_probe_reports_an_unseatable_panel_by_exit_status_and_never_pages(runtime, monkeypatch):
    runtime.current.symlink_to(release(runtime, 'live'))
    monkeypatch.setattr(p.subprocess, 'run', lambda argv, **kw: subprocess.CompletedProcess(argv, 1))
    monkeypatch.setattr(runtime, 'alert', lambda *a, **kw: pytest.fail('a probe must not page'))
    assert runtime.probe_panel() is False


def test_probe_from_another_dashboard_runs_shared_autoreg_against_shared_eci_dir(runtime, tmp_path, monkeypatch):
    live = release(runtime, 'live')
    runtime.current.symlink_to(live)
    config = tmp_path / 'airo.json'
    p.write_json(config, runtime.config)
    rsi = p.Runtime({'root': str(tmp_path / 'rsi'), 'path': '/usr/bin:/bin', 'socket': str(tmp_path / 'rsi.sock'),
                     'dashboard': 'rsi', 'panel_runtime_config': str(config)})
    rsi_live = release(rsi, 'rsi-live')
    rsi.current.symlink_to(rsi_live)
    seen = {}
    monkeypatch.setattr(p.subprocess, 'run', lambda argv, **kw: seen.update(argv=argv, **kw) or subprocess.CompletedProcess(argv, 0))
    assert rsi.probe_panel() is True
    assert seen['argv'] == [str(rsi_live / 'code/.venv/bin/python'), '-m', 'fri_forecaster.autoreg', '--check']
    assert seen['cwd'] == rsi_live / 'code'
    assert seen['env']['HOME'] == str(runtime.home)
    assert seen['env']['FORECASTER_ECI_DIR'] == str(runtime.state / 'data')


def test_probe_is_a_launcher_command_and_dry_run_belongs_to_it_alone(runtime, monkeypatch, tmp_path, capsys):
    config = tmp_path / 'runtime.json'
    p.write_json(config, runtime.config)
    calls = []
    monkeypatch.setattr(p.Runtime, 'probe_panel', lambda self, dry_run=False: calls.append(dry_run) or not dry_run)
    for argv, code in ((['probe'], 0), (['probe', '--dry-run'], 1)):
        monkeypatch.setattr(sys, 'argv', ['production.py', '--config', str(config), *argv])
        with pytest.raises(SystemExit) as stop:
            p.main()
        assert stop.value.code == code
    assert calls == [False, True]
    monkeypatch.setattr(sys, 'argv', ['production.py', '--config', str(config), 'status', '--dry-run'])
    with pytest.raises(SystemExit) as stop:
        p.main()
    assert stop.value.code == 2 and '--dry-run applies to probe' in capsys.readouterr().err


def test_r2_publish_is_safe_noop_until_configured(runtime, tmp_path, monkeypatch):
    for key in ('R2_ENV_FILE', 'R2_ACCOUNT_ID', 'R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY',
                'R2_VERIFY_URL', 'R2_VERIFY_URL_AIRO', 'R2_VERIFY_ANON_REJECTED'):
        monkeypatch.delenv(key, raising=False)
    site = tmp_path / 'site'
    site.mkdir()
    calls = []
    monkeypatch.setattr(p, 'run', lambda argv, **kw: calls.append((argv, kw)))
    assert runtime.r2_publish_command() is None
    assert runtime.has_public_publisher() is False
    runtime.publish_public(site)
    assert calls == []


def test_r2_publish_config_invokes_publish_r2_and_supports_dual_publish(runtime, tmp_path, monkeypatch):
    for key in ('R2_ENV_FILE', 'R2_ACCOUNT_ID', 'R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY'):
        monkeypatch.delenv(key, raising=False)
    env_file = tmp_path / 'r2-public.env'
    env_file.write_text('R2_ACCOUNT_ID=a\nR2_ACCESS_KEY_ID=k\nR2_SECRET_ACCESS_KEY=s\n')
    site = tmp_path / 'site'
    site.mkdir()
    runtime.config['r2_publish'] = {
        'env_file': str(env_file),
        'verify_url': 'https://airo.forecastingresearch.org',
        'verify_anon_rejected': False,
        'bucket': 'fri-sites',
        'keep_releases': 7,
    }
    runtime.config['public_publisher'] = ['/usr/bin/echo', 'legacy']
    calls = []
    monkeypatch.setattr(p, 'run', lambda argv, **kw: calls.append((argv, kw)))
    assert runtime.has_public_publisher() is True
    runtime.publish_public(site, quiet=True)
    assert len(calls) == 2
    r2_argv, r2_kw = calls[0]
    assert r2_argv == [
        sys.executable,
        str(Path(p.__file__).resolve().parent / 'publish_r2.py'),
        'publish', '--dashboard', 'airo',
        '--env-file', str(env_file),
        '--bucket', 'fri-sites',
        '--verify-url', 'https://airo.forecastingresearch.org',
        '--keep-releases', '7',
        site.resolve(),
    ]
    assert r2_kw['timeout'] == 900
    assert r2_kw['stdout'] == subprocess.DEVNULL and r2_kw['stderr'] == subprocess.DEVNULL
    assert calls[1][0] == ['/usr/bin/echo', 'legacy', site.resolve()]


def test_r2_publish_from_env_vars_and_explicit_disable(runtime, tmp_path, monkeypatch):
    for key in ('R2_ENV_FILE', 'R2_ACCOUNT_ID', 'R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY',
                'R2_VERIFY_URL', 'R2_VERIFY_URL_AIRO', 'R2_VERIFY_ANON_REJECTED'):
        monkeypatch.delenv(key, raising=False)
    site = tmp_path / 'site'
    site.mkdir()
    monkeypatch.setenv('R2_ACCOUNT_ID', 'acct')
    monkeypatch.setenv('R2_ACCESS_KEY_ID', 'key')
    monkeypatch.setenv('R2_SECRET_ACCESS_KEY', 'secret')
    monkeypatch.setenv('R2_VERIFY_URL_AIRO', 'https://fri-airo.example.workers.dev')
    monkeypatch.setenv('R2_VERIFY_ANON_REJECTED', 'true')
    calls = []
    monkeypatch.setattr(p, 'run', lambda argv, **kw: calls.append(argv))
    runtime.publish_public(site)
    assert calls == [[
        sys.executable,
        str(Path(p.__file__).resolve().parent / 'publish_r2.py'),
        'publish', '--dashboard', 'airo',
        '--verify-url', 'https://fri-airo.example.workers.dev',
        '--verify-anon-rejected',
        site.resolve(),
    ]]

    # Explicit disable overrides process environment variables.
    calls.clear()
    runtime.config['r2_publish'] = False
    assert runtime.r2_publish_command() is None
    runtime.publish_public(site)
    assert calls == []
    runtime.config['r2_publish'] = {'enabled': False}
    assert runtime.r2_publish_command() is None


def test_r2_publish_fails_closed_on_invalid_or_incomplete_configuration(runtime, tmp_path, monkeypatch):
    for key in ('R2_ENV_FILE', 'R2_ACCOUNT_ID', 'R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY'):
        monkeypatch.delenv(key, raising=False)
    site = tmp_path / 'site'
    site.mkdir()

    # Partial env vars fail loudly instead of silently skipping.
    monkeypatch.setenv('R2_ACCOUNT_ID', 'acct')
    with pytest.raises(ValueError, match='Incomplete R2 credentials'):
        runtime.publish_public(site)
    monkeypatch.delenv('R2_ACCOUNT_ID')

    # Nonexistent R2_ENV_FILE fails loudly.
    monkeypatch.setenv('R2_ENV_FILE', str(tmp_path / 'missing.env'))
    with pytest.raises(ValueError, match='R2_ENV_FILE not found'):
        runtime.publish_public(site)
    monkeypatch.delenv('R2_ENV_FILE')

    # Invalid runtime.json r2_publish values fail loudly.
    for bad, pattern in (
        ('yes', 'object or false'),
        ({'envfile': '/tmp/x'}, 'Unknown r2_publish keys'),
        ({'enabled': 'true'}, 'enabled must be a boolean'),
        ({'env_file': str(tmp_path / 'missing.env')}, 'env_file not found'),
        ({'keep_releases': -1}, 'keep_releases'),
        ({'keep_releases': True}, 'keep_releases'),
        ({'verify_anon_rejected': 'false'}, 'verify_anon_rejected'),
        ({}, 'requires env_file'),
    ):
        runtime.config['r2_publish'] = bad
        with pytest.raises(ValueError, match=pattern):
            runtime.r2_publish_command()


def test_activate_rollback_and_republish_invoke_r2_publish(runtime, tmp_path, monkeypatch):
    env_file = tmp_path / 'r2.env'
    env_file.write_text('R2_ACCOUNT_ID=a\nR2_ACCESS_KEY_ID=k\nR2_SECRET_ACCESS_KEY=s\n')
    runtime.config['r2_publish'] = {'env_file': str(env_file)}
    old = release(runtime, '20261101T000000-' + 'a' * 12)
    new = release(runtime, '20261102T000000-' + 'b' * 12)
    for rel in (old, new):
        (rel / 'site').mkdir()
        (rel / 'site/index.html').write_text('<h1>ok</h1>')
        p.write_json(rel / 'site/release.json', {
            'dashboard': 'airo', 'release': rel.name,
            'data_snapshot': {'sha256': '0' * 64},
        })
    published = []
    monkeypatch.setattr(runtime, 'probe', lambda rel: None)
    monkeypatch.setattr(runtime, 'verify_site', lambda site: None)
    monkeypatch.setattr(p, 'data_snapshot', lambda *args: {'sha256': '0' * 64})
    monkeypatch.setattr(p, 'run', lambda argv, **kw: published.append(argv))

    runtime.activate(old)
    runtime.activate(new)
    runtime.rollback()
    runtime.republish()
    site_publishes = [argv for argv in published if argv[2] == 'publish']
    stats_publishes = [argv for argv in published if argv[2] == 'publish-stats']
    assert [argv[-1] for argv in site_publishes] == [
        (old / 'site').resolve(),
        (new / 'site').resolve(),
        (old / 'site').resolve(),
        (old / 'site').resolve(),
    ]
    assert all(Path(argv[1]).name == 'publish_r2.py' and argv[2:5] == ['publish', '--dashboard', 'airo'] for argv in site_publishes)
    assert len(stats_publishes) == 4
    assert all(Path(argv[1]).name == 'publish_r2.py' and argv[2:5] == ['publish-stats', '--dashboard', 'airo'] for argv in stats_publishes)


def test_eeai_verified_refresh_accepts_r2_publish_without_legacy_public_publisher(tmp_path, monkeypatch):
    env_file = tmp_path / 'r2-private.env'
    env_file.write_text('R2_ACCOUNT_ID=a\nR2_ACCESS_KEY_ID=k\nR2_SECRET_ACCESS_KEY=s\n')
    rt = p.Runtime({
        'dashboard': 'eeai', 'root': str(tmp_path / 'eeai'), 'path': '/usr/bin', 'socket': str(tmp_path / 'eeai.sock'),
        'public_url': 'https://eeai.forecastingresearch.org',
        'r2_publish': {'env_file': str(env_file), 'verify_url': 'https://eeai.forecastingresearch.org'},
    })
    rel = rt.root / 'releases/20261101T000000-aaaaaaaaaaaa'
    old_site = rt.root / 'sites/old'
    new_site = rt.root / 'sites/new'
    rel.mkdir(parents=True)
    for s in (old_site, new_site):
        s.mkdir(parents=True)
        (s / 'index.html').write_text('<h1>eeai</h1>')
    meta = {'dashboard': 'eeai', 'release': rel.name, 'commit': 'a' * 40, 'frontend_commit': 'a' * 40,
            'data_snapshot': {'sha256': '1' * 64}}
    p.write_json(old_site / 'release.json', meta)
    p.link(old_site, rel / 'site')
    p.link(Path('site/release.json'), rel / 'release.json')
    p.link(rel, rt.current)

    calls = []
    monkeypatch.setattr(rt, 'verify_site', lambda site: None)
    monkeypatch.setattr(p, 'data_snapshot', lambda site, *_: {'sha256': '1' * 64 if site == old_site else '2' * 64})
    monkeypatch.setattr(p, 'run', lambda argv, **kw: calls.append(argv))
    monkeypatch.setattr(p.eeai_operator, 'check_public', lambda *a, **kw: {'url': 'https://eeai.forecastingresearch.org/', 'source': 'public_verifier', 'result': 'verified'})

    receipt = {}
    stages = []
    rt.publish_economic_site(rel, new_site, receipt, stages.append)
    assert len(calls) == 1
    assert Path(calls[0][1]).name == 'publish_r2.py'
    assert calls[0][2:8] == ['publish', '--dashboard', 'eeai', '--env-file', str(env_file), '--verify-url']
    assert calls[0][-1] == new_site.resolve()
    assert (rel / 'site').resolve() == new_site.resolve()


def test_scheduled_forecast_job_publishes_to_r2_when_configured(tmp_path, monkeypatch):
    env_file = tmp_path / 'r2-public.env'
    env_file.write_text('R2_ACCOUNT_ID=a\nR2_ACCESS_KEY_ID=k\nR2_SECRET_ACCESS_KEY=s\n')
    rt = p.Runtime({
        'dashboard': 'rsi', 'root': str(tmp_path / 'rsi'), 'path': '/usr/bin', 'socket': str(tmp_path / 'rsi.sock'),
        'min_free_bytes': 0,
        'r2_publish': {'env_file': str(env_file), 'verify_url': 'https://rsi.forecastingresearch.org'},
    })
    active = release(rt, '20261101T000000-' + 'a' * 12)
    prior_site = rt.root / 'sites/prior'
    prior_site.mkdir(parents=True)
    p.write_json(prior_site / 'release.json', {'dashboard': 'rsi', 'release': active.name, 'commit': 'a' * 40})
    p.link(prior_site, active / 'site')
    p.write_json(active / 'release.json', {'dashboard': 'rsi', 'release': active.name, 'commit': 'a' * 40})
    p.link(active, rt.current)

    r2_calls = []

    def scripted(argv, **kw):
        if len(argv) > 1 and Path(argv[1]).name == 'publish_r2.py':
            r2_calls.append(argv)
            return
        out = rt.state / 'attempts/rsi-sched-r2'
        (out / '2026-11-01').mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(p, 'run', scripted)
    monkeypatch.setattr(rt, 'build_data', lambda code, site, env, **kw: (site / 'index.html').write_text('<h1>rsi</h1>'))
    monkeypatch.setattr(rt, 'verify_site', lambda site: None)
    monkeypatch.setattr(p, 'data_snapshot', lambda *args: {'sha256': '3' * 64})
    assert rt.execute_job('rsi-sched-r2', {'id': 'rsi-weekly', 'kind': 'forecast'})
    site_calls = [c for c in r2_calls if c[2] == 'publish']
    stats_calls = [c for c in r2_calls if c[2] == 'publish-stats']
    assert len(site_calls) == 1
    assert site_calls[0] == [
        sys.executable,
        str(Path(p.__file__).resolve().parent / 'publish_r2.py'),
        'publish', '--dashboard', 'rsi',
        '--env-file', str(env_file),
        '--verify-url', 'https://rsi.forecastingresearch.org',
        (rt.root / 'sites/job-rsi-sched-r2').resolve(),
    ]
    assert len(stats_calls) == 1
    assert stats_calls[0][:7] == [
        sys.executable,
        str(Path(p.__file__).resolve().parent / 'publish_r2.py'),
        'publish-stats', '--dashboard', 'rsi',
        '--env-file', str(env_file),
    ]
    assert (active / 'site').resolve() == (rt.root / 'sites/job-rsi-sched-r2').resolve()


def test_status_reads_configured_file_alerts_and_filters_recovered_retries(runtime, capsys, monkeypatch):
    monkeypatch.delenv('FRI_ALERTS_FILE', raising=False)
    now = datetime.now(timezone.utc)
    recent = (now - p.timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
    earlier = (now - p.timedelta(hours=2)).strftime('%Y-%m-%dT%H:%M:%SZ')
    stale = (now - p.timedelta(days=10)).strftime('%Y-%m-%dT%H:%M:%SZ')

    alerts_log = runtime.root / 'custom-alerts.jsonl'
    p.write_json(runtime.home / '.config/fri-forecaster/alerts.json', {
        'channels': [{'kind': 'file', 'path': str(alerts_log)}],
    })
    # Successful forecast run with soft alerts; failed news-poll attempt later recovered by retry-2.
    p.write_json(runtime.root / 'runs/airo-20261207.json', {
        'key': 'airo-20261207', 'job': 'airo', 'status': 'succeeded', 'started': earlier, 'finished': recent,
    })
    p.write_json(runtime.root / 'runs/recent-news-poll-20261207.json', {
        'key': 'recent-news-poll-20261207', 'job': 'recent-news-poll', 'status': 'failed',
        'started': earlier, 'finished': earlier,
    })
    p.write_json(runtime.root / 'runs/recent-news-poll-20261207-retry-2.json', {
        'key': 'recent-news-poll-20261207-retry-2', 'job': 'recent-news-poll', 'status': 'succeeded',
        'started': recent, 'finished': recent,
    })

    rows = [
        {'at': recent, 'deployment': 'airo', 'severity': 'page', 'title': 'backup FAILED',
         'message': 'airo-20261207: private secret path /srv/private/secret',
         'log': '/srv/private/logs/airo-20261207.log'},
        {'at': recent, 'deployment': 'airo', 'severity': 'page', 'title': 'publish FAILED',
         'message': '2026-12-07: dashboard not republished',
         'log': '/srv/private/logs/airo-20261207.log'},
        {'at': recent, 'deployment': 'airo', 'severity': 'notice', 'title': 'ECI trend needs attention',
         'message': 'slope drifted', 'log': None},
        {'at': recent, 'deployment': 'airo', 'severity': 'notice', 'title': 'ensemble changed',
         'message': 'Was: A\nNow: B', 'log': None},
        {'at': recent, 'deployment': 'airo', 'severity': 'page', 'title': 'missing API key',
         'message': 'ANTHROPIC_API_KEY missing', 'log': None},
        # Recovered news-poll failure must be suppressed.
        {'at': earlier, 'deployment': 'airo', 'severity': 'notice', 'title': 'news fetch failed',
         'message': 'recent-news-poll-20261207: failed (CalledProcessError)',
         'log': '/srv/private/logs/recent-news-poll-20261207.log'},
        # ForecastBench page surfaces on AIRO, while its success notice does not.
        {'at': recent, 'deployment': 'forecastbench', 'severity': 'page', 'title': 'upload FAILED',
         'message': '403', 'log': None},
        {'at': recent, 'deployment': 'forecastbench', 'severity': 'notice', 'title': 'submissions uploaded',
         'message': 'ok', 'log': None},
        # Test alerts, other dashboards, and stale entries are excluded.
        {'at': recent, 'deployment': 'alerts', 'severity': 'notice', 'title': 'test', 'message': 'ok', 'log': None},
        {'at': recent, 'deployment': 'eeai', 'severity': 'page', 'title': 'run FAILED', 'message': 'x', 'log': None},
        {'at': stale, 'deployment': 'airo', 'severity': 'page', 'title': 'old failure', 'message': 'x', 'log': None},
    ]
    alerts_log.write_text('\n'.join(json.dumps(r) for r in rows) + '\nnot-valid-json\n', encoding='utf-8')

    runtime.status()
    out = json.loads(capsys.readouterr().out)
    got = out['recent_alerts']
    assert {(item['deployment'], item['severity'], item['title']) for item in got} == {
        ('airo', 'page', 'backup FAILED'),
        ('airo', 'page', 'publish FAILED'),
        ('airo', 'notice', 'ECI trend needs attention'),
        ('airo', 'notice', 'ensemble changed'),
        ('airo', 'page', 'missing API key'),
        ('forecastbench', 'page', 'upload FAILED'),
    }
    # Ensemble change carries sanitized before/after members (and nothing else carries message fields).
    ens = next(item for item in got if item['title'] == 'ensemble changed')
    assert ens['was'] == ['A'] and ens['now'] == ['B']
    for item in got:
        assert 'message' not in item
        if item['title'] != 'ensemble changed':
            assert 'was' not in item and 'now' not in item
    # Never leak private log paths or raw message bodies in status JSON.
    dumped = json.dumps(got)
    assert '/srv/private' not in dumped and 'private secret path' not in dumped

    # Weighted before/after lists are preserved; hostile/path-like Was/Now lines are dropped fail-closed.
    assert p.parse_ensemble_change(
        'Was: Fable 5.2 (35.0%), Gemini 4 Neon (29.2%)\nNow: Fable 5.2 (35.3%), GPT-6.2 Astra (28.4%)'
    ) == {
        'was': ['Fable 5.2 (35.0%)', 'Gemini 4 Neon (29.2%)'],
        'now': ['Fable 5.2 (35.3%)', 'GPT-6.2 Astra (28.4%)'],
    }
    assert p.parse_ensemble_change('Was: /srv/private/secret\nNow: <@U12345>') is None


def test_read_only_secondary_dashboard_status_reads_primary_alert_log(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv('FRI_ALERTS_FILE', raising=False)
    now = datetime.now(timezone.utc)
    recent = (now - p.timedelta(minutes=30)).strftime('%Y-%m-%dT%H:%M:%SZ')
    earlier = (now - p.timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')

    airo_root = tmp_path / 'airo'
    eeai_root = tmp_path / 'eeai'
    (airo_root / 'home/.config/fri-forecaster').mkdir(parents=True)
    (eeai_root / 'runs').mkdir(parents=True)
    airo_cfg = tmp_path / 'airo.json'
    p.write_json(airo_cfg, {'dashboard': 'airo', 'root': str(airo_root), 'path': '/usr/bin', 'socket': str(tmp_path / 'a.sock')})
    alerts_log = airo_root / 'alerts.jsonl'
    p.write_json(airo_root / 'home/.config/fri-forecaster/alerts.json', {
        'channels': [{'kind': 'file', 'path': str(alerts_log)}],
    })

    # Manual retry succeeded for eeai-economic-data-20261207, so its transfer FAILED alert is suppressed.
    p.write_json(eeai_root / 'runs/eeai-economic-data-20261207.json', {
        'key': 'eeai-economic-data-20261207', 'job': 'eeai-economic-data', 'status': 'failed',
        'stage': 'transfer', 'started': earlier, 'finished': earlier,
    })
    p.write_json(eeai_root / 'runs/manual-retry.json', {
        'key': 'manual-retry', 'job': 'eeai-economic-data', 'status': 'succeeded',
        'retry_of': 'eeai-economic-data-20261207', 'started': recent, 'finished': recent,
    })
    alerts_log.write_text('\n'.join(json.dumps(r) for r in [
        {'at': earlier, 'deployment': 'eeai', 'severity': 'page', 'title': 'transfer FAILED',
         'message': 'eeai-economic-data-20261207: failed', 'log': str(eeai_root / 'logs/eeai-economic-data-20261207.log')},
        {'at': recent, 'deployment': 'eeai', 'severity': 'page', 'title': 'missing API key',
         'message': 'OPENAI_API_KEY missing', 'log': None},
        {'at': recent, 'deployment': 'airo', 'severity': 'page', 'title': 'backup FAILED',
         'message': 'airo only', 'log': None},
    ]) + '\n', encoding='utf-8')

    eeai_rt = p.Runtime({
        'dashboard': 'eeai', 'root': str(eeai_root), 'path': '/usr/bin',
        'socket': str(tmp_path / 'e.sock'), 'panel_runtime_config': str(airo_cfg),
    }, read_only=True)
    eeai_rt.status()
    out = json.loads(capsys.readouterr().out)
    assert [(item['deployment'], item['title']) for item in out['recent_alerts']] == [('eeai', 'missing API key')]


def test_status_reports_missing_rule_b_keys_for_airo_and_rsi(runtime, tmp_path, capsys):
    # Put a realistic published ECI snapshot in the primary (AIRO) state/data dir,
    # and only 3 of the 4 Rule B lab keys in the installation's env file.
    panel_dir = runtime.state / 'data'
    panel_dir.mkdir(parents=True)
    (panel_dir / 'epoch_capabilities_index_2026-12-07.csv').write_text(
        'Model,Display name,eci,eci_ci_low,eci_ci_high,date,Organization,Country (of organization),Model accessibility,Accessibility group,model_versions\n'
        'Claude Fable 5.2,Claude Fable 5.2,172.87,169,176,2026-11-09,Anthropic,United States of America,API access,Closed weights,\n'
        'Gemini 4 Neon,Gemini 4 Neon,171.58,168,175,2026-11-18,Google DeepMind,United States of America,API access,Closed weights,\n'
        'GPT-6.2 Astra,GPT-6.2 Astra,171.38,168,175,2026-11-17,OpenAI,United States of America,API access,Closed weights,\n'
        'Muse Wonder,Muse Wonder,161.66,159,164,2026-10-12,Meta AI,United States of America,API access,Closed weights,\n',
        encoding='utf-8',
    )
    env_file = runtime.home / '.config' / 'fri-forecaster' / 'env'
    env_file.parent.mkdir(parents=True)
    env_file.write_text('ANTHROPIC_API_KEY=sk-ant-secret\nOPENAI_API_KEY=sk-oai-secret\nGEMINI_API_KEY=sk-gem-secret\n')

    expected = {
        'ok': False,
        'rule': 'one_per_lab',
        'snapshot': '2026-12-07',
        'missing': [{'model': 'Muse Wonder', 'lab': 'Meta', 'eci': 161.66,
                     'env_vars': ['META_API_KEY']}],
    }
    # AIRO and RSI statuses both report the missing Meta key and never leak secret values.
    airo_ek = runtime.ensemble_key_status()
    assert airo_ek == expected
    assert 'secret' not in json.dumps(airo_ek)
    assert 'OPENROUTER' not in json.dumps(airo_ek)

    airo_cfg = tmp_path / 'airo.json'
    p.write_json(airo_cfg, runtime.config)
    rsi = p.Runtime({'root': str(tmp_path / 'rsi'), 'path': '/usr/bin:/bin', 'socket': str(tmp_path / 'rsi.sock'),
                     'dashboard': 'rsi', 'panel_runtime_config': str(airo_cfg)}, read_only=True)
    ek = rsi.ensemble_key_status()
    assert ek == expected
    assert 'secret' not in json.dumps(ek)
    assert 'OPENROUTER' not in json.dumps(ek)

    # OPENROUTER_API_KEY must NOT satisfy direct-only key check; adding META_API_KEY clears it.
    env_file.write_text(env_file.read_text() + 'OPENROUTER_API_KEY=sk-or-secret\n')
    assert runtime.ensemble_key_status()['ok'] is False
    assert rsi.ensemble_key_status()['ok'] is False
    env_file.write_text(env_file.read_text() + 'META_API_KEY=sk-meta-secret\n')
    assert runtime.ensemble_key_status()['ok'] is True
    assert rsi.ensemble_key_status()['ok'] is True


@pytest.mark.parametrize('name', ['airo', 'eeai', 'rsi'])
def test_all_dashboards_refresh_panel_symmetrically_via_shared_cli(runtime, tmp_path, monkeypatch, name):
    """AIRO, EEAI, and RSI all run `fri_forecaster.panel_refresh` from their own release against the shared ECI dir."""
    airo_live = release(runtime, 'airo-live')
    runtime.current.symlink_to(airo_live)
    if name == 'airo':
        target = runtime
        active = airo_live
    else:
        airo_cfg = tmp_path / 'airo.json'
        p.write_json(airo_cfg, runtime.config)
        target = p.Runtime({
            'dashboard': name, 'root': str(tmp_path / name),
            'path': '/usr/bin:/bin', 'socket': str(tmp_path / f'{name}.sock'),
            'panel_runtime_config': str(airo_cfg),
        })
        active = release(target, f'{name}-live')
        target.current.symlink_to(active)

    calls = []

    def scripted(argv, **kw):
        calls.append((argv, dict(kw.get('env') or {}), kw.get('cwd')))
        if 'fri_forecaster.panel_refresh' in argv:
            return
        if name == 'eeai':
            (Path(argv[-1]) / 'run.jsonl').write_text('{}\n')
        elif name == 'rsi':
            (Path(argv[-1]) / 'dated-run').mkdir()
        elif name != 'airo':
            raise AssertionError(name)

    monkeypatch.setattr(p, 'run', scripted)
    if name == 'airo':
        monkeypatch.setattr(p, 'output', lambda *a, **kw: 'airo aside shadow')
    else:
        monkeypatch.setattr(target, 'build_data', lambda code, site, env, **kw: (site / 'index.html').write_text('site'))
        monkeypatch.setattr(target, 'verify_site', lambda site: None)
        monkeypatch.setattr(p, 'data_snapshot', lambda *args: {'sha256': '0' * 64})

    assert target.execute_job(f'{name}-sym', {'id': name, 'kind': 'forecast'})
    assert len(calls) == 2
    refresh_argv, refresh_env, refresh_cwd = calls[0]
    run_argv, run_env, _ = calls[1]
    assert refresh_argv == [active / 'code/.venv/bin/python', '-m', 'fri_forecaster.panel_refresh']
    assert refresh_cwd == active / 'code'
    assert refresh_env['FORECASTER_ECI_DIR'] == str(runtime.state / 'data')
    assert refresh_env['FORECASTER_PANEL_LOCK'] == str(runtime.state / 'panel.lock')
    assert 'refresh_panel.sh' not in ' '.join(str(x) for x in refresh_argv)
    assert run_env['FRI_PANEL_REFRESHED'] == '1'
    assert run_env['DASHBOARD_SCHEDULED_FORECAST'] == '1'


def test_recent_alerts_includes_shared_panel_alerts_for_all_dashboards(runtime, tmp_path):
    """Shared `deployment: 'panel'` notices appear symmetrically on AIRO, EEAI, and RSI."""
    alerts_log = runtime.home / 'alerts.jsonl'
    cfg = runtime.home / '.config/fri-forecaster/alerts.json'
    p.write_json(cfg, {'channels': [{'kind': 'file', 'path': str(alerts_log)}]})
    recent = (datetime.now(timezone.utc) - p.timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
    alerts_log.write_text(
        json.dumps({
            'at': recent, 'deployment': 'panel', 'severity': 'notice',
            'title': 'ensemble changed',
            'message': 'Was: Opus 5.5 (50.0%), GPT-6 Astra (50.0%)\nNow: GPT-6 Astra (52.0%), Opus 5.5 (48.0%)',
        }) + '\n',
        encoding='utf-8',
    )
    airo_cfg = tmp_path / 'airo.json'
    p.write_json(airo_cfg, runtime.config)
    eeai = p.Runtime({'root': str(tmp_path / 'eeai'), 'path': '/usr/bin', 'socket': str(tmp_path / 'eeai.sock'),
                      'dashboard': 'eeai', 'panel_runtime_config': str(airo_cfg)})
    rsi = p.Runtime({'root': str(tmp_path / 'rsi'), 'path': '/usr/bin', 'socket': str(tmp_path / 'rsi.sock'),
                     'dashboard': 'rsi', 'panel_runtime_config': str(airo_cfg)})
    for rt in (runtime, eeai, rsi):
        items = rt.recent_alerts()
        assert len(items) == 1
        assert items[0]['deployment'] == 'panel'
        assert items[0]['title'] == 'ensemble changed'
        assert items[0]['was'] == ['Opus 5.5 (50.0%)', 'GPT-6 Astra (50.0%)']
        assert items[0]['now'] == ['GPT-6 Astra (52.0%)', 'Opus 5.5 (48.0%)']
