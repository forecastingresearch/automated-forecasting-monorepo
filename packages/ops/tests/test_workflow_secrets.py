"""Where the dashboard workflows' secrets live.

The repository is public. Every secret is a secret of a `main`-only GitHub
environment, so a workflow on another branch can read none of them. These
tests hold the workflows and the runbook to that placement; the environments'
own rules are GitHub settings and are checked by the commands in HANDOFF.md.
"""
import json
import os
import re
import subprocess
import textwrap
from pathlib import Path

import pytest

OPS = Path(__file__).parents[1]
WORKFLOWS = OPS.parents[1] / '.github' / 'workflows'
HANDOFF = (OPS / 'HANDOFF.md').read_text()
SECRET = re.compile(r'\bsecrets\s*(?:\.\s*(\w+)|\[)')

ROUTE = {
    'DASHBOARD_DEPLOY_HOST',
    'DASHBOARD_DEPLOY_KNOWN_HOSTS',
    'GCP_WIF_PROVIDER',
    'GCP_SERVICE_ACCOUNT',
    'GCP_PROJECT',
    'GCP_ZONE',
    'GCP_INSTANCE',
    'TS_OAUTH_CLIENT_ID',
    'TS_OAUTH_SECRET',
}
PLACEMENT = {
    'production': ROUTE | {'DASHBOARD_DEPLOY_SSH_KEY'},
    'production-status': ROUTE | {
        'DASHBOARD_STATUS_SSH_KEY',
        'DASHBOARD_OPS_SLACK_WEBHOOK',
    },
}
# (workflow, job) -> environment. A job not listed here must not read a secret.
JOBS = {
    ('forecast-operator.yml', 'observer'): 'production-status',
    ('forecast-operator.yml', 'operator'): 'production',
    ('dashboard-deploy.yml', 'deploy'): 'production',
    ('dashboard-rollback.yml', 'rollback'): 'production',
    ('dashboard-probe.yml', 'probe'): 'production',
    ('dashboard-status.yml', 'status'): 'production-status',
}


def code(text):
    """The workflow without its comment lines, which may name secrets freely."""
    return '\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('#')) + '\n'


def parts(name):
    """(everything above `jobs:`, {job id: that job's text}). The files use two-space indentation."""
    top, jobs = code((WORKFLOWS / name).read_text()).split('\njobs:\n')
    blocks = re.split(r'^  ([\w-]+):\n', jobs, flags=re.M)
    assert not blocks[0].strip()
    return top, dict(zip(blocks[1::2], blocks[2::2]))


def secrets_in(text):
    """Secret names the text reads; None stands for a computed name such as secrets[...]."""
    return {match.group(1) for match in SECRET.finditer(text)}


def environment(job):
    assert 'environment:\n' not in job, 'write the environment as one line so this test can read it'
    found = re.findall(r'^    environment: (.*)$', job, re.M)
    assert len(found) <= 1
    return found[0].strip() if found else None


def all_jobs():
    for path in sorted(WORKFLOWS.glob('*.y*ml')):
        for job_id, job in parts(path.name)[1].items():
            yield path.name, job_id, job


def test_only_the_listed_environment_jobs_read_secrets():
    readers = {(name, job_id): environment(job) for name, job_id, job in all_jobs() if secrets_in(job)}
    assert readers == JOBS


def test_nothing_outside_a_job_reads_a_secret():
    for path in sorted(WORKFLOWS.glob('*.y*ml')):
        assert not secrets_in(parts(path.name)[0]), f'{path.name}: workflow-level env or run-name would expose a secret to every job'


@pytest.mark.parametrize('name, job_id', JOBS)
def test_job_reads_only_secrets_its_environment_holds(name, job_id):
    job = parts(name)[1][job_id]
    used = secrets_in(job)
    held = PLACEMENT[JOBS[name, job_id]]
    if name == 'forecast-operator.yml':
        held = {key for key in ROUTE if key.startswith('GCP_')} | {
            'DASHBOARD_DEPLOY_KNOWN_HOSTS',
            'FORECAST_OBSERVER_KEY' if job_id == 'observer' else 'FORECAST_OPERATOR_KEY',
        }
        assert used == held
    assert None not in used, 'a computed secret name cannot be checked against the environment'
    assert used <= held, f'{sorted(used - held)} would be empty or would need a repository secret'
    # No inherited or wholesale access.
    assert 'secrets: inherit' not in (WORKFLOWS / name).read_text()
    assert 'toJSON(secrets)' not in (WORKFLOWS / name).read_text().replace(' ', '')


