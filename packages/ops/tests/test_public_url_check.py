"""public_url_check.sh: what it retries, what it decides, and what it prints.

The deploy and rollback workflows run it last, in a public log. A run once
ended "HTTP none" with nothing to say why, so a failed attempt now names
curl's exit code and how far it got, and nothing that identifies the site.

Most tests put a scripted `curl` first on PATH, so each curl failure can be
produced exactly and without a network; the last ones use the real curl
against local sockets.
"""
import http.server
import os
import shutil
import socket
import stat
import subprocess
import threading
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'public_url_check.sh'
SECRET_HOST = 'internal-host.tailnet-name.example'
URL = f'https://{SECRET_HOST}/private/path?token=s3cret'
TIMES = '0.004 0.020 0.090 0.150'

# Plays one line of $FAKE/plan per call: "<exit code> <what curl prints>".
# Its stderr is what the real curl would say, naming the host and an address.
FAKE_CURL = f'''#!/usr/bin/env bash
n=$(cat "$FAKE/calls" 2> /dev/null || echo 0)
echo $((n + 1)) > "$FAKE/calls"
printf '%s\\n' "$*" >> "$FAKE/argv"
line=$(sed -n "$((n + 1))p" "$FAKE/plan")
[ -n "$line" ] || {{ echo "no plan for call $((n + 1))" >&2; exit 99; }}
echo "curl: (${{line%% *}}) Failed to reach {SECRET_HOST} port 443 at 100.64.0.7" >&2
printf '%s' "${{line#* }}"
exit "${{line%% *}}"
'''


class Run:
    def __init__(self, done, out, fake):
        self.code, self.stdout, self.stderr = done.returncode, done.stdout, done.stderr
        self.lines = done.stdout.splitlines()
        self.written = out.read_text() if out.exists() else None
        self.calls = int((fake / 'calls').read_text()) if (fake / 'calls').exists() else 0
        self.argv = (fake / 'argv').read_text().splitlines() if (fake / 'argv').exists() else []


def check(tmp_path, plan, dashboard='rsi', url=URL, **env):
    """Run the script with a curl that answers as `plan` says, one entry per attempt."""
    tmp_path.mkdir(exist_ok=True)
    fake = tmp_path / 'fake'
    fake.mkdir()
    curl = fake / 'curl'
    curl.write_text(FAKE_CURL)
    curl.chmod(curl.stat().st_mode | stat.S_IXUSR)
    (fake / 'plan').write_text(''.join(f'{line}\n' for line in plan))
    out = tmp_path / 'public.md'
    env = {'PATH': f'{fake}:{os.environ["PATH"]}', 'FAKE': str(fake), 'DASHBOARD': dashboard, 'PUBLIC_URL': url,
           'PUBLIC_URL_RETRY_DELAY': '0', **{key: str(value) for key, value in env.items()}}
    done = subprocess.run([str(SCRIPT), str(out)], env=env, capture_output=True, text=True, timeout=60)
    return Run(done, out, fake)


def ok(code):
    return f'0 {code} {TIMES}'


def failed(status, times='0.000 0.000 0.000 0.010'):
    return f'{status} 000 {times}'


def test_a_healthy_first_answer_is_one_attempt_and_the_line_the_summary_always_had(tmp_path):
    run = check(tmp_path, [ok(200)])
    assert run.code == 0 and run.calls == 1
    assert run.lines == ['attempt 1 of 4: HTTP 200', 'Public URL answered HTTP 200']
    assert run.written == 'Public URL answered HTTP 200\n'
    assert run.stderr == ''


@pytest.mark.parametrize('status, meaning', [
    (5, 'DNS lookup failed'), (6, 'DNS lookup failed'), (7, 'could not connect'), (28, 'timed out'),
    (35, 'TLS handshake failed'), (51, 'TLS certificate not accepted'), (60, 'TLS certificate not accepted'),
    (52, 'connected, but the server sent nothing'), (55, 'connection dropped'), (56, 'connection dropped'),
    (16, 'request failed'), (92, 'request failed'),
])
def test_no_answer_names_curls_exit_code_and_its_class(tmp_path, status, meaning):
    run = check(tmp_path, [failed(status)] * 4)
    assert run.code == 1 and run.calls == 4
    attempt = f'no HTTP answer (curl exit {status}: {meaning}; dns 0.000s, connect 0.000s, tls 0.000s, total 0.010s)'
    assert run.lines == [f'attempt {n} of 4: {attempt}' for n in (1, 2, 3, 4)] + [
        f'Public URL answered HTTP none (curl exit {status}: {meaning}), attempt 4 of 4',
        f'::error::public URL check failed (HTTP none; curl exit {status}: {meaning})',
    ]
    assert run.written == f'Public URL answered HTTP none (curl exit {status}: {meaning}), attempt 4 of 4\n'


