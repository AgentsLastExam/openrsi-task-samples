import json

import pytest

from automation.discussion_task.github_api import HTTPResponse
from automation.discussion_task.github_operations import public_commit, revoke_token
from automation.github_retry import GitHubTransientError


class HTTP:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []
    def request(self, **kwargs):
        self.calls.append(kwargs)
        value = next(self.responses)
        if isinstance(value, Exception):
            raise value
        return value


def test_public_ref_recovers_transient_read(monkeypatch):
    waits = []
    monkeypatch.setattr('time.sleep', waits.append)
    http = HTTP([HTTPResponse(503, b''), HTTPResponse(200, json.dumps({'object': {'sha': 'a' * 40}}).encode())])
    assert public_commit('private-token', http=http) == 'a' * 40
    assert waits == [1]


def test_lost_revocation_response_reconciles_already_invalid_token(monkeypatch):
    waits = []
    monkeypatch.setattr('time.sleep', waits.append)
    http = HTTP([TimeoutError('private-token'), HTTPResponse(401, b'{"message":"Bad credentials"}')])
    revoke_token('private-token', http=http)
    assert waits == [1]
    assert [call['method'] for call in http.calls] == ['DELETE', 'DELETE']


def test_revocation_does_not_hide_permanent_permission_failure():
    with pytest.raises(RuntimeError) as caught:
        revoke_token('private-token', http=HTTP([HTTPResponse(403, b'{"message":"denied"}')]))
    assert not isinstance(caught.value, GitHubTransientError)
    assert 'private-token' not in str(caught.value)
