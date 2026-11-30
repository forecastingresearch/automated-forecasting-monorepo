"""Publication freshness, failure notices, and reference-fit regression."""
import csv
import json
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pytest
from redlines import eci_trend as trend


def snapshot(tmp_path):
    path = tmp_path / 'epoch_capabilities_index_2026-11-25.csv'
    with path.open('w', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['Model', 'Display name', 'eci', 'date', 'Country (of organization)'])
        for i, (day, score) in enumerate([('2024-03-01', 100), ('2024-04-01', 101),
            ('2024-05-01', 102), ('2024-06-01', 103), ('2024-07-01', 105),
            ('2024-08-01', 107), ('2024-08-01', 106)]):
            writer.writerow([f'm{i}', 'Claude Fable 5' if i == 3 else f'm{i}', score, day, trend.eci.US])
    return path


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(trend, 'CACHE', tmp_path / 'curve.json')
    monkeypatch.setattr(trend, 'STATUS', tmp_path / 'status.json')
    from fri_forecaster import alert
    sender = Mock(return_value=1)
    monkeypatch.setattr(alert, 'send', sender)
    return sender


def test_named_break_and_same_day_maximum(tmp_path):
    path = snapshot(tmp_path)
    result = trend.project(path, date(2026, 11, 25), date(2026, 11, 25), samples=100)
    assert len(trend.frontier(path)) == 6
    assert result['fit']['breakpoint'] == 'Claude Fable 5'
    assert result['fit']['anchor']['score'] == 107
    assert result['fit']['pts_per_year'] == 23.9
    assert all(row['p25'] <= row['p50'] <= row['p75'] for row in result['daily'])
    assert result == trend.project(path, date(2026, 11, 25), date(2026, 11, 25), samples=100)


@pytest.mark.parametrize('day', [date(2026, 11, 23), date(2026, 11, 26), date(2026, 11, 29)])
def test_refresh_on_any_publication_day(tmp_path, monkeypatch, runtime, day):
    path = snapshot(tmp_path)
    monkeypatch.setattr(trend.eci, 'latest', lambda: (date(2026, 11, 20), path))
    fetch = Mock(return_value=path)
    monkeypatch.setattr(trend.eci, 'fetch', fetch)
    monkeypatch.setattr(trend, 'project', lambda p, stamp, now: {'snapshot': stamp.isoformat()})
    status = trend.refresh(today=day)
    fetch.assert_called_once_with(today=day)
    assert status['problems'] == []
    assert json.loads(trend.CACHE.read_text())['snapshot'] == day.isoformat()
    runtime.assert_not_called()


def test_failed_refresh_preserves_last_curve_and_alerts_once(tmp_path, monkeypatch, runtime):
    trend.CACHE.write_text('{"old":true}')
    monkeypatch.setattr(trend.eci, 'latest', Mock(side_effect=ValueError('bad data')))
    first = trend.refresh(today=date(2026, 11, 25))
    trend.refresh(today=date(2026, 11, 26))
    assert json.loads(trend.CACHE.read_text()) == {'old': True}
    assert first['refreshError'] == 'ValueError'
    assert 'retaining last good curve' in first['problems'][0]
    assert runtime.call_count == 1


def test_one_notice_per_failure_episode_then_again_after_recovery(tmp_path, monkeypatch, runtime):
    path = snapshot(tmp_path)
    monkeypatch.setattr(trend, 'project', lambda *args: {'ok': True})
    broken, working = Mock(side_effect=ValueError('bad data')), lambda: (date(2026, 11, 27), path)
    for day, latest in ((25, broken), (26, broken), (27, working), (28, broken)):
        monkeypatch.setattr(trend.eci, 'latest', latest)
        monkeypatch.setattr(trend.eci, 'fetch', lambda today: path)
        status = trend.refresh(today=date(2026, 11, day))
    assert status['problems'] == [trend.REFRESH_FAILED]
    assert runtime.call_count == 2
    runtime.assert_called_with('airo', 'ECI trend needs attention', trend.REFRESH_FAILED, severity='notice')


def test_changed_epoch_columns_fail_the_refresh_and_alert(tmp_path, monkeypatch, runtime):
    path = tmp_path / 'epoch_capabilities_index_2026-11-25.csv'
    path.write_text('name,score,released\nm0,100,2024-03-01\n')
    monkeypatch.setattr(trend.eci, 'latest', lambda: (date(2026, 11, 25), path))
    status = trend.refresh(today=date(2026, 11, 25))
    assert status['refreshError'] == 'ValueError' and not trend.CACHE.exists()
    assert trend.freshness(TREND, status)['problems'] == [trend.REFRESH_FAILED]
    runtime.assert_called_once()


TREND = {'source': {'commit': trend.COMMIT, 'retrieved': '2026-11-25'}}
# What the retired daily upstream monitor left in the runtime status file.
LEGACY_STATUS = {'refreshedAt': '2026-11-29', 'checkedAt': '2026-11-30', 'attemptedAt': '2026-11-30',
                 'upstream': {'commit': 'a' * 40, 'reviewRequired': True},
                 'problems': ['Upstream code changed; review required'],
                 'alerted': 'Upstream code changed; review required' + 'a' * 40}


def test_unreviewed_upstream_change_never_marks_the_curve_stale():
    assert trend.freshness(TREND, LEGACY_STATUS)['problems'] == []
    assert trend.freshness(TREND, {**LEGACY_STATUS, 'checkError': 'URLError',
                                   'problems': ['Upstream check failed']})['problems'] == []
    assert trend.freshness(TREND, {**LEGACY_STATUS, 'refreshError': 'OSError'})['problems'] == [trend.REFRESH_FAILED]


def test_refresh_drops_the_retired_monitor_fields_without_alerting(tmp_path, monkeypatch, runtime):
    trend.STATUS.write_text(json.dumps(LEGACY_STATUS))
    path = snapshot(tmp_path)
    monkeypatch.setattr(trend.eci, 'latest', lambda: (date(2026, 12, 1), path))
    monkeypatch.setattr(trend, 'project', lambda *args: {'ok': True})
    status = trend.refresh(today=date(2026, 12, 1))
    assert status == {'attemptedAt': '2026-12-01', 'refreshedAt': '2026-12-01', 'problems': []}
    assert json.loads(trend.STATUS.read_text()) == status
    runtime.assert_not_called()


def test_refresh_makes_no_upstream_request(tmp_path, monkeypatch, runtime):
    import urllib.request
    monkeypatch.setattr(urllib.request, 'urlopen', Mock(side_effect=AssertionError('network')))
    path = snapshot(tmp_path)
    monkeypatch.setattr(trend.eci, 'latest', lambda: (date(2026, 12, 1), path))
    assert trend.refresh(today=date(2026, 12, 1))['problems'] == []
    assert json.loads(trend.CACHE.read_text())['source']['commit'] == trend.COMMIT


def test_recovery_clears_error_and_allows_future_alert(monkeypatch, runtime, tmp_path):
    trend.STATUS.write_text(json.dumps({'refreshError': 'OSError', 'problems': ['failed'], 'alerted': 'failed'}))
    path = snapshot(tmp_path)
    monkeypatch.setattr(trend.eci, 'latest', lambda: (date.today(), path))
    monkeypatch.setattr(trend, 'project', lambda *args: {'ok': True})
    status = trend.refresh(today=date.today())
    assert not status['problems']
    assert 'refreshError' not in status and 'alerted' not in status