def test_status_environment_cannot_change_production():
    # No reviewers guard production-status, so the deploy key must never be read through it.
    assert 'DASHBOARD_DEPLOY_SSH_KEY' not in PLACEMENT['production-status']
    assert 'DASHBOARD_DEPLOY_SSH_KEY' not in (WORKFLOWS / 'dashboard-status.yml').read_text()
    for name in ('dashboard-deploy.yml', 'dashboard-rollback.yml', 'dashboard-probe.yml'):
        text = (WORKFLOWS / name).read_text()
        assert 'DASHBOARD_STATUS_SSH_KEY' not in text and 'production-status' not in text.split('\non:\n')[1]


def test_environment_names_are_fixed_strings():
    # An expression here could let a dispatch input choose an unprotected environment.
    for name, job_id, job in all_jobs():
        value = environment(job)
        assert value is None or re.fullmatch(r'[a-z-]+', value), f'{name}:{job_id}'


def status_script(name):
    try:
        import yaml
    except ImportError:
        pass
    else:
        workflow = yaml.safe_load((WORKFLOWS / 'dashboard-status.yml').read_text())
        return next(step['run'] for step in workflow['jobs']['status']['steps'] if step.get('name') == name)
    job = parts('dashboard-status.yml')[1]['status']
    step = job.split(f'\n      - name: {name}\n')[1].split('\n      - ')[0]
    return textwrap.dedent(step.split('        run: |\n')[1])


@pytest.mark.parametrize('event', ['schedule', 'workflow_dispatch'])
def test_missing_status_configuration_fails_before_connecting(tmp_path, event):
    job = parts('dashboard-status.yml')[1]['status']
    head, *steps = job.split('\n      - ')
    first = steps[0]
    assert first.startswith('name: configured?\n') and 'id: configured\n' in first and 'uses:' not in first
    for variable in (
        'GATE_SSH_KEY',
        'GATE_HOST',
        'GATE_KNOWN_HOSTS',
        'GCP_WIF_PROVIDER',
        'GCP_SERVICE_ACCOUNT',
        'GCP_PROJECT',
        'GCP_ZONE',
        'GCP_INSTANCE',
        'TS_OAUTH_CLIENT_ID',
        'TS_OAUTH_SECRET',
    ):
        assert f'[ -n "${variable}" ]' in first
    output = tmp_path / 'outputs'
    done = subprocess.run(['bash', '-e', '-c', status_script('configured?')], cwd=tmp_path,
                          env={'GITHUB_EVENT_NAME': event, 'GITHUB_OUTPUT': str(output), 'SINCE_HOURS': '6'},
                          capture_output=True, text=True)
    assert done.returncode == 1 and '::error::' in done.stdout
    assert not output.exists() or 'ready=true' not in output.read_text()
    assert len(steps) > 4
    for step in steps[1:]:
        condition = re.search(r'^        if: (.*)$', step, re.M)
        assert condition, step.splitlines()[0]
        assert "steps.configured.outputs.ready == 'true'" in condition.group(1) or 'failure()' in condition.group(1)
    # The environment has no reviewers to wait for, and the job must end before the next run.
    assert int(re.search(r'^    timeout-minutes: (\d+)$', head, re.M).group(1)) <= 30


def setup_commands():
    section = HANDOFF[HANDOFF.index('### 6. Configure GitHub'):HANDOFF.index('### Rotating or revoking a key')]
    return section, [line for block in re.findall(r'```sh\n(.*?)```', section, re.S) for line in block.splitlines()]


def test_runbook_stores_every_secret_in_its_environment_and_none_in_the_repository():
    _, lines = setup_commands()
    stored = {env: set() for env in PLACEMENT}
    for line in lines:
        if line.startswith('gh secret set '):
            match = re.search(r'gh secret set (\w+)\s+--repo "\$R" --env (\S+)', line)
            assert match, f'repository-level secret in the runbook: {line}'
            stored[match.group(2)].add(match.group(1))
    assert stored == PLACEMENT


