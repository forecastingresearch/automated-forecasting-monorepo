"""Where the dashboard workflows' secrets live.

The repository is public. Every secret is a secret of a `main`-only GitHub
environment, so a workflow on another branch can read none of them. These
tests hold the workflows and the runbook to that placement; the environments'
own rules are GitHub settings and are checked by the commands in HANDOFF.md.
"""
import json
import re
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
        'DASHBOARD_DEADMAN_NTFY_URL',
        'DASHBOARD_DEADMAN_NTFY_TOKEN',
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


def test_scheduled_status_stays_inert_until_the_environment_is_configured():
    job = parts('dashboard-status.yml')[1]['status']
    head, *steps = job.split('\n      - ')
    first = steps[0]
    assert first.startswith('name: configured?\n') and 'id: configured\n' in first and 'uses:' not in first
    # An empty or newly created environment gives empty strings: skip on schedule, fail on a manual run.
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
    assert first.index('"$GITHUB_EVENT_NAME" = schedule') < first.index('ready=false') < first.index('exit 1')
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


def test_dashboard_status_workflow_yaml_and_deadman_step(tmp_path):
    import os
    import subprocess
    import textwrap

    text = (WORKFLOWS / 'dashboard-status.yml').read_text(encoding='utf-8')
    try:
        import yaml
    except ImportError:
        yaml = None
    if yaml is not None:
        parsed = yaml.safe_load(text)
        assert isinstance(parsed, dict) and 'jobs' in parsed
        steps = parsed['jobs']['status']['steps']
        deadman = next(step for step in steps if step.get('name') == 'dead-man alert')
        script = deadman['run']
        assert deadman['env']['DEADMAN_NTFY_URL'] == '${{ secrets.DASHBOARD_DEADMAN_NTFY_URL }}'
        assert deadman['env']['DEADMAN_NTFY_TOKEN'] == '${{ secrets.DASHBOARD_DEADMAN_NTFY_TOKEN }}'
    else:
        job = parts('dashboard-status.yml')[1]['status']
        deadman_block = job.split('\n      - name: dead-man alert\n')[1]
        script = textwrap.dedent(deadman_block.split('        run: |\n', 1)[1])

    # Stub curl to record calls without network access.
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    curl_log = tmp_path / 'curl.log'
    curl_stub = bin_dir / 'curl'
    curl_stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{curl_log}"\nprintf -- "---\\n" >> "{curl_log}"\n', encoding='utf-8')
    curl_stub.chmod(0o755)

    def invoke(status_md, *, url='https://ntfy.invalid/deadman', token='', outcome='failure'):
        curl_log.unlink(missing_ok=True)
        work = tmp_path / 'work'
        work.mkdir(exist_ok=True)
        md_file = work / 'status.md'
        md_file.unlink(missing_ok=True)
        if status_md is not None:
            md_file.write_text(status_md, encoding='utf-8')
        env = {
            **os.environ,
            'PATH': f'{bin_dir}:{os.environ["PATH"]}',
            'DEADMAN_NTFY_URL': url,
            'DEADMAN_NTFY_TOKEN': token,
            'STATUS_OUTCOME': outcome,
            'RUN_URL': 'https://example.invalid/runs/42',
        }
        proc = subprocess.run(['bash', '-e', '-c', script], cwd=work, env=env, capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr + proc.stdout
        return curl_log.read_text(encoding='utf-8') if curl_log.exists() else None

    # 1. Secret unset -> silently skip.
    assert invoke('- airo: status unavailable (status exited 255)\n', url='') is None

    # 2. Normal job failure or soft alert -> never fire dead-man switch.
    assert invoke('**Needs attention.**\n- airo: airo failed at 2026-12-01 12:15 UTC (run FAILED)\n') is None
    assert invoke('**Needs attention.**\n- airo: alert [page] backup FAILED at 2026-12-01 12:15 UTC\n') is None

    # 3. Status step succeeded (e.g. cleanup failed later) -> never fire.
    assert invoke(None, outcome='success') is None

    # 4. Status unavailable -> fire with host-unreachable title and optional Bearer token.
    sent = invoke('**Needs attention.**\n- airo: status unavailable (status exited 255)\n', token='tk_test')
    assert sent is not None
    assert 'Title: dashboard-status DEAD-MAN: prod host unreachable' in sent
    assert 'Authorization: Bearer tk_test' in sent
    assert 'https://ntfy.invalid/deadman' in sent

    # 5. Storage unhealthy -> fire with storage title (and no Authorization header when token empty).
    sent = invoke('**Needs attention.**\n- airo: storage unhealthy (1.0 GiB free, 97.0% used)\n')
    assert sent is not None
    assert 'Title: dashboard-status DEAD-MAN: prod storage unhealthy' in sent
    assert 'Authorization:' not in sent

    # 6. Route failure before status ran (status step skipped, no status.md) -> fire!
    sent = invoke(None, outcome='skipped')
    assert sent is not None
    assert 'Title: dashboard-status DEAD-MAN: prod host unreachable' in sent
    assert 'status step: skipped' in sent