def test_the_timings_show_how_far_an_attempt_got(tmp_path):
    """DNS and TCP done, TLS never finished: the handshake is where it hung."""
    run = check(tmp_path, [failed(28, '0.012 0.031 0.000 30.001')], PUBLIC_URL_RETRIES=0)
    assert run.lines[0] == 'attempt 1 of 1: no HTTP answer (curl exit 28: timed out; dns 0.012s, connect 0.031s, tls 0.000s, total 30.001s)'
    assert run.written == 'Public URL answered HTTP none (curl exit 28: timed out)\n'


@pytest.mark.parametrize('status', [6, 7, 28, 35, 52, 56])
def test_a_site_that_blinks_after_the_deploy_passes_on_the_next_attempt(tmp_path, status):
    """Each kind, including a refused connection, which curl's --retry skips."""
    run = check(tmp_path, [failed(status), ok(200)])
    assert run.code == 0 and run.calls == 2
    assert run.lines[0].startswith(f'attempt 1 of 4: no HTTP answer (curl exit {status}: ')
    assert run.lines[1:] == ['attempt 2 of 4: HTTP 200', 'Public URL answered HTTP 200, attempt 2 of 4']
    assert run.written == 'Public URL answered HTTP 200, attempt 2 of 4\n'
    assert '::error::' not in run.stdout


def test_different_failures_in_a_row_are_each_logged_and_the_last_one_decides(tmp_path):
    run = check(tmp_path, [failed(6), failed(7), ok(503), failed(35)])
    assert run.code == 1 and run.calls == 4
    assert [line.split(' (')[0].split('; ')[0] for line in run.lines[:4]] == [
        'attempt 1 of 4: no HTTP answer', 'attempt 2 of 4: no HTTP answer', 'attempt 3 of 4: HTTP 503', 'attempt 4 of 4: no HTTP answer']
    assert 'curl exit 6: DNS lookup failed' in run.lines[0] and 'curl exit 7: could not connect' in run.lines[1]
    assert run.lines[-1] == '::error::public URL check failed (HTTP none; curl exit 35: TLS handshake failed)'


@pytest.mark.parametrize('code', [408, 429, 500, 502, 503, 504])
def test_a_408_429_or_5xx_is_retried(tmp_path, code):
    run = check(tmp_path, [ok(code), ok(code), ok(200)])
    assert run.code == 0 and run.calls == 3
    assert run.written == 'Public URL answered HTTP 200, attempt 3 of 4\n'
    run = check(tmp_path / 'again', [ok(code)] * 4)
    assert run.code == 1 and run.calls == 4
    assert run.lines[-2:] == [f'Public URL answered HTTP {code}, attempt 4 of 4', f'::error::public URL check failed (HTTP {code})']


@pytest.mark.parametrize('dashboard, code, healthy', [
    ('rsi', 301, True), ('airo', 308, True), ('eeai', 401, True), ('eeai', 403, True),
    ('rsi', 401, False), ('airo', 403, False), ('rsi', 404, False), ('eeai', 404, False), ('airo', 400, False),
])
def test_any_other_status_is_final_on_the_first_attempt(tmp_path, dashboard, code, healthy):
    """A broken public site (401, 403, 404) is not waited on: retrying would not mend it."""
    run = check(tmp_path, [ok(code), ok(200)], dashboard=dashboard)
    assert run.calls == 1 and (run.code == 0) is healthy
    assert run.written == f'Public URL answered HTTP {code}\n'
    assert (f'::error::public URL check failed (HTTP {code})' in run.lines) is not healthy