def test_runbook_restricts_both_environments_to_main_before_storing_secrets():
    section, lines = setup_commands()
    text = '\n'.join(lines)
    for env in PLACEMENT:
        put = f'gh api -X PUT "repos/$R/environments/{env}"'
        policy = f'gh api -X POST "repos/$R/environments/{env}/deployment-branch-policies" -f name=main -f type=branch'
        first_secret = re.search(rf'gh secret set .* --env {env}( |$)', text, re.M)
        assert put in text and policy in text and first_secret
        assert text.index(put) < text.index(policy) < first_secret.start()
    assert text.count('"custom_branch_policies": true') == 2 and '"protected_branches": false' in text
    production, status = re.findall(r'--input - <<\'?EOF\'?\n(.*?)\nEOF', text, re.S)
    assert '"prevent_self_review": false' in production and '$OWNER_ID' in production and '$COWORKER_ID' in production
    assert '"reviewers": []' in status and '"wait_timer": 0' in status
    assert 'gh secret list --repo "$R"\n' in text + '\n'
    assert 'Deployments' in section and 'every four hours' in section


# The environments release their secrets to whatever is on `main`, so the
# runbook must also make a pull request with passing tests the only way there.

def ci_check_names():
    """The check names test.yml reports on a pull request, read from the workflow."""
    top, jobs = parts('test.yml')
    assert re.search(r'^on:\n  pull_request:\n', top, re.M), 'required checks must run on every pull request, unfiltered'
    names = set()
    for job_id, job in jobs.items():
        name = re.search(r'^    name: (.*)$', job, re.M)
        if not name:
            names.add(job_id)
            continue
        template = name.group(1).strip()
        keys = re.findall(r'\$\{\{ matrix\.([\w-]+) \}\}', template)
        assert len(keys) <= 1, 'extend this test for a second matrix dimension'
        if not keys:
            names.add(template)
            continue
        values = re.search(rf'^        {keys[0]}: \[(.*)\]$', job, re.M)
        assert values, f'{job_id}: matrix values not on one line'
        for value in values.group(1).split(','):
            names.add(template.replace('${{ matrix.%s }}' % keys[0], value.strip().strip('"\'')))
    return names


def ruleset():
    _, lines = setup_commands()
    text = '\n'.join(lines)
    command = 'gh api -X POST "repos/$R/rulesets" --input - <<\'JSON\'\n'
    assert text.count(command) == 1, 'one ruleset command, with a quoted heredoc so the shell expands nothing in it'
    body = text.split(command)[1].split('\nJSON\n')[0]
    return text, json.loads(body)


def test_runbook_ruleset_requires_a_pull_request_and_blocks_pushes_to_main():
    _, body = ruleset()
    assert body['target'] == 'branch' and body['enforcement'] == 'active'
    assert body['conditions'] == {'ref_name': {'include': ['refs/heads/main'], 'exclude': []}}
    # Nobody is exempt, admins and agents included.
    assert body['bypass_actors'] == []
    rules = {rule['type']: rule.get('parameters') for rule in body['rules']}
    assert len(rules) == len(body['rules'])
    assert set(rules) == {'deletion', 'non_fast_forward', 'pull_request', 'required_status_checks'}
    # Every parameter the REST API requires for the rule, and no more.
    assert rules['pull_request'] == {
        'required_approving_review_count': 0,
        'dismiss_stale_reviews_on_push': False,
        'require_code_owner_review': False,
        'require_last_push_approval': False,
        'required_review_thread_resolution': False,
    }
    assert rules['deletion'] is None and rules['non_fast_forward'] is None


def test_runbook_ruleset_requires_exactly_the_checks_test_yml_reports():
    _, body = ruleset()
    checks = next(rule for rule in body['rules'] if rule['type'] == 'required_status_checks')['parameters']
    assert set(checks) == {'strict_required_status_checks_policy', 'required_status_checks'}
    required = checks['required_status_checks']
    names = [check['context'] for check in required]
    # A name test.yml never reports would block every pull request; a job left out would not gate merges.
    assert sorted(names) == sorted(ci_check_names())
    assert ci_check_names() == {'test (py3.11)', 'test (py3.12)', 'test (py3.13)', 'reproduce'}
    # Only GitHub Actions' own result counts, not a status of the same name from elsewhere.
    assert all(check == {'context': check['context'], 'integration_id': 15368} for check in required)


