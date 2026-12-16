"""Status report tests: what the scheduled check flags and what it leaves alone."""
import contextlib
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location('status_report', Path(__file__).parents[1] / 'status_report.py')
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)

NOW = datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc)


def healthy(**extra):
    return {'storage': {'free_bytes': 40 * 1024 ** 3, 'used_percent': 20.0, 'healthy': True},
            'release': {'commit': 'a' * 40}, 'jobs_enabled': True, 'jobs': [],
            'recent_runs': [{'key': 'airo-1', 'job': 'airo', 'status': 'succeeded', 'started': '2026-12-01T12:00:00+00:00'}],
            'scheduled_runs': [], **extra}


def run(data, *argv, now=NOW):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = report.main(list(argv), stdin=io.StringIO(data if isinstance(data, str) else json.dumps(data)), now=now)
    return code, out.getvalue()


def test_healthy_dashboards_pass_and_write_no_alert(tmp_path):
    alert = tmp_path / 'alert.json'
    code, text = run({'airo': healthy(), 'eeai': healthy(), 'rsi': healthy()}, '--alert', str(alert))
    assert code == 0
    assert '| airo | ? | `aaaaaaaaaaaa` | `aaaaaaaaaaaa` | yes | 40.0 GiB | none |' in text
    assert 'no failed' in text and not alert.exists()


def test_recent_failed_missed_interrupted_and_expired_runs_alert(tmp_path):
    alert = tmp_path / 'alert.json'
    status = healthy(recent_runs=[
        {'key': 'airo-2', 'job': 'airo', 'status': 'failed', 'stage': 'publish FAILED',
         'started': '2026-12-01T12:00:00+00:00', 'finished': '2026-12-01T13:30:00+00:00'},
        {'key': 'poll-1', 'job': 'recent-news-poll', 'status': 'missed', 'started': '2026-12-01T11:45:00+00:00'},
        {'key': 'old', 'job': 'airo', 'status': 'failed', 'started': '2026-11-20T12:00:00+00:00'},
    ], scheduled_runs=[
        {'key': 'airo-2', 'job': 'airo', 'status': 'failed', 'scheduled': '2026-12-01T12:00:00+00:00',
         'finished': '2026-12-01T13:30:00+00:00'},
        {'key': 'eci-1', 'job': 'eci-upstream', 'status': 'expired', 'scheduled': '2026-12-01T11:30:00+00:00',
         'finished': '2026-12-01T13:30:00+00:00', 'reason': 'not started before latest start'},
        {'key': 'q', 'job': 'airo', 'status': 'queued', 'scheduled': '2026-12-02T12:00:00+00:00'},
    ])
    code, text = run({'airo': status}, '--alert', str(alert), '--link', 'https://example.invalid/run/1')
    assert code == 1 and 'Needs attention' in text
    payload = json.loads(alert.read_text())['text']
    assert payload.count('airo: airo failed') == 1          # one entry per run key, not per source
    assert 'publish FAILED' in payload and 'recent-news-poll missed' in payload and 'eci-upstream expired' in payload
    assert '2026-11-20' not in payload                      # outside the window
    assert 'https://example.invalid/run/1' in payload


def test_window_is_configurable():
    status = healthy(recent_runs=[{'key': 'k', 'job': 'airo', 'status': 'interrupted', 'started': '2026-12-01T03:00:00+00:00'}])
    assert run({'airo': status})[0] == 0
    assert run({'airo': status}, '--since-hours', '24')[0] == 1


def test_unreadable_dashboard_or_low_storage_alerts():
    code, text = run({'airo': healthy(), 'eeai': {'error': 'status exited 1', 'stderr': 'secret-looking text'}})
    assert code == 1 and 'status unavailable**: status exited 1 |' in text and 'secret-looking' not in text
    low = healthy(storage={'free_bytes': 1024 ** 3, 'used_percent': 97.0, 'healthy': False})
    code, text = run({'rsi': low})
    assert code == 1 and '**low**' in text


def test_single_dashboard_and_garbage_input():
    code, text = run(healthy(release={'frontend_commit': 'b' * 40}), '--dashboard', 'eeai')
    assert code == 0 and '| eeai | ? | ? | `bbbbbbbbbbbb` |' in text
    assert run('Permission denied (publickey).', '--dashboard', 'eeai')[0] == 1
    assert run('[]')[0] == 1


def test_verify_only_fails_on_wrong_commit_or_unreadable_status_but_not_on_old_run_problems():
    failed = healthy(recent_runs=[{'key': 'k', 'job': 'airo', 'status': 'failed', 'started': '2026-12-01T12:00:00+00:00'}])
    code, text = run(failed, '--dashboard', 'airo', '--verify-only', '--expect-commit', 'a' * 40)
    assert code == 0 and 'airo failed' in text
    code, text = run(failed, '--dashboard', 'airo', '--verify-only', '--expect-commit', 'c' * 40)
    assert code == 1 and 'expected cccccccccccc' in text
    assert run('ssh: connect to host timed out', '--dashboard', 'airo', '--verify-only')[0] == 1


def test_error_text_from_the_server_is_never_repeated():
    """The summary is public: only the gate's own exit-code message may appear."""
    leaky = {'error': 'Traceback: /srv/private/path FileNotFoundError', 'stderr': 'operator@host: denied'}
    code, text = run({'airo': leaky, 'rsi': healthy()})
    assert code == 1 and '**status unavailable**: unreadable status' in text
    for private in ('/srv/private', 'Traceback', 'operator@host'):
        assert private not in text
    code, text = run(leaky, '--dashboard', 'airo', '--verify-only')
    assert code == 1 and '/srv/private' not in text and 'operator@host' not in text


def release(mode='frontend', code='b' * 40, frontend=None, **extra):
    """Release metadata as production.py's prepare_release writes it."""
    return {'dashboard': 'airo', 'release': '20261201T150000-' + code[:12], 'commit': code, 'publication': mode,
            'publication_commit': frontend or code, 'frontend_commit': frontend or code, **extra}


def test_keep_publication_deploy_verifies_against_the_code_commit_not_the_retained_frontend():
    kept = healthy(release=release('preserved', code='b' * 40, frontend='a' * 40))
    code, text = run(kept, '--dashboard', 'airo', '--verify-only', '--expect-commit', 'b' * 40)
    assert code == 0 and 'expected' not in text
    assert '| airo | `20261201T150000-bbbbbbbbbbbb` | `bbbbbbbbbbbb` | `aaaaaaaaaaaa` |' in text
    # The retained frontend commit is not what was deployed.
    code, text = run(kept, '--dashboard', 'airo', '--verify-only', '--expect-commit', 'a' * 40)
    assert code == 1 and "code is bbbbbbbbbbbb, expected aaaaaaaaaaaa" in text


def test_standard_and_publish_data_deploys_verify_against_the_code_commit():
    for mode in ('frontend', 'rebuilt'):
        status = healthy(release=release(mode))
        assert run(status, '--dashboard', 'rsi', '--verify-only', '--expect-commit', 'b' * 40)[0] == 0
        assert run(status, '--dashboard', 'rsi', '--verify-only', '--expect-commit', 'c' * 40)[0] == 1


def test_eeai_status_after_a_refresh_still_verifies_against_the_code_commit():
    # A scheduled refresh rewrites the publication fields; `commit` stays the deployed code.
    status = healthy(release=release('rebuilt'), frontend_commit='b' * 40)
    assert run(status, '--dashboard', 'eeai', '--verify-only', '--expect-commit', 'b' * 40)[0] == 0