def test_a_status_that_arrived_before_curl_failed_is_still_the_answer(tmp_path):
    """The page answered 200 and the body was cut short: the site is up."""
    run = check(tmp_path, [f'18 200 {TIMES}'])
    assert run.code == 0 and run.calls == 1 and run.written == 'Public URL answered HTTP 200\n'


@pytest.mark.parametrize('printed', ['', 'garbage', '000', '0 0 0 0 0', '99 0 0 0 0', '2000 0 0 0 0'])
def test_curl_printing_no_status_is_no_answer_even_when_it_exits_zero(tmp_path, printed):
    run = check(tmp_path, [f'0 {printed}'], PUBLIC_URL_RETRIES=0)
    assert run.code == 1 and run.lines[-1] == '::error::public URL check failed (HTTP none; curl exit unknown: request failed)'


def test_retries_delay_and_timeout_come_from_the_environment(tmp_path):
    run = check(tmp_path, [failed(7)] * 2, PUBLIC_URL_RETRIES=1, PUBLIC_URL_TIMEOUT=7)
    assert run.calls == 2 and run.lines[1].startswith('attempt 2 of 2: ')
    assert all(f'--max-time 7 {URL}' in argv for argv in run.argv)
    # curl is asked once per attempt; it does not retry on its own or follow redirects.
    assert not any(flag in argv for argv in run.argv for flag in ('--retry', '-L', '--location'))
    run = check(tmp_path / 'default', [failed(7)])
    assert '--max-time 30 ' in run.argv[0]


def test_the_delay_between_attempts_is_waited(tmp_path):
    fake_bin = tmp_path / 'bin'
    fake_bin.mkdir()
    sleep = fake_bin / 'sleep'
    sleep.write_text(f'#!/usr/bin/env bash\necho "$1" >> "{tmp_path}/slept"\n')
    sleep.chmod(0o755)
    run = check(tmp_path, [failed(7), ok(502), ok(200)], PATH=f'{tmp_path}/fake:{fake_bin}:{os.environ["PATH"]}', PUBLIC_URL_RETRY_DELAY=5)
    assert run.code == 0 and run.calls == 3
    # Between attempts only: twice for three attempts, and not after the answer.
    assert (tmp_path / 'slept').read_text().split() == ['5', '5']


@pytest.mark.parametrize('name', ['PUBLIC_URL_RETRIES', 'PUBLIC_URL_RETRY_DELAY', 'PUBLIC_URL_TIMEOUT'])
@pytest.mark.parametrize('value', ['-1', '1.5', 'x', '3; id', '$(id)', ' 3'])
def test_a_setting_that_is_not_a_whole_number_is_refused_before_any_request(tmp_path, name, value):
    run = check(tmp_path, [ok(200)], **{name: value})
    assert run.code == 64 and run.calls == 0 and run.written is None
    assert run.lines == ['::error::public URL check: retries, delay and timeout must be whole numbers']


LEAKS = (SECRET_HOST, 'tailnet-name', 'internal-host', '/private/path', 's3cret', 'https://', '100.64.0.7', 'port 443', 'Failed to reach')


@pytest.mark.parametrize('plan', [
    [ok(200)], [failed(6)] * 4, [failed(7), failed(35), ok(503), ok(404)], [failed(28), ok(200)],
    # curl's -w output is not trusted either: a field is printed only if it is one plain number.
    [f'7 000 {SECRET_HOST} 100.64.0.7 0 0'] * 4, [f'0 200 {SECRET_HOST} $(id) `id` 0'],
    [f'6 {URL}'] * 4,
])
def test_nothing_printed_or_written_names_the_site(tmp_path, plan):
    """Not the URL, the host, an address, or anything curl itself says."""
    run = check(tmp_path, plan)
    for text in (run.stdout, run.stderr, run.written):
        for leak in LEAKS:
            assert leak not in text
        assert set(text) <= set('abcdefghijklmnopqrstuvwxyzACDHLNPRSTU0123456789 :;,.()?\n'), sorted(set(text))


def test_an_address_in_curls_timings_cannot_be_printed_whole(tmp_path):
    """An address is digits and dots, like a duration, so a field must be one plain number."""
    run = check(tmp_path, [f'7 000 {SECRET_HOST} 100.64.0.7 0.5 .'], PUBLIC_URL_RETRIES=0)
    assert run.lines[0] == 'attempt 1 of 1: no HTTP answer (curl exit 7: could not connect; dns ?, connect ?, tls 0.5s, total .s)'