def test_runbook_protects_main_before_storing_secrets_and_checks_it():
    text, _ = ruleset()
    first_secret = text.index('gh secret set ')
    create = text.index('gh api -X POST "repos/$R/rulesets"')
    verify = text.index('gh api "repos/$R/rules/branches/main" --jq \'[.[].type] | sort\'')
    assert text.index('R=forecastingresearch/automated-forecasting-monorepo') < create < verify < first_secret
    assert create < text.index('gh api -X PUT "repos/$R/environments/production"')
    checklist = HANDOFF[HANDOFF.index('## Before the operator goes on leave'):]
    assert re.search(r'- \[ \] The `main` ruleset is active: `gh api "repos/\$R/rules/branches/main"', checklist)
    for rule in ('deletion', 'non_fast_forward', 'pull_request', 'required_status_checks'):
        assert f'`{rule}`' in checklist
    risks = HANDOFF[HANDOFF.index('#### Where the secrets live, and what that risks'):HANDOFF.index('### Rotating or revoking')]
    assert 'The `main` ruleset from 6a' in risks and 'does not require a second person' in risks


def test_probe_spends_money_so_it_waits_for_production_approval_and_prints_only_the_checked_line():
    text = (WORKFLOWS / 'dashboard-probe.yml').read_text()
    top, jobs = parts('dashboard-probe.yml')
    job = jobs['probe']
    assert environment(job) == 'production' and re.search(r'^on:\n  workflow_dispatch:\n', top, re.M)
    assert 'schedule' not in top and 'pull_request' not in top and 'push:' not in top
    # Its own queue: GitHub keeps one waiting run per group, and a probe must not displace a deploy.
    assert 'group: dashboard-probe\n' in top and 'dashboard-production-' not in top
    rollback = (WORKFLOWS / 'dashboard-rollback.yml').read_text()
    for pinned in re.findall(r'uses: \S+@[0-9a-f]{40} # v[\d.]+', rollback):
        assert pinned in text
    assert len(re.findall(r'^\s+(?:- )?uses: ', code(text), re.M)) == 4 and 'packages/ops/gate_wait.sh' in job
    assert 'refs/heads/main' in job
    # One gate call, captured to a file; the only output read back is gate_result.py's line.
    assert job.count('packages/ops/gate_ssh.sh') == 1
    assert 'packages/ops/gate_ssh.sh "${request[@]}" > "$RUNNER_TEMP/gate.out" 2>&1' in job
    assert 'gate_result.py --verb probe' in job
    assert re.findall(r'\bcat (\S+)', job) == ['result.md', 'result.md)"']
    assert 'upload-artifact' not in text and 'set -x' not in text
    # The dispatch inputs reach the shell only as environment variables, each checked against fixed values.
    assert set(re.findall(r'\$\{\{ *inputs\.(\w+)', job.split('    steps:\n')[1])) == set()
    assert 'case "$DASHBOARD" in airo|eeai|rsi)' in job and 'case "$DRY_RUN" in true|false)' in job