def test_expected_commit_fails_when_the_release_is_missing_or_has_no_code_commit():
    for broken in (None, {}, {'frontend_commit': 'b' * 40}, {'commit': 'not-a-sha'}):
        code, text = run(healthy(release=broken), '--dashboard', 'eeai', '--verify-only', '--expect-commit', 'b' * 40)
        assert code == 1 and 'expected bbbbbbbbbbbb' in text


def test_preserved_publication_without_a_frontend_commit_shows_unknown_not_the_code_commit():
    imported = healthy(release={'release': '20261201T150000-bbbbbbbbbbbb', 'commit': 'b' * 40,
                                'publication': 'preserved', 'publication_commit': None, 'frontend_commit': None})
    code, text = run(imported, '--dashboard', 'eeai', '--verify-only', '--expect-commit', 'b' * 40)
    assert code == 0 and '| `bbbbbbbbbbbb` | ? | yes |' in text


def test_recovered_news_poll_retry_does_not_alert(tmp_path):
    """A failed attempt superseded by a succeeded retry for the same occurrence is healthy."""
    alert = tmp_path / 'alert.json'
    status = healthy(recent_runs=[
        {'key': 'recent-news-poll-20261201-retry-2', 'job': 'recent-news-poll', 'status': 'succeeded',
         'started': '2026-12-01T11:50:00+00:00', 'finished': '2026-12-01T11:50:12+00:00'},
        {'key': 'recent-news-poll-20261201', 'job': 'recent-news-poll', 'status': 'failed',
         'stage': 'run FAILED', 'started': '2026-12-01T11:45:00+00:00', 'finished': '2026-12-01T11:45:10+00:00'},
    ], scheduled_runs=[
        {'key': 'recent-news-poll-20261201', 'job': {'id': 'recent-news-poll', 'kind': 'news-poll'},
         'status': 'succeeded', 'attempt': 2, 'scheduled': '2026-12-01T11:45:00+00:00',
         'finished': '2026-12-01T11:50:12+00:00'},
    ])
    code, text = run({'airo': status}, '--alert', str(alert))
    assert code == 0 and '| none |' in text and not alert.exists()

    # Still healthy when only scheduled_runs carries the succeeded outcome (e.g. receipt rotated out).
    status_queue_only = healthy(recent_runs=[status['recent_runs'][1]], scheduled_runs=status['scheduled_runs'])
    assert run({'airo': status_queue_only})[0] == 0


def test_exhausted_news_poll_retries_collapse_to_latest_failure_and_pending_retries_still_alert():
    exhausted = healthy(recent_runs=[
        {'key': 'recent-news-poll-20261201-retry-3', 'job': 'recent-news-poll', 'status': 'failed',
         'stage': 'run FAILED', 'started': '2026-12-01T11:55:00+00:00', 'finished': '2026-12-01T11:55:10+00:00'},
        {'key': 'recent-news-poll-20261201-retry-2', 'job': 'recent-news-poll', 'status': 'failed',
         'stage': 'run FAILED', 'started': '2026-12-01T11:50:00+00:00', 'finished': '2026-12-01T11:50:10+00:00'},
        {'key': 'recent-news-poll-20261201', 'job': 'recent-news-poll', 'status': 'failed',
         'stage': 'run FAILED', 'started': '2026-12-01T11:45:00+00:00', 'finished': '2026-12-01T11:45:10+00:00'},
    ], scheduled_runs=[
        {'key': 'recent-news-poll-20261201', 'job': {'id': 'recent-news-poll', 'kind': 'news-poll'},
         'status': 'failed', 'attempt': 3, 'scheduled': '2026-12-01T11:45:00+00:00',
         'finished': '2026-12-01T11:55:10+00:00', 'reason': 'CalledProcessError'},
    ])
    code, text = run({'airo': exhausted})
    assert code == 1
    assert text.count('- airo: recent-news-poll failed') == 1
    assert '2026-12-01 11:55 UTC (run FAILED)' in text

    # A retry that is still queued has not recovered yet and must still alert.
    pending = healthy(recent_runs=[exhausted['recent_runs'][2]], scheduled_runs=[
        {'key': 'recent-news-poll-20261201', 'job': {'id': 'recent-news-poll', 'kind': 'news-poll'},
         'status': 'queued', 'attempt': 1, 'scheduled': '2026-12-01T11:45:00+00:00'},
    ])
    code, text = run({'airo': pending})
    assert code == 1 and 'recent-news-poll failed at 2026-12-01 11:45 UTC (run FAILED)' in text


def test_manual_retry_of_and_scheduled_run_dict_job_name():
    retried = healthy(recent_runs=[
        {'key': 'manual-retry', 'job': 'eeai-economic-data', 'status': 'succeeded',
         'retry_of': 'eeai-economic-data-20261201', 'finished': '2026-12-01T15:30:00+00:00'},
        {'key': 'eeai-economic-data-20261201', 'job': 'eeai-economic-data', 'status': 'failed',
         'stage': 'publish', 'finished': '2026-12-01T15:16:00+00:00'},
    ])
    assert run({'eeai': retried})[0] == 0

    expired = healthy(scheduled_runs=[
        {'key': 'recent-news-poll-20261201', 'job': {'id': 'recent-news-poll', 'kind': 'news-poll'},
         'status': 'expired', 'scheduled': '2026-12-01T11:45:00+00:00',
         'finished': '2026-12-01T13:45:00+00:00', 'reason': 'Latest start time passed'},
    ])
    code, text = run({'airo': expired})
    assert code == 1
    assert '- airo: recent-news-poll expired at 2026-12-01 13:45 UTC (Latest start time passed)' in text
    assert "{'id':" not in text


def test_recent_runs_stage_beats_later_scheduled_runs_timestamp_skew():
    """finish_queued_job() stamps scheduled_runs['finished'] milliseconds after execute_job() writes the receipt."""
    airo = healthy(recent_runs=[
        {'key': 'airo-20261201', 'job': 'airo', 'status': 'failed', 'stage': 'publish FAILED',
         'error': 'CalledProcessError', 'started': '2026-12-01T12:00:00.000000+00:00',
         'finished': '2026-12-01T13:30:00.100000+00:00'},
        {'key': 'recent-news-poll-20261201-retry-3', 'job': 'recent-news-poll', 'status': 'failed',
         'stage': 'run FAILED', 'error': 'CalledProcessError',
         'started': '2026-12-01T11:55:00.000000+00:00', 'finished': '2026-12-01T11:55:10.100000+00:00'},
        {'key': 'recent-news-poll-20261201', 'job': 'recent-news-poll', 'status': 'failed',
         'stage': 'run FAILED', 'error': 'CalledProcessError',
         'started': '2026-12-01T11:45:00.000000+00:00', 'finished': '2026-12-01T11:45:10.100000+00:00'},
    ], scheduled_runs=[
        {'key': 'airo-20261201', 'job': {'id': 'airo', 'kind': 'forecast'}, 'status': 'failed',
         'scheduled': '2026-12-01T12:00:00+00:00', 'finished': '2026-12-01T13:30:00.145000+00:00',
         'reason': 'CalledProcessError'},
        {'key': 'recent-news-poll-20261201', 'job': {'id': 'recent-news-poll', 'kind': 'news-poll'},
         'status': 'failed', 'attempt': 3, 'scheduled': '2026-12-01T11:45:00+00:00',
         'finished': '2026-12-01T11:55:10.135000+00:00', 'reason': 'CalledProcessError'},
    ])
    eeai = healthy(recent_runs=[
        {'key': 'eeai-economic-data-20261201', 'job': 'eeai-economic-data', 'status': 'failed',
         'stage': 'upstream', 'error': 'RuntimeError',
         'started': '2026-12-01T15:15:00.000000+00:00', 'finished': '2026-12-01T15:16:00.200000+00:00'},
    ], scheduled_runs=[
        {'key': 'eeai-economic-data-20261201', 'job': {'id': 'eeai-economic-data', 'kind': 'refresh'},
         'status': 'failed', 'scheduled': '2026-12-01T15:15:00+00:00',
         'finished': '2026-12-01T15:16:00.240000+00:00', 'reason': 'RuntimeError'},
    ])
    code, text = run({'airo': airo, 'eeai': eeai})
    assert code == 1
    assert '- airo: airo failed at 2026-12-01 13:30 UTC (publish FAILED)' in text
    assert '- airo: recent-news-poll failed at 2026-12-01 11:55 UTC (run FAILED)' in text
    assert '- eeai: eeai-economic-data failed at 2026-12-01 15:16 UTC (upstream)' in text
    assert 'CalledProcessError' not in text and 'RuntimeError' not in text


