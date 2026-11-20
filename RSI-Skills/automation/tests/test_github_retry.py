from __future__ import annotations

import io
import json
import socket
import http.client
import ssl
import urllib.error

import pytest

from automation.github_retry import (
    GitHubTransientError, LONG_DELAYS, RECOVERY_WINDOW_SECONDS, SHORT_DELAYS,
    emit_retry_diagnostic, retry_call, transient_http_error, transport_error,
)


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.waits = []

    def __call__(self):
        return self.now

    def sleep(self, delay):
        self.waits.append(delay)
        self.now += delay


def test_transient_then_success_preserves_result():
    clock = Clock()
    calls = []

    def request():
        calls.append(True)
        if len(calls) == 1:
            raise transient_http_error(500, {}, b'private data', operation='github.read')
        return 'result'

    assert retry_call(request, sleep=clock.sleep, clock=clock) == 'result'
    assert clock.waits == [1]
    assert len(calls) == 2


def test_exhaustion_has_exact_finite_ladder_and_first_failure():
    clock = Clock()

    def request():
        raise GitHubTransientError(503, operation='github.read')

    with pytest.raises(GitHubTransientError) as caught:
        retry_call(request, sleep=clock.sleep, clock=clock)
    assert clock.waits == [1, 5, 10, 30, 60]
    assert caught.value.first_failure_at == 1000
    assert SHORT_DELAYS == (1, 5, 10, 30, 60)
    assert LONG_DELAYS == (600, 1200, 3600, 7200)
    assert RECOVERY_WINDOW_SECONDS == 86400


def test_retry_after_and_rate_reset_are_lower_bounds():
    clock = Clock()
    error = transient_http_error(
        429, {'Retry-After': '7', 'X-RateLimit-Reset': '1009', 'X-RateLimit-Remaining': '0'},
        b'', operation='github.read', clock=clock,
    )
    assert error.retry_after == 9
    outcomes = iter([error, 'done'])

    def request():
        value = next(outcomes)
        if isinstance(value, Exception):
            raise value
        return value

    assert retry_call(request, sleep=clock.sleep, clock=clock) == 'done'
    assert clock.waits == [9]


def test_long_server_wait_releases_worker_without_sleeping():
    clock = Clock()

    def request():
        raise GitHubTransientError(429, operation='github.read', retry_after=3600)

    with pytest.raises(GitHubTransientError):
        retry_call(request, sleep=clock.sleep, clock=clock)
    assert clock.waits == []


def test_denied_is_permanent_but_explicit_rate_limit_is_transient():
    assert transient_http_error(403, {}, b'{"message":"Resource not accessible"}', operation='github.read') is None
    assert transient_http_error(403, {}, b'{"message":"API rate limit exceeded"}', operation='github.read') is not None
    assert transient_http_error(403, {'Retry-After': '2'}, b'', operation='github.read') is not None
    assert transient_http_error(404, {}, b'', operation='github.read') is None
    assert transient_http_error(401, {}, b'{"message":"Bad credentials"}', operation='github.read') is None


def test_expired_credentials_are_deferred_for_refresh():
    clock = Clock()
    error = transient_http_error(401, {}, b'{"message":"Token expired"}', operation='github.read')
    assert error.refresh_credentials is True
    with pytest.raises(GitHubTransientError):
        retry_call(lambda: (_ for _ in ()).throw(error), sleep=clock.sleep, clock=clock)
    assert clock.waits == []


def test_network_timeout_is_transient_but_program_bug_is_not():
    assert transport_error(socket.timeout('private token'), operation='github.read') is not None
    assert transport_error(RuntimeError('private token'), operation='github.read') is None
    assert transport_error(http.client.IncompleteRead(b'private bytes'), operation='github.read') is not None
    assert transport_error(urllib.error.URLError(ssl.SSLCertVerificationError('bad certificate')), operation='github.read') is None


def test_retry_metadata_never_contains_request_or_exception_secrets():
    error = transient_http_error(503, {}, b'github_pat_secret private discussion', operation='github.read')
    error.first_failure_at = 1000
    output = io.StringIO()
    emit_retry_diagnostic(error, stream=output)
    prefix, body = output.getvalue().split(' ', 1)
    assert prefix == 'RSI_GITHUB_RETRYABLE'
    data = json.loads(body)
    assert data['schema'] == 1
    assert data['status'] == 503
    assert data['operation'] == 'github.read'
    assert data['first_failure_at'] == 1000
    assert 'secret' not in output.getvalue()


def test_existing_episode_does_not_gain_a_new_deadline():
    clock = Clock()
    clock.now = 1000 + 86400
    error = GitHubTransientError(503, operation='github.read', first_failure_at=1000)
    with pytest.raises(GitHubTransientError):
        retry_call(lambda: (_ for _ in ()).throw(error), sleep=clock.sleep, clock=clock)
    assert clock.waits == []
    assert error.first_failure_at == 1000


def test_nested_operation_reconciliation_uses_one_short_ladder():
    clock = Clock()
    calls = []

    def request():
        calls.append(True)
        raise GitHubTransientError(503, operation='github.read')

    with pytest.raises(GitHubTransientError):
        retry_call(lambda: retry_call(request, sleep=clock.sleep, clock=clock), sleep=clock.sleep, clock=clock)
    assert len(calls) == 6
    assert clock.waits == [1, 5, 10, 30, 60]