@pytest.mark.parametrize('status, expected_code, expected_text, expect_mention', [
    ('', 1, 'all: status unavailable', True),
    ('{"airo":{"storage":{"healthy":false}}}', 1, 'airo: storage unhealthy', True),
    (
        json.dumps({
            'airo': {
                'storage': {'healthy': True},
                'forecast_service': {
                    'ok': False,
                    'units': {
                        'fri-forecastd': {'unit': 'fri-forecastd.service', 'load_state': 'loaded', 'active_state': 'inactive', 'sub_state': 'dead', 'ok': False},
                        'fri-forecast-worker': {'unit': 'fri-forecast-worker.service', 'load_state': 'loaded', 'active_state': 'active', 'sub_state': 'running', 'ok': True},
                        'cloudflared': {'unit': 'cloudflared-forecastd.service', 'load_state': 'loaded', 'active_state': 'active', 'sub_state': 'running', 'ok': True},
                    },
                    'health_endpoint': {'ok': False, 'http_status': None, 'reason': 'connection_failed'},
                    'queue': {'ok': True, 'integrity_ok': True, 'reason': 'ok', 'queued': 0, 'running': 0, 'pending_approval': 0, 'stalled_queued': 0, 'stalled_running': 0, 'dead_worker_running': 0},
                },
            },
        }),
        1,
        'forecast-service: alert [page] fri-forecastd.service inactive',
        True,
    ),
    (
        json.dumps({
            'airo': {
                'storage': {'healthy': True},
                'recent_alerts': [{
                    'at': '2099-01-01T00:00:00Z',
                    'deployment': 'airo',
                    'severity': 'notice',
                    'title': 'ensemble changed',
                    'was': ['Model A (55.0%)', 'Model B (45.0%)'],
                    'now': ['Model B (52.0%)', 'Model A (48.0%)'],
                }],
            },
        }),
        0,
        'Was: Model A (55.0%), Model B (45.0%)\n  Now: Model B (52.0%), Model A (48.0%)',
        False,
    ),
    ('{"airo":{"storage":{"healthy":true}}}', 0, None, False),
])
def test_dashboard_status_exposes_failures_to_poller_without_push(tmp_path, status, expected_code, expected_text, expect_mention):
    text = (WORKFLOWS / 'dashboard-status.yml').read_text()
    assert 'ntfy' not in code(text).lower()
    assert 'continue-on-error' not in code(text)
    assert "if: (success() || failure()) && steps.configured.outputs.ready == 'true' && (steps.status.outcome == 'failure' || steps.status.outcome == 'success')" in text
    assert code(text).count('curl ') == 1 and '"$SLACK_WEBHOOK"' in status_script('alert')

    # Run the actual status step and report against a fake gate. Only a
    # sanitized report should reach the failed-step log and Actions summary.
    ops = tmp_path / 'packages/ops'
    ops.mkdir(parents=True)
    (ops / 'status_report.py').symlink_to(OPS / 'status_report.py')
    gate = ops / 'gate_ssh.sh'
    gate.write_text('#!/bin/sh\necho private-diagnostic >&2\nprintf %s "$STATUS"\n[ -n "$STATUS" ]\n')
    gate.chmod(0o755)
    curl = tmp_path / 'curl'
    curl.write_text('#!/bin/sh\nprintf "%s\\n" "$@" >> calls\n')
    curl.chmod(0o755)
    summary = tmp_path / 'summary'
    env = {'PATH': f'{tmp_path}:{os.environ["PATH"]}', 'STATUS': status,
           'RUNNER_TEMP': str(tmp_path), 'GITHUB_STEP_SUMMARY': str(summary),
           'SINCE_HOURS': '6', 'RUN_URL': 'https://example.invalid/42'}

    def run(step, **extra):
        return subprocess.run(['bash', '-e', '-c', status_script(step)], env={**env, **extra},
                              cwd=tmp_path, capture_output=True, text=True)

    done = run('status')
    assert done.returncode == expected_code
    assert summary.read_text() in done.stdout
    assert 'private-diagnostic' not in done.stdout + done.stderr
    assert not (tmp_path / 'calls').exists()
    outcome = 'failure' if expected_code else 'success'
    if expected_text:
        if expected_code:
            assert '**Needs attention.**' in done.stdout and f'- {expected_text}' in done.stdout
        else:
            assert '**Needs attention.**' not in done.stdout and '#### Warnings' in done.stdout
        assert run('alert', STATUS_OUTCOME=outcome).returncode == 0
        assert not (tmp_path / 'calls').exists()
        webhook = 'https://example.invalid/slack'
        assert run('alert', STATUS_OUTCOME=outcome, SLACK_WEBHOOK=webhook).returncode == 0
        assert (tmp_path / 'calls').read_text().splitlines()[-2:] == ['@alert.json', webhook]
        payload = json.loads((tmp_path / 'alert.json').read_text())['text']
        assert expected_text in payload
        assert ('<@U0BCNDLG9A7>' in payload) is expect_mention
        assert (':rotating_light:' in payload) is expect_mention
        assert (':warning:' in payload) is (not expect_mention)
    else:
        assert not (tmp_path / 'alert.json').exists()
        assert run('alert', STATUS_OUTCOME=outcome, SLACK_WEBHOOK='https://example.invalid/slack').returncode == 0
        assert not (tmp_path / 'calls').exists()


def test_dashboard_status_alert_fallback_tags_oncall_when_status_fails_without_alert_file(tmp_path):
    curl = tmp_path / 'curl'
    curl.write_text('#!/bin/sh\nprintf "%s\\n" "$@" >> calls\n')
    curl.chmod(0o755)
    webhook = 'https://example.invalid/slack'
    env = {
        'PATH': f'{tmp_path}:{os.environ["PATH"]}',
        'STATUS_OUTCOME': 'failure',
        'SLACK_WEBHOOK': webhook,
        'RUN_URL': 'https://example.invalid/99',
    }
    done = subprocess.run(['bash', '-e', '-c', status_script('alert')], env=env, cwd=tmp_path, capture_output=True, text=True)
    assert done.returncode == 0
    assert (tmp_path / 'calls').read_text().splitlines()[-2:] == ['@alert.json', webhook]
    payload = json.loads((tmp_path / 'alert.json').read_text())['text']
    assert ':rotating_light:' in payload and '<@U0BCNDLG9A7>' in payload and 'https://example.invalid/99' in payload