def test_later_scheduled_expiry_supersedes_earlier_failed_attempt_receipt():
    """A failed attempt whose queued retry later expires without a receipt reports the expiry."""
    status = healthy(recent_runs=[
        {'key': 'recent-news-poll-20261201', 'job': 'recent-news-poll', 'status': 'failed',
         'stage': 'run FAILED', 'started': '2026-12-01T11:45:00+00:00',
         'finished': '2026-12-01T11:45:10.100000+00:00'},
    ], scheduled_runs=[
        {'key': 'recent-news-poll-20261201', 'job': {'id': 'recent-news-poll', 'kind': 'news-poll'},
         'status': 'expired', 'attempt': 1, 'scheduled': '2026-12-01T11:45:00+00:00',
         'finished': '2026-12-01T13:45:00.050000+00:00', 'reason': 'Latest start time passed'},
    ])
    code, text = run({'airo': status})
    assert code == 1
    assert text.count('- airo: recent-news-poll') == 1
    assert '- airo: recent-news-poll expired at 2026-12-01 13:45 UTC (Latest start time passed)' in text


def test_empty_string_keys_fall_back_to_job_and_timestamp_without_colliding():
    status = healthy(recent_runs=[
        {'key': '', 'retry_of': '', 'job': 'airo', 'status': 'succeeded',
         'finished': '2026-12-01T14:00:00+00:00'},
        {'key': '', 'job': 'airo', 'status': 'failed', 'stage': 'publish FAILED',
         'finished': '2026-12-01T12:30:00+00:00'},
        {'key': '', 'job': 'recent-news-poll', 'status': 'failed', 'stage': 'run FAILED',
         'finished': '2026-12-01T13:30:00+00:00'},
    ])
    code, text = run({'airo': status})
    assert code == 1
    assert '- airo: airo failed at 2026-12-01 12:30 UTC (publish FAILED)' in text
    assert '- airo: recent-news-poll failed at 2026-12-01 13:30 UTC (run FAILED)' in text


def test_soft_alerts_surface_in_report_and_slack_payload(tmp_path):
    alert = tmp_path / 'alert.json'
    status = healthy(recent_alerts=[
        {'at': '2026-12-01T14:30:00Z', 'deployment': 'airo', 'severity': 'page',
         'title': 'backup FAILED', 'run_key': 'airo-1'},
        {'at': '2026-12-01T14:20:00Z', 'deployment': 'airo', 'severity': 'page',
         'title': 'publish FAILED', 'run_key': 'airo-1'},
        {'at': '2026-12-01T14:10:00Z', 'deployment': 'airo', 'severity': 'notice',
         'title': 'ECI trend needs attention'},
        {'at': '2026-12-01T14:05:00Z', 'deployment': 'airo', 'severity': 'notice',
         'title': 'ensemble changed'},
        {'at': '2026-12-01T14:00:00Z', 'deployment': 'airo', 'severity': 'page',
         'title': 'missing API key'},
        {'at': '2026-12-01T13:50:00Z', 'deployment': 'forecastbench', 'severity': 'page',
         'title': 'upload FAILED'},
        # Outside 6h window: ignored.
        {'at': '2026-11-30T12:00:00Z', 'deployment': 'airo', 'severity': 'page',
         'title': 'stale page'},
    ])
    code, text = run({'airo': status}, '--alert', str(alert))
    assert code == 1 and 'Needs attention' in text
    assert '- airo: alert [page] backup FAILED at 2026-12-01 14:30 UTC' in text
    assert '- airo: alert [page] publish FAILED at 2026-12-01 14:20 UTC' in text
    assert '- airo: alert [notice] ECI trend needs attention at 2026-12-01 14:10 UTC' in text
    assert '- airo: warning ensemble changed at 2026-12-01 14:05 UTC' in text
    assert 'alert [notice] ensemble changed' not in text
    assert text.index('#### Warnings') < text.index('**Needs attention.**')
    assert '- airo: alert [page] missing API key at 2026-12-01 14:00 UTC' in text
    assert '- airo: alert [page] forecastbench upload FAILED at 2026-12-01 13:50 UTC' in text
    assert 'stale page' not in text
    payload = json.loads(alert.read_text())['text']
    assert payload.startswith(f':rotating_light: Dashboard status check {report.SLACK_ALERT_MENTION}\n')
    assert 'backup FAILED' in payload and 'ECI trend needs attention' in payload
    assert 'warning ensemble changed' in payload

    # --verify-only lists soft alerts without failing deploy verification when commit matches.
    vcode, vtext = run(status, '--dashboard', 'airo', '--verify-only', '--expect-commit', 'a' * 40)
    assert vcode == 0 and 'backup FAILED' in vtext


def test_soft_alerts_suppress_recovered_retry_and_deduplicate_reported_bad_runs():
    recovered = healthy(
        recent_runs=[
            {'key': 'recent-news-poll-20261201-retry-2', 'job': 'recent-news-poll', 'status': 'succeeded',
             'started': '2026-12-01T11:50:00+00:00', 'finished': '2026-12-01T11:50:12+00:00'},
            {'key': 'recent-news-poll-20261201', 'job': 'recent-news-poll', 'status': 'failed',
             'stage': 'run FAILED', 'started': '2026-12-01T11:45:00+00:00', 'finished': '2026-12-01T11:45:10+00:00'},
        ],
        scheduled_runs=[
            {'key': 'recent-news-poll-20261201', 'job': {'id': 'recent-news-poll', 'kind': 'news-poll'},
             'status': 'succeeded', 'attempt': 2, 'scheduled': '2026-12-01T11:45:00+00:00',
             'finished': '2026-12-01T11:50:12+00:00'},
        ],
        recent_alerts=[
            {'at': '2026-12-01T11:45:11Z', 'deployment': 'airo', 'severity': 'notice',
             'title': 'news fetch failed', 'run_key': 'recent-news-poll-20261201'},
        ],
    )
    code, text = run({'airo': recovered})
    assert code == 0 and '| none |' in text

    # Failed run already reported in problems() deduplicates generic run FAILED,
    # while keeping specific page alerts like missing API key visible.
    failed = healthy(
        recent_runs=[
            {'key': 'airo-20261201', 'job': 'airo', 'status': 'failed', 'stage': 'run FAILED',
             'started': '2026-12-01T12:00:00+00:00', 'finished': '2026-12-01T12:15:00+00:00'},
        ],
        recent_alerts=[
            {'at': '2026-12-01T12:15:01Z', 'deployment': 'airo', 'severity': 'page',
             'title': 'run FAILED', 'run_key': 'airo-20261201'},
            {'at': '2026-12-01T12:14:55Z', 'deployment': 'airo', 'severity': 'page',
             'title': 'missing API key', 'run_key': 'airo-20261201'},
        ],
    )
    code, text = run({'airo': failed})
    assert code == 1
    assert '- airo: airo failed at 2026-12-01 12:15 UTC (run FAILED)' in text
    assert 'alert [page] run FAILED' not in text
    assert '- airo: alert [page] missing API key at 2026-12-01 12:14 UTC' in text