# --- the real curl, against local sockets -----------------------------------

needs_curl = pytest.mark.skipif(shutil.which('curl') is None and not os.environ.get('CI'), reason='curl is not installed')


def real(tmp_path, url, **env):
    out = tmp_path / 'public.md'
    env = {'PATH': os.environ['PATH'], 'DASHBOARD': 'rsi', 'PUBLIC_URL': url, 'PUBLIC_URL_RETRY_DELAY': '0',
           **{key: str(value) for key, value in env.items()}}
    done = subprocess.run([str(SCRIPT), str(out)], env=env, capture_output=True, text=True, timeout=60)
    assert '127.0.0.1' not in done.stdout + done.stderr and 'localhost' not in done.stdout + done.stderr
    return done, out.read_text()


@pytest.fixture
def flaky():
    """Answers 503 twice, then 200; counts what it was asked."""
    class Handler(http.server.BaseHTTPRequestHandler):
        seen = 0

        def do_GET(self):
            Handler.seen += 1
            self.send_response(503 if Handler.seen <= 2 else 200)
            self.send_header('Content-Length', '0')
            self.end_headers()

        def log_message(self, *args):
            pass
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True).start()
    yield f'http://127.0.0.1:{server.server_address[1]}/', Handler
    server.shutdown()
    server.server_close()


@needs_curl
def test_real_curl_a_site_coming_up_passes_once_it_answers(tmp_path, flaky):
    url, handler = flaky
    done, written = real(tmp_path, url)
    assert done.returncode == 0 and handler.seen == 3
    assert done.stdout.splitlines() == ['attempt 1 of 4: HTTP 503', 'attempt 2 of 4: HTTP 503', 'attempt 3 of 4: HTTP 200',
                                        'Public URL answered HTTP 200, attempt 3 of 4']
    assert written == 'Public URL answered HTTP 200, attempt 3 of 4\n'


@needs_curl
def test_real_curl_a_refused_connection_is_retried_and_named(tmp_path):
    with socket.socket() as closed:
        closed.bind(('127.0.0.1', 0))
        done, written = real(tmp_path, f'http://127.0.0.1:{closed.getsockname()[1]}/', PUBLIC_URL_RETRIES=2)
    lines = done.stdout.splitlines()
    assert done.returncode == 1 and len(lines) == 5
    assert all(line.startswith(f'attempt {n} of 3: no HTTP answer (curl exit 7: could not connect; dns ') for n, line in zip((1, 2, 3), lines))
    assert written == 'Public URL answered HTTP none (curl exit 7: could not connect), attempt 3 of 3\n'
    assert lines[-1] == '::error::public URL check failed (HTTP none; curl exit 7: could not connect)'


@needs_curl
def test_real_curl_a_server_that_accepts_and_never_answers_times_out(tmp_path):
    with socket.socket() as silent:
        silent.bind(('127.0.0.1', 0))
        silent.listen(4)
        done, written = real(tmp_path, f'http://127.0.0.1:{silent.getsockname()[1]}/', PUBLIC_URL_RETRIES=0, PUBLIC_URL_TIMEOUT=1)
    assert done.returncode == 1
    assert written == 'Public URL answered HTTP none (curl exit 28: timed out)\n'
    # Connected, then nothing: the connect time is set and the total is the timeout.
    assert ' connect 0.0' in done.stdout and ' total 1.' in done.stdout


@needs_curl
def test_real_curl_a_server_that_hangs_up_is_named(tmp_path):
    with socket.socket() as rude:
        rude.bind(('127.0.0.1', 0))
        rude.listen(4)

        def hang_up():
            for _ in range(2):
                connection, _address = rude.accept()
                connection.recv(4096)
                connection.close()
        thread = threading.Thread(target=hang_up, daemon=True)
        thread.start()
        done, written = real(tmp_path, f'http://127.0.0.1:{rude.getsockname()[1]}/', PUBLIC_URL_RETRIES=1)
        thread.join(timeout=10)
    assert done.returncode == 1
    assert written == 'Public URL answered HTTP none (curl exit 52: connected, but the server sent nothing), attempt 2 of 2\n'