@pytest.mark.parametrize('status, expected_code', [
    ('{"airo":{"storage":{"healthy":false}}}', 1),
    (
        json.dumps({
            'airo': {
                'storage': {'healthy': True},
                'recent_alerts': [{
                    'at': '2099-01-01T00:00:00Z',
                    'deployment': 'panel',
                    'severity': 'notice',
                    'title': 'ensemble changed',
                }],
            },
        }),
        0,
    ),
])
def test_dashboard_status_workflow_deduplicates_slack_and_only_saves_after_post(tmp_path, status, expected_code):
    text = (WORKFLOWS / 'dashboard-status.yml').read_text()
    restore = re.findall(r'uses: actions/cache/restore@[0-9a-f]{40} # v\d+\.\d+\.\d+\n', text)
    save = re.findall(r'uses: actions/cache/save@[0-9a-f]{40} # v\d+\.\d+\.\d+\n', text)
    assert len(restore) == 1 and len(save) == 1
    assert text.index(restore[0]) < text.index('- name: status') < text.index('- name: alert') < text.index(save[0])
    assert "steps.alert.outcome == 'success' && steps.alert.outputs.save_state == 'true'" in text

    ops = tmp_path / 'packages/ops'
    ops.mkdir(parents=True)
    (ops / 'status_report.py').symlink_to(OPS / 'status_report.py')
    gate = ops / 'gate_ssh.sh'
    gate.write_text('#!/bin/sh\nprintf %s "$STATUS"\n')
    gate.chmod(0o755)
    curl = tmp_path / 'curl'
    curl.write_text('#!/bin/sh\n[ "${CURL_FAIL:-0}" = "1" ] && exit 22\nprintf "%s\\n" "$@" >> calls\n')
    curl.chmod(0o755)
    summary = tmp_path / 'summary'
    gh_out = tmp_path / 'github_output'
    webhook = 'https://example.invalid/slack'
    env = {
        'PATH': f'{tmp_path}:{os.environ["PATH"]}',
        'STATUS': status,
        'RUNNER_TEMP': str(tmp_path),
        'GITHUB_STEP_SUMMARY': str(summary),
        'GITHUB_OUTPUT': str(gh_out),
        'SINCE_HOURS': '6',
        'RUN_URL': 'https://example.invalid/42',
        'SLACK_WEBHOOK': webhook,
    }
    outcome = 'failure' if expected_code else 'success'

    def run(step, **extra):
        return subprocess.run(['bash', '-e', '-c', status_script(step)], env={**env, **extra},
                              cwd=tmp_path, capture_output=True, text=True)

    # Run 1: Slack POST fails -> state is NOT promoted and save_state is NOT emitted (so next run retries).
    assert run('status').returncode == expected_code
    assert run('alert', STATUS_OUTCOME=outcome, CURL_FAIL='1').returncode != 0
    assert not (tmp_path / 'alert-state.json').exists()
    assert not gh_out.exists() or 'save_state=true' not in gh_out.read_text()

    # Run 1 retry: Slack POST succeeds -> promotes alert-state.json and signals cache save.
    assert run('alert', STATUS_OUTCOME=outcome).returncode == 0
    assert (tmp_path / 'calls').read_text().splitlines() == ['-sS', '--fail', '--max-time', '20', '-X', 'POST',
                                                            '-H', 'Content-Type: application/json', '--data',
                                                            '@alert.json', webhook]
    assert (tmp_path / 'alert-state.json').exists()
    assert 'save_state=true' in gh_out.read_text()

    # Run 2 (overlapping check with restored state): preserves exit code, suppresses Slack & crash fallback.
    gh_out.write_text('')
    (tmp_path / 'calls').unlink()
    assert run('status').returncode == expected_code
    assert not (tmp_path / 'alert.json').exists()
    assert (tmp_path / 'alert-state.next.json').exists()
    assert run('alert', STATUS_OUTCOME=outcome).returncode == 0
    assert not (tmp_path / 'calls').exists()
    assert 'save_state=true' not in gh_out.read_text()