def test_missing_ensemble_api_keys_alert_and_sanitize(tmp_path):
    alert = tmp_path / 'alert.json'
    rsi = healthy(ensemble_keys={
        'ok': False, 'rule': 'one_per_lab', 'snapshot': '2026-12-07',
        'missing': [
            {'model': 'Muse Wonder', 'lab': 'Meta', 'eci': 161.66,
             'env_vars': ['META_API_KEY']},
            {'model': 'bad/path\nsecret', 'lab': 'bad/lab', 'eci': 155.0,
             'env_vars': ['not_a_key', 'XAI_API_KEY']},
        ],
    })
    code, text = run({'airo': healthy(), 'rsi': rsi}, '--alert', str(alert), '--link', 'https://example.invalid/run/9')
    assert code == 1 and 'Needs attention' in text
    assert '- rsi: missing API key for Muse Wonder (lab Meta, ECI 161.66; need META_API_KEY)' in text
    assert 'missing key **Muse Wonder** (Meta)' in text
    assert 'secret' not in text and 'not_a_key' not in text
    assert '(unnamed)' in text and 'XAI_API_KEY' in text
    payload = json.loads(alert.read_text())['text']
    assert 'missing API key for Muse Wonder' in payload
    # Deploy --verify-only lists missing keys without blocking release commit verification.
    code_verify, _ = run(rsi, '--dashboard', 'rsi', '--verify-only', '--expect-commit', 'a' * 40)
    assert code_verify == 0


def healthy_service(**overrides):
    base = {
        'ok': True,
        'units': {
            'fri-forecastd': {
                'unit': 'fri-forecastd.service', 'load_state': 'loaded',
                'active_state': 'active', 'sub_state': 'running', 'restarts': 0, 'ok': True,
            },
            'fri-forecast-worker': {
                'unit': 'fri-forecast-worker.service', 'load_state': 'loaded',
                'active_state': 'active', 'sub_state': 'running', 'restarts': 0, 'ok': True,
            },
            'cloudflared': {
                'unit': 'cloudflared-forecastd.service', 'load_state': 'loaded',
                'active_state': 'active', 'sub_state': 'running', 'restarts': 0, 'ok': True,
            },
        },
        'health_endpoint': {'ok': True, 'http_status': 401, 'reason': 'auth_required'},
        'queue': {
            'ok': True, 'integrity_ok': True, 'reason': 'ok',
            'queued': 0, 'running': 0, 'pending_approval': 0,
            'stalled_queued': 0, 'stalled_running': 0, 'dead_worker_running': 0,
        },
    }
    base.update(overrides)
    return base


def test_healthy_forecast_service_passes_nested_and_top_level(tmp_path):
    alert = tmp_path / 'alert.json'
    code, text = run(
        {'airo': healthy(forecast_service=healthy_service()), 'eeai': healthy(), 'rsi': healthy()},
        '--alert', str(alert),
    )
    assert code == 0
    assert '#### Forecast service health' in text
    assert '| fri-forecastd.service | ok | active (running) |' in text
    assert '| fri-forecast-worker.service | ok | active (running) |' in text
    assert '| cloudflared-forecastd.service | ok | active (running) |' in text
    assert '| local /v1/health | ok | HTTP 401 (auth_required) |' in text
    assert '| queue | ok | integrity ok; queued=0, running=0, pending_approval=0 |' in text
    assert 'Forecast service healthy.' in text
    assert not alert.exists()

    # Top-level forecast_service key is also accepted and never rendered as a dashboard row.
    code_top, text_top = run({'airo': healthy(), 'forecast_service': healthy_service()})
    assert code_top == 0
    assert '| forecast_service |' not in text_top
    assert '#### Forecast service health' in text_top


def test_unhealthy_service_units_health_endpoint_and_queue_alert_to_slack(tmp_path):
    alert = tmp_path / 'alert.json'
    bad_service = healthy_service(
        ok=False,
        units={
            'fri-forecastd': {
                'unit': 'fri-forecastd.service', 'load_state': 'loaded',
                'active_state': 'failed', 'sub_state': 'failed', 'restarts': 4, 'ok': False,
            },
            'fri-forecast-worker': {
                'unit': 'fri-forecast-worker.service', 'load_state': 'loaded',
                'active_state': 'inactive', 'sub_state': 'dead', 'restarts': 0, 'ok': False,
            },
            'cloudflared': {
                'unit': 'cloudflared-forecastd.service', 'load_state': 'loaded',
                'active_state': 'inactive', 'sub_state': 'dead', 'restarts': 0, 'ok': False,
            },
        },
        health_endpoint={'ok': False, 'http_status': None, 'reason': 'connection_failed'},
        queue={
            'ok': False, 'integrity_ok': True, 'reason': 'dead_worker_running',
            'queued': 2, 'running': 1, 'pending_approval': 0,
            'stalled_queued': 0, 'stalled_running': 0, 'dead_worker_running': 1,
        },
    )
    code, text = run(
        {'airo': healthy(forecast_service=bad_service), 'eeai': healthy()},
        '--alert', str(alert), '--link', 'https://example.invalid/run/77',
    )
    assert code == 1 and '**Needs attention.**' in text
    assert '- forecast-service: alert [page] fri-forecastd.service failed (load=loaded, sub=failed)' in text
    assert '- forecast-service: alert [page] fri-forecast-worker.service inactive (load=loaded, sub=dead)' in text
    assert '- forecast-service: alert [page] cloudflared-forecastd.service inactive (load=loaded, sub=dead)' in text
    assert '- forecast-service: alert [page] local /v1/health unreachable (connection_failed)' in text
    assert '- forecast-service: alert [page] queue unhealthy (dead_worker_running; dead_worker=1; queued=2, running=1)' in text

    payload = json.loads(alert.read_text())['text']
    assert ':rotating_light: Forecast-prod status check' in payload
    assert 'fri-forecastd.service failed' in payload
    assert 'fri-forecast-worker.service inactive' in payload
    assert 'cloudflared-forecastd.service inactive' in payload
    assert 'local /v1/health unreachable (connection_failed)' in payload
    assert 'queue unhealthy' in payload
    assert 'https://example.invalid/run/77' in payload

    # --verify-only still lists service problems without blocking dashboard deploy/rollback commit checks.
    vcode, vtext = run(
        healthy(forecast_service=bad_service),
        '--dashboard', 'airo', '--verify-only', '--expect-commit', 'a' * 40,
    )
    assert vcode == 0 and 'fri-forecastd.service failed' in vtext


def test_health_endpoint_http_error_and_corrupt_queue_alert():
    bad = healthy_service(
        ok=False,
        health_endpoint={'ok': False, 'http_status': 500, 'reason': 'unexpected_status'},
        queue={
            'ok': False, 'integrity_ok': False, 'reason': 'db_corrupt',
            'queued': 0, 'running': 0, 'pending_approval': 0,
            'stalled_queued': 0, 'stalled_running': 0, 'dead_worker_running': 0,
        },
    )
    code, text = run({'airo': healthy(forecast_service=bad)})
    assert code == 1
    assert '- forecast-service: alert [page] local /v1/health unhealthy (HTTP 500, unexpected_status)' in text
    assert '- forecast-service: alert [page] queue unhealthy (db_corrupt; queued=0, running=0)' in text


def test_forecast_service_sanitizes_untrusted_and_leaky_fields(tmp_path):
    alert = tmp_path / 'alert.json'
    hostile = {
        'ok': True,  # lied about ok while states/reasons are invalid/unhealthy
        'extra_secret': 'sk-ant-supersecret-key',
        'units': {
            'fri-forecastd': {
                'unit': '/etc/shadow | injected',
                'load_state': 'alice@example.invalid',
                'active_state': 'failed',
                'sub_state': 'bad\nsecret|pipe',
                'restarts': 'not-an-int',
                'ok': True,
                'stderr': 'ssh: root@10.0.0.5 permission denied',
            },
            # fri-forecast-worker and cloudflared omitted -> must flag missing
        },
        'health_endpoint': {
            'ok': True,
            'http_status': 9999,
            'reason': 'Traceback /srv/private/server.py prompt="secret"',
            'body': 'user@example.com',
        },
        'queue': {
            'ok': True,
            'integrity_ok': False,
            'reason': 'sqlite3 /srv/forecasts/jobs/queue.db malformed',
            'queued': True,
            'running': -5,
            'job_ids': ['job-secret-99'],
        },
    }
    code, text = run({'airo': healthy(forecast_service=hostile)}, '--alert', str(alert))
    assert code == 1
    payload = json.loads(alert.read_text())['text']
    combined = text + '\n' + payload
    for secret in (
        'sk-ant-supersecret', '/etc/shadow', 'alice@', 'root@10.0.0.5',
        '/srv/private', 'Traceback', 'user@example.com', '/srv/forecasts',
        'job-secret-99', 'injected', 'prompt=',
    ):
        assert secret not in combined
    assert 'fri-forecastd.service failed (load=unknown, sub=unknown)' in combined
    assert 'fri-forecast-worker.service status missing' in combined
    assert 'cloudflared-forecastd.service status missing' in combined
    assert 'local /v1/health unreachable (unknown)' in combined
    assert 'queue unhealthy (unknown; queued=0, running=0)' in combined


def test_forecast_service_config_error_alerts_public_safely():
    code, text = run({'airo': healthy(forecast_service={'ok': False, 'config_error': '/etc/fri-forecaster/secret'})})
    assert code == 1
    assert '/etc/fri-forecaster' not in text
    assert '- forecast-service: alert [page] service health config error (invalid_config)' in text


def test_forecast_service_rejects_secret_shaped_substate_non_running_and_huge_restarts(tmp_path):
    alert = tmp_path / 'alert.json'
    bad = healthy_service(
        ok=True,
        units={
            'fri-forecastd': {
                'unit': 'fri-forecastd.service', 'load_state': 'loaded',
                'active_state': 'active', 'sub_state': 'secret-token-abc123',
                'restarts': 10 ** 12, 'ok': True,
            },
            'fri-forecast-worker': {
                'unit': 'fri-forecast-worker.service', 'load_state': 'loaded',
                'active_state': 'active', 'sub_state': 'exited',
                'restarts': -4, 'ok': True,
            },
            'cloudflared': {
                'unit': 'cloudflared-forecastd.service', 'load_state': 'loaded',
                'active_state': 'active', 'sub_state': 'running',
                'restarts': 10 ** 12, 'ok': True,
            },
        },
    )
    code, text = run({'airo': healthy(forecast_service=bad)}, '--alert', str(alert))
    assert code == 1
    payload = json.loads(alert.read_text())['text']
    combined = text + '\n' + payload
    assert 'secret-token-abc123' not in combined
    assert str(10 ** 12) not in combined
    assert 'fri-forecastd.service active (load=loaded, sub=unknown)' in combined
    assert 'fri-forecast-worker.service active (load=loaded, sub=exited)' in combined
    assert '| cloudflared-forecastd.service | ok | active (running) |' in text


def test_slack_payload_preserves_forecast_service_alerts_when_many_dashboard_failures_exist(tmp_path):
    alert = tmp_path / 'alert.json'
    many_runs = [
        {
            'key': f'job-{i}', 'job': f'job-{i}', 'status': 'failed',
            'stage': 'run FAILED', 'started': f'2026-12-01T12:{i:02d}:00+00:00',
            'finished': f'2026-12-01T13:{i:02d}:00+00:00',
        }
        for i in range(16)
    ]
    airo_status = healthy(
        recent_runs=many_runs,
        forecast_service={'ok': False, 'config_error': 'missing_config'},
    )
    code, _ = run({'airo': airo_status}, '--alert', str(alert), '--link', 'https://example.invalid/run/99')
    assert code == 1
    payload = json.loads(alert.read_text())['text']
    lines = payload.splitlines()
    assert lines[0] == f':rotating_light: Forecast-prod status check {report.SLACK_ALERT_MENTION}'
    # Service failure must appear at the top (never truncated away by the 16 dashboard failures).
    assert lines[1] == '• forecast-service: alert [page] service health config error (missing_config)'
    bullets = [ln for ln in lines if ln.startswith('• ') and not ln.startswith('• …')]
    assert len(bullets) == 15
    assert '• … and 2 more' in payload

    # --verify-only exit behavior stays unchanged even with 16 dashboard failures + service failure.
    vcode, _ = run(airo_status, '--dashboard', 'airo', '--verify-only', '--expect-commit', 'a' * 40)
    assert vcode == 0


def test_queue_counts_at_boundary_and_above_never_collapse_to_zero_in_markdown_and_slack(tmp_path):
    """Defect 3 (renderer): 1,000,000 renders exact; >1,000,000 renders 1000000+ in Markdown and Slack."""
    # 1. Exactly at boundary (1,000,000), healthy queue -> exact count, no '+' suffix.
    at_boundary = healthy_service(queue={
        'ok': True, 'integrity_ok': True, 'reason': 'ok',
        'queued': 1_000_000, 'running': 1_000_000, 'pending_approval': 1_000_000,
        'stalled_queued': 0, 'stalled_running': 0, 'dead_worker_running': 0,
    })
    code, text = run({'airo': healthy(forecast_service=at_boundary)})
    assert code == 0
    assert '| queue | ok | integrity ok; queued=1000000, running=1000000, pending_approval=1000000 |' in text

    # 2. Above boundary (1,000,001), healthy queue -> both collector-capped and raw oversized inputs
    #    render 1000000+ (never 0, never leaking raw oversized value).
    for over_queue in (
        {
            'ok': True, 'integrity_ok': True, 'reason': 'ok',
            'queued': 0, 'running': 0, 'pending_approval': 1_000_000,
            'stalled_queued': 0, 'stalled_running': 0, 'dead_worker_running': 0,
            'capped_counts': ['pending_approval'],
        },
        {
            'ok': True, 'integrity_ok': True, 'reason': 'ok',
            'queued': 0, 'running': 0, 'pending_approval': 1_000_001,
            'stalled_queued': 0, 'stalled_running': 0, 'dead_worker_running': 0,
        },
    ):
        code, text = run({'airo': healthy(forecast_service=healthy_service(queue=over_queue))})
        assert code == 0
        assert '| queue | ok | integrity ok; queued=0, running=0, pending_approval=1000000+ |' in text
        assert 'pending_approval=0' not in text
        assert '1000001' not in text

    # 3. Unhealthy queue at boundary (1,000,000) -> exact counts in Markdown and Slack.
    alert_at = tmp_path / 'alert_at.json'
    unhealthy_at = healthy_service(
        ok=False,
        queue={
            'ok': False, 'integrity_ok': True, 'reason': 'stalled_queued',
            'queued': 1_000_000, 'running': 0, 'pending_approval': 1_000_000,
            'stalled_queued': 1_000_000, 'stalled_running': 0, 'dead_worker_running': 0,
        },
    )
    code, text = run({'airo': healthy(forecast_service=unhealthy_at)}, '--alert', str(alert_at))
    assert code == 1
    slack_at = json.loads(alert_at.read_text())['text']
    expected_at = 'stalled_queued; stalled_queued=1000000; queued=1000000, running=0'
    assert f'| queue | **unhealthy** | {expected_at} |' in text
    assert f'queue unhealthy ({expected_at})' in slack_at

    # 4. Unhealthy queue above boundary (1,000,001 / 10**12) -> 1000000+ in BOTH Markdown and Slack.
    for idx, over_bad_queue in enumerate((
        {
            'ok': False, 'integrity_ok': True, 'reason': 'dead_worker_running',
            'queued': 1_000_000, 'running': 1_000_000, 'pending_approval': 1_000_000,
            'stalled_queued': 1_000_000, 'stalled_running': 1_000_000, 'dead_worker_running': 1_000_000,
            'capped_counts': [
                'queued', 'running', 'pending_approval',
                'stalled_queued', 'stalled_running', 'dead_worker_running',
            ],
        },
        {
            'ok': False, 'integrity_ok': True, 'reason': 'dead_worker_running',
            'queued': 1_000_001, 'running': 10 ** 12, 'pending_approval': 1_000_001,
            'stalled_queued': 1_000_001, 'stalled_running': 1_000_001, 'dead_worker_running': 1_000_001,
        },
    )):
        alert_over = tmp_path / f'alert_over_{idx}.json'
        code, text = run(
            {'airo': healthy(forecast_service=healthy_service(ok=False, queue=over_bad_queue))},
            '--alert', str(alert_over),
        )
        assert code == 1
        slack_over = json.loads(alert_over.read_text())['text']
        expected_over = (
            'dead_worker_running; dead_worker=1000000+; stalled_queued=1000000+; '
            'stalled_running=1000000+; queued=1000000+, running=1000000+, pending_approval=1000000+'
        )
        assert f'| queue | **unhealthy** | {expected_over} |' in text
        assert f'queue unhealthy ({expected_over})' in slack_over
        combined = text + '\n' + slack_over
        assert '1000001' not in combined
        assert str(10 ** 12) not in combined

    # 5. Oversized fault count with lying ok=True still triggers unhealthy alert (never collapsed to 0).
    alert_lie = tmp_path / 'alert_lie.json'
    lying = healthy_service(
        ok=True,
        queue={
            'ok': True, 'integrity_ok': True, 'reason': 'ok',
            'queued': 0, 'running': 1_000_001, 'pending_approval': 0,
            'stalled_queued': 0, 'stalled_running': 0, 'dead_worker_running': 1_000_001,
        },
    )
    code, text = run({'airo': healthy(forecast_service=lying)}, '--alert', str(alert_lie))
    assert code == 1
    slack_lie = json.loads(alert_lie.read_text())['text']
    assert 'dead_worker=1000000+' in text and 'dead_worker=1000000+' in slack_lie
    assert 'running=1000000+' in text and 'running=1000000+' in slack_lie

    # 6. Hostile spoofed capped_counts with value 0 or untrusted strings is ignored cleanly.
    spoof = healthy_service(queue={
        'ok': True, 'integrity_ok': True, 'reason': 'ok',
        'queued': 0, 'running': 0, 'pending_approval': 0,
        'stalled_queued': 0, 'stalled_running': 0, 'dead_worker_running': 0,
        'capped_counts': ['pending_approval', '/etc/secret'],
    })
    code, text = run({'airo': healthy(forecast_service=spoof)})
    assert code == 0
    assert '| queue | ok | integrity ok; queued=0, running=0, pending_approval=0 |' in text
    assert '/etc/secret' not in text


def test_ensemble_change_is_warning_only_with_before_after_diff_and_no_mention(tmp_path):
    alert = tmp_path / 'alert.json'
    status = healthy(recent_alerts=[
        {
            'at': '2026-12-01T12:00:00Z',
            'deployment': 'airo',
            'severity': 'notice',
            'title': 'ensemble changed',
            'was': [
                'Fable 5.2 (35.0%)',
                'Gemini 4 Neon (29.2%)',
                'GPT-6.2 Astra (28.4%)',
                'Muse Wonder (7.4%)',
            ],
            'now': [
                'Fable 5.2 (35.3%)',
                'GPT-6.2 Astra (28.4%)',
                'Gemini 4 Neon (28.3%)',
                'Muse Wonder (8.0%)',
            ],
        },
    ])
    code, text = run({'airo': status, 'eeai': healthy()}, '--alert', str(alert), '--link', 'https://example.invalid/run/55')
    # Warning-only run keeps exit code 0 (green) so watchers/fixers are not woken up.
    assert code == 0
    assert '**Needs attention.**' not in text
    assert 'All dashboards readable; no failed, missed, interrupted or expired runs. Warnings noted above.' in text
    assert '**warning** ensemble changed 12-01 12:00' in text
    assert '#### Warnings' in text
    assert (
        '- airo: warning ensemble changed at 2026-12-01 12:00 UTC '
        '(Was: Fable 5.2 (35.0%), Gemini 4 Neon (29.2%), GPT-6.2 Astra (28.4%), Muse Wonder (7.4%) '
        '-> Now: Fable 5.2 (35.3%), GPT-6.2 Astra (28.4%), Gemini 4 Neon (28.3%), Muse Wonder (8.0%))'
    ) in text

    payload = json.loads(alert.read_text())['text']
    assert payload == (
        ':warning: Dashboard status warning\n'
        '• airo: warning ensemble changed at 2026-12-01 12:00 UTC\n'
        '  Was: Fable 5.2 (35.0%), Gemini 4 Neon (29.2%), GPT-6.2 Astra (28.4%), Muse Wonder (7.4%)\n'
        '  Now: Fable 5.2 (35.3%), GPT-6.2 Astra (28.4%), Gemini 4 Neon (28.3%), Muse Wonder (8.0%)\n'
        '<https://example.invalid/run/55|Workflow run> · runbook: packages/ops/HANDOFF.md'
    )
    assert ':rotating_light:' not in payload
    assert report.SLACK_ALERT_MENTION not in payload


def test_ensemble_change_without_diff_or_with_hostile_diff_stays_warning_and_sanitized(tmp_path):
    # Missing was/now (e.g. older server release) still warns cleanly with exit 0 and no mention.
    alert_plain = tmp_path / 'plain.json'
    plain = healthy(recent_alerts=[
        {'at': '2026-12-01T12:00:00Z', 'deployment': 'airo', 'severity': 'notice', 'title': 'ensemble changed'},
    ])
    code, text = run({'airo': plain}, '--alert', str(alert_plain))
    assert code == 0
    assert '**Needs attention.**' not in text
    payload = json.loads(alert_plain.read_text())['text']
    assert payload == (
        ':warning: Dashboard status warning\n'
        '• airo: warning ensemble changed at 2026-12-01 12:00 UTC'
    )
    assert report.SLACK_ALERT_MENTION not in payload

    # Hostile was/now values (paths, mentions, pipes) are dropped fail-closed.
    alert_hostile = tmp_path / 'hostile.json'
    hostile = healthy(recent_alerts=[
        {
            'at': '2026-12-01T12:00:00Z',
            'deployment': 'airo',
            'severity': 'notice',
            'title': 'ensemble changed',
            'was': ['/srv/private/secret', '<@U99999>'],
            'now': ['Model A | injected'],
            'message': 'Was: /etc/passwd\nNow: sk-secret',
        },
        {
            'at': '2026-12-01T12:05:00Z',
            'deployment': 'airo',
            'severity': 'page',
            'title': 'backup FAILED',
            'was': ['should-not-appear'],
            'now': ['should-not-appear'],
        },
    ])
    code_h, text_h = run({'airo': hostile}, '--alert', str(alert_hostile))
    assert code_h == 1
    combined = text_h + '\n' + json.loads(alert_hostile.read_text())['text']
    for bad in ('/srv/private', '<@U99999>', 'injected', '/etc/passwd', 'sk-secret', 'should-not-appear'):
        assert bad not in combined


def test_real_alert_tags_jordan_and_keeps_warnings_before_needs_attention(tmp_path):
    alert = tmp_path / 'alert.json'
    status = healthy(
        recent_runs=[
            {'key': 'airo-2', 'job': 'airo', 'status': 'failed', 'stage': 'publish FAILED',
             'started': '2026-12-01T12:00:00+00:00', 'finished': '2026-12-01T13:30:00+00:00'},
        ],
        recent_alerts=[
            {'at': '2026-12-01T12:00:00Z', 'deployment': 'airo', 'severity': 'notice',
             'title': 'ensemble changed', 'was': ['Model A', 'Model B'], 'now': ['Model B', 'Model A']},
        ],
    )
    code, text = run({'airo': status}, '--alert', str(alert), '--link', 'https://example.invalid/run/88')
    assert code == 1
    # Warnings appear before **Needs attention.** so pollers parsing lines after Needs attention only see real alerts.
    needs_idx = text.index('**Needs attention.**')
    assert text.index('#### Warnings') < needs_idx
    after_needs = text[needs_idx:]
    assert '- airo: airo failed at 2026-12-01 13:30 UTC (publish FAILED)' in after_needs
    assert 'ensemble changed' not in after_needs

    payload = json.loads(alert.read_text())['text']
    assert payload == (
        ':rotating_light: Dashboard status check <@U0BCNDLG9A7>\n'
        '• airo: airo failed at 2026-12-01 13:30 UTC (publish FAILED)\n'
        '• airo: warning ensemble changed at 2026-12-01 12:00 UTC\n'
        '  Was: Model A, Model B\n'
        '  Now: Model B, Model A\n'
        '<https://example.invalid/run/88|Workflow run> · runbook: packages/ops/HANDOFF.md'
    )



def test_shared_panel_ensemble_warning_deduplicates_across_all_dashboards(tmp_path):
    """Shared `deployment: 'panel'` ensemble changes emit ONCE with `panel:` label (no `airo:` or 3x spam)."""
    alert = tmp_path / 'alert.json'
    shared_notice = {
        'at': '2026-12-01T12:00:00Z',
        'deployment': 'panel',
        'severity': 'notice',
        'title': 'ensemble changed',
        'was': ['Fable 5.2 (44.2%)', 'GPT-6.2 Astra (33.1%)', 'Gemini 4 Neon (22.7%)'],
        'now': ['Fable 5.2 (44.2%)', 'Gemini 4 Neon (33.5%)', 'GPT-6.2 Astra (22.3%)'],
    }
    statuses = {
        'airo': healthy(recent_alerts=[shared_notice]),
        'eeai': healthy(recent_alerts=[shared_notice]),
        'rsi': healthy(recent_alerts=[shared_notice]),
    }
    code, text = run(statuses, '--alert', str(alert), '--link', 'https://example.invalid/run/99')
    assert code == 0
    assert text.count('panel: warning ensemble changed') == 1
    assert 'airo: warning' not in text
    assert 'eeai: warning' not in text
    assert 'rsi: warning' not in text
    assert '#### Warnings' in text
    assert (
        '- panel: warning ensemble changed at 2026-12-01 12:00 UTC '
        '(Was: Fable 5.2 (44.2%), GPT-6.2 Astra (33.1%), Gemini 4 Neon (22.7%) -> '
        'Now: Fable 5.2 (44.2%), Gemini 4 Neon (33.5%), GPT-6.2 Astra (22.3%))'
    ) in text

    payload = json.loads(alert.read_text())['text']
    assert payload == (
        ':warning: Dashboard status warning\n'
        '• panel: warning ensemble changed at 2026-12-01 12:00 UTC\n'
        '  Was: Fable 5.2 (44.2%), GPT-6.2 Astra (33.1%), Gemini 4 Neon (22.7%)\n'
        '  Now: Fable 5.2 (44.2%), Gemini 4 Neon (33.5%), GPT-6.2 Astra (22.3%)\n'
        '<https://example.invalid/run/99|Workflow run> · runbook: packages/ops/HANDOFF.md'
    )
    assert report.SLACK_ALERT_MENTION not in payload


def test_shared_panel_real_alert_deduplicates_once_and_tags_oncall(tmp_path):
    """Actionable shared `deployment: 'panel'` alerts (e.g. ECI fetch failed) page ONCE and tag on-call."""
    alert = tmp_path / 'alert.json'
    fetch_failed = {
        'at': '2026-12-01T12:00:00Z',
        'deployment': 'panel',
        'severity': 'notice',
        'title': 'ECI fetch failed',
    }
    statuses = {
        'airo': healthy(recent_alerts=[fetch_failed]),
        'eeai': healthy(recent_alerts=[fetch_failed]),
        'rsi': healthy(recent_alerts=[fetch_failed]),
    }
    code, text = run(statuses, '--alert', str(alert), '--link', 'https://example.invalid/run/100')
    assert code == 1
    assert text.count('panel: alert [notice] ECI fetch failed at 2026-12-01 12:00 UTC') == 1
    payload = json.loads(alert.read_text())['text']
    assert payload.startswith(f':rotating_light: Dashboard status check {report.SLACK_ALERT_MENTION}\n')
    assert payload.count('• panel: alert [notice] ECI fetch failed at 2026-12-01 12:00 UTC') == 1


def test_alert_state_deduplicates_all_warnings_and_alerts_across_overlapping_runs(tmp_path):
    """Uniform cross-run deduplication suppresses repeat warnings and alerts without altering exit code or summary."""
    t0 = datetime(2026, 12, 1, 16, 23, tzinfo=timezone.utc)
    alert = tmp_path / 'alert.json'
    state = tmp_path / 'alert-state.json'
    state_next = tmp_path / 'alert-state.next.json'

    unhealthy_svc = healthy_service(
        ok=False,
        units={
            **healthy_service()['units'],
            'fri-forecastd': {
                'unit': 'fri-forecastd.service', 'load_state': 'loaded',
                'active_state': 'inactive', 'sub_state': 'dead', 'restarts': 0, 'ok': False,
            },
        },
    )
    statuses = {
        'airo': healthy(
            recent_runs=[{
                'key': 'airo-20261201', 'job': 'airo', 'status': 'failed',
                'stage': 'publish FAILED', 'finished': '2026-12-01T15:30:00+00:00',
            }],
            recent_alerts=[
                {'at': '2026-12-01T15:45:00Z', 'deployment': 'airo', 'severity': 'notice',
                 'title': 'ECI trend needs attention'},
                {'at': '2026-12-01T16:17:00Z', 'deployment': 'panel', 'severity': 'notice',
                 'title': 'ensemble changed',
                 'was': ['Model A (60.0%)', 'Model B (40.0%)'],
                 'now': ['Model A (60.0%)', 'Model C (40.0%)']},
            ],
            forecast_service=unhealthy_svc,
        ),
    }

    # Run 1 (cold start, no state file): posts all alerts and warnings, saves opaque hashed state.
    code1, md1 = run(
        statuses, '--since-hours', '6', '--alert', str(alert),
        '--alert-state', str(state), '--alert-state-out', str(state_next),
        now=t0,
    )
    assert code1 == 1 and '**Needs attention.**' in md1 and '#### Warnings' in md1
    payload1 = json.loads(alert.read_text())['text']
    assert 'publish FAILED' in payload1
    assert 'ECI trend needs attention' in payload1
    assert 'ensemble changed' in payload1
    assert 'fri-forecastd.service inactive' in payload1
    saved_text = state_next.read_text()
    assert 'ensemble changed' not in saved_text and 'publish FAILED' not in saved_text
    saved1 = json.loads(saved_text)
    assert saved1['version'] == 1 and len(saved1['posted']) == 4
    state_next.replace(state)

    # Run 2 (+4h overlap): exit code & markdown stay identical, Slack payload suppressed & stale alert removed.
    t1 = t0 + timedelta(hours=4)
    code2, md2 = run(
        statuses, '--since-hours', '6', '--alert', str(alert),
        '--alert-state', str(state), '--alert-state-out', str(state_next),
        now=t1,
    )
    assert code2 == 1 and '**Needs attention.**' in md2 and '#### Warnings' in md2
    assert not alert.exists()
    # Original posted_at timestamps are preserved (never refreshed on suppression).
    assert json.loads(state_next.read_text()) == saved1
    state_next.replace(state)

    # Run 2b (+4h overlap + a brand-new warning): only the new warning posts (no repeat alert or on-call mention).
    statuses_with_new_warning = {
        'airo': {
            **statuses['airo'],
            'recent_alerts': [
                *statuses['airo']['recent_alerts'],
                {'at': '2026-12-01T20:10:00Z', 'deployment': 'panel', 'severity': 'notice',
                 'title': 'ensemble changed',
                 'was': ['Model A (60.0%)', 'Model C (40.0%)'],
                 'now': ['Model A (60.0%)', 'Model D (40.0%)']},
            ],
        },
    }
    code2b, _ = run(
        statuses_with_new_warning, '--since-hours', '6', '--alert', str(alert),
        '--alert-state', str(state), '--alert-state-out', str(state_next),
        now=t1,
    )
    assert code2b == 1
    payload2b = json.loads(alert.read_text())['text']
    assert payload2b.startswith(':warning: Dashboard status warning\n')
    assert report.SLACK_ALERT_MENTION not in payload2b
    assert '2026-12-01 20:10 UTC' in payload2b
    assert '16:17 UTC' not in payload2b and 'publish FAILED' not in payload2b
    state_next.replace(state)

    # Run 3 (+8h from Run 1): old timestamped events aged out of 6h window; ongoing service failure re-alerts.
    t2 = t0 + timedelta(hours=8)
    code3, _ = run(
        statuses, '--since-hours', '6', '--alert', str(alert),
        '--alert-state', str(state), '--alert-state-out', str(state_next),
        now=t2,
    )
    assert code3 == 1
    payload3 = json.loads(alert.read_text())['text']
    assert 'fri-forecastd.service inactive' in payload3
    assert 'publish FAILED' not in payload3 and 'ensemble changed' not in payload3


def test_alert_state_warning_only_overlap_and_delayed_run(tmp_path):
    """Delayed runs never miss a warning; overlapping follow-up suppresses it; later distinct event posts."""
    alert = tmp_path / 'alert.json'
    state = tmp_path / 'alert-state.json'
    state_next = tmp_path / 'alert-state.next.json'

    first_warning = {
        'at': '2026-12-01T16:17:00Z', 'deployment': 'panel', 'severity': 'notice',
        'title': 'ensemble changed',
        'was': ['Model A (55.0%)', 'Model B (45.0%)'],
        'now': ['Model A (55.0%)', 'Model C (45.0%)'],
    }
    # Delayed first run (almost 5h after event, still inside 6h lookback): must post.
    t_delayed = datetime(2026, 12, 1, 21, 10, tzinfo=timezone.utc)
    code, md = run(
        {'airo': healthy(recent_alerts=[first_warning])},
        '--since-hours', '6', '--alert', str(alert),
        '--alert-state', str(state), '--alert-state-out', str(state_next),
        now=t_delayed,
    )
    assert code == 0 and '#### Warnings' in md
    assert '16:17 UTC' in json.loads(alert.read_text())['text']
    state_next.replace(state)

    # Immediate follow-up manual run (30m later, still inside 6h lookback): suppressed, exit 0, markdown kept.
    code2, md2 = run(
        {'airo': healthy(recent_alerts=[first_warning])},
        '--since-hours', '6', '--alert', str(alert),
        '--alert-state', str(state), '--alert-state-out', str(state_next),
        now=t_delayed + timedelta(minutes=30),
    )
    assert code2 == 0 and '#### Warnings' in md2 and not alert.exists()


def test_alert_state_corrupt_future_dated_and_expired_entries_degrade_safely(tmp_path):
    """Missing, corrupt, wrong-version, or future-dated state never crashes or silences alerts."""
    alert = tmp_path / 'alert.json'
    state = tmp_path / 'alert-state.json'
    state_next = tmp_path / 'alert-state.next.json'
    warning_status = {
        'airo': healthy(recent_alerts=[{
            'at': '2026-12-01T12:00:00Z', 'deployment': 'panel', 'severity': 'notice',
            'title': 'ensemble changed',
        }]),
    }

    for corrupt in (
        '',
        '{not valid json',
        '[]',
        json.dumps({'version': 99, 'posted': {}}),
        json.dumps({'version': 1, 'posted': ['not-a-dict']}),
        json.dumps({
            'version': 1,
            'posted': {
                'not-a-sha256': NOW.isoformat(),
                '0' * 64: 'not-a-timestamp',
                # Future-dated digest for this exact warning must not permanently silence it.
                report.slack_item_key('panel: warning ensemble changed at 2026-12-01 12:00 UTC'): '2099-01-01T00:00:00+00:00',
            },
        }),
    ):
        state.write_text(corrupt, encoding='utf-8')
        if alert.exists():
            alert.unlink()
        code, _ = run(
            warning_status, '--since-hours', '6', '--alert', str(alert),
            '--alert-state', str(state), '--alert-state-out', str(state_next),
            now=NOW,
        )
        assert code == 0 and alert.exists()
        assert 'ensemble changed' in json.loads(alert.read_text())['text']

    # Stale entries older than retention are pruned on write.
    stale_key = 'a' * 64
    recent_key = 'b' * 64
    state.write_text(json.dumps({
        'version': 1,
        'posted': {
            stale_key: (NOW - timedelta(hours=72)).isoformat(),
            recent_key: (NOW - timedelta(hours=2)).isoformat(),
        },
    }), encoding='utf-8')
    run(
        warning_status, '--since-hours', '6', '--alert', str(alert),
        '--alert-state', str(state), '--alert-state-out', str(state_next),
        now=NOW,
    )
    pruned = json.loads(state_next.read_text())['posted']
    assert stale_key not in pruned and recent_key in pruned
