from __future__ import annotations

import json

import pytest

from automation.discussion_task.github_api import GitHubClient, HTTPResponse, task_reply_marker
from automation.discussion_task.publish import Publisher
from automation.github_retry import GitHubTransientError
from .test_github_api import comment, graphql_comments_page, with_replies
from automation.discussion_task.models import DiscussionComment
from .test_publish import make_repository, repo_payload
from automation.discussion_task.publication_state import publication_key


@pytest.fixture(autouse=True)
def no_real_wait(monkeypatch):
    monkeypatch.setattr('time.sleep', lambda _: None)


def response(value, status=200, headers=None):
    return HTTPResponse(status, json.dumps(value).encode(), headers or {})


class Transport:
    def __init__(self, values):
        self.values = iter(values)
        self.calls = []

    def request(self, **kwargs):
        self.calls.append(kwargs)
        result = next(self.values)
        if isinstance(result, Exception):
            raise result
        return result


def test_private_client_retries_transient_read():
    transport = Transport([response({}, 503), response({'login': 'bot'})])
    assert GitHubClient('secret', http=transport).viewer_login == 'bot'
    assert len(transport.calls) == 2


def test_graphql_rate_limit_in_success_http_is_retried():
    transport = Transport([
        response({'errors': [{'type': 'RATE_LIMITED'}]}),
        response({'data': {'ok': True}}),
    ])
    assert GitHubClient('secret', http=transport)._graphql('query X { viewer { login } }', {}) == {'ok': True}


def test_private_comment_lost_success_observes_before_repeating_add():
    body = 'complete scientific feedback\n\n' + task_reply_marker('D_kw128', 'accepted', 1, triggering_comment_node_id='DC_trigger')
    observed = with_replies(comment('DC_saved', body, login='bot'), [], has_next=False, cursor=None)
    transport = Transport([
        TimeoutError('token secret'),
        response(graphql_comments_page([observed], has_next=False, cursor=None)),
    ])
    client = GitHubClient('secret', viewer_login='bot', http=transport)
    assert client.upsert_task_reply('D_kw128', [], kind='accepted', version=1, triggering_comment_node_id='DC_trigger', body=body) == 'DC_saved'
    assert len(transport.calls) == 2
    assert json.loads(transport.calls[0]['body'])['query'].lstrip().startswith('mutation Add')
    assert json.loads(transport.calls[1]['body'])['query'].lstrip().startswith('query')


def test_repository_creation_lost_success_is_observed_and_bound(tmp_path):
    root, state, _, manifest = make_repository(tmp_path)
    description = 'RSI Task Factory reservation ' + publication_key(state, 'safe-task', manifest.task_tree_sha256)
    transport = Transport([
        response({}, 404), TimeoutError('secret'),
        response(repo_payload(description=description)), response({}, 409),
    ])
    publisher = Publisher('secret', reserve_repository=lambda *args: None, http=transport)
    reservation = publisher.reserve(root, 'safe-task', state, manifest=manifest)
    assert reservation.repository_id == '9001'
    assert [call['method'] for call in transport.calls] == ['GET', 'POST', 'GET', 'GET']


def test_client_exhaustion_retains_typed_status_and_operation():
    transport = Transport([response({}, 503)] * 6)
    with pytest.raises(GitHubTransientError) as caught:
        GitHubClient('secret', http=transport).viewer_login
    assert caught.value.status == 503
    assert caught.value.operation == 'github.rest.get'
    assert caught.value.first_failure_at is not None


def test_collaborator_lost_success_observes_existing_permission():
    transport = Transport([TimeoutError('secret'), response({'permission': 'write'})])
    publisher = Publisher('secret', reserve_repository=lambda *args: None, http=transport)
    publisher._add_collaborator('safe-task-d128', 'author')
    assert [call['method'] for call in transport.calls] == ['PUT', 'GET']


def test_cli_preserves_transient_through_domain_wrapper(monkeypatch, capsys):
    from automation.discussion_task import cli

    def execute(*args):
        try:
            raise GitHubTransientError(503, operation='publication.rest.get', first_failure_at=1000)
        except GitHubTransientError:
            raise cli.OperationFailure('private domain detail') from None

    monkeypatch.setattr(cli, '_execute', execute)
    assert cli.main(['post-reply', '--state', 'unused', '--comments', 'unused', '--kind', 'status']) == 75
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {'ok': False, 'error': 'github-retryable'}
    metadata = json.loads(captured.err.splitlines()[0].split(' ', 1)[1])
    assert metadata['status'] == 503
    assert metadata['operation'] == 'publication.rest.get'
    assert metadata['first_failure_at'] == 1000
    assert 'private' not in captured.err


@pytest.mark.parametrize("kind", ["rest", "git"])
def test_cli_reports_publication_operation_without_private_error_content(monkeypatch, capsys, kind):
    from automation.discussion_task import cli
    from automation.discussion_task.publish import PublisherError
    from automation.discussion_task.state_git import CommandResult

    secret = "token-and-private-task-content"
    publisher = Publisher(secret, reserve_repository=lambda *_: None,
                          http=Transport([response({"message": secret}, 403)]),
                          runner=lambda *args, **kwargs: CommandResult(128, secret, secret))

    def execute(*args):
        try:
            if kind == "rest":
                publisher._add_collaborator("safe-task-d128", "author")
            else:
                publisher._git(("git", "push"), None, {})
        except PublisherError:
            raise cli.OperationFailure(secret) from None

    monkeypatch.setattr(cli, "_execute", execute)
    assert cli.main(["post-reply", "--state", "unused", "--comments", "unused", "--kind", "status"]) == 5
    captured = capsys.readouterr()
    diagnostic = json.loads(captured.err.splitlines()[0].removeprefix("RSI_PUBLICATION_FAILURE "))
    assert diagnostic == {
        "schema": 1, "operation": "publication.rest.put" if kind == "rest" else "publication.git.push",
        "status": 403 if kind == "rest" else None, "returncode": None if kind == "rest" else 128,
    }
    assert secret not in captured.out + captured.err
    assert json.loads(captured.out) == {"ok": False, "error": "operation-failed"}


def test_uncertain_comment_with_changed_body_does_not_duplicate_full_feedback():
    # The identical rendered body is the receipt even for append-only progress.
    body = 'Generation running\n\n' + task_reply_marker('D_kw128', 'progress', 0, triggering_comment_node_id='DC_trigger')
    observed = with_replies(comment('DC_saved', body, login='bot'), [], has_next=False, cursor=None)
    transport = Transport([
        TimeoutError('secret'),
        response(graphql_comments_page([observed], has_next=False, cursor=None)),
    ])
    client = GitHubClient('secret', viewer_login='bot', http=transport)
    assert client.upsert_task_reply('D_kw128', [], kind='progress', version=0, triggering_comment_node_id='DC_trigger', body=body) == 'DC_saved'
    assert len(transport.calls) == 2


def test_raw_comment_mutation_exhaustion_does_not_resubmit_without_observation():
    transport = Transport([TimeoutError('secret')])
    client = GitHubClient('secret', viewer_login='bot', http=transport)
    with pytest.raises(GitHubTransientError):
        client._graphql('mutation Add { addDiscussionComment { id } }', {})
    assert len(transport.calls) == 1


def test_delete_lost_success_observes_absence_before_retrying():
    target = DiscussionComment('DC_saved', 'body', 'bot', 1, '2026-09-13T00:00:00Z', '2026-09-13T00:00:00Z', None, True)
    transport = Transport([TimeoutError('secret'), response({'data': {'node': None}})])
    client = GitHubClient('secret', viewer_login='bot', http=transport)
    assert client.delete_discussion_comments([target]) == ('DC_saved',)
    assert len(transport.calls) == 2
    assert json.loads(transport.calls[1]['body'])['query'].lstrip().startswith('query')


@pytest.mark.parametrize('module_name', ['github_api', 'publish'])
def test_real_urllib_transport_sets_finite_timeout_and_preserves_headers(monkeypatch, module_name):
    import importlib
    module = importlib.import_module('automation.discussion_task.' + module_name)

    class Response:
        status = 200
        headers = {'Retry-After': '7'}
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self):
            return b'{}'

    def urlopen(request, *, timeout):
        assert timeout == 30
        return Response()

    monkeypatch.setattr(module.urllib.request, 'urlopen', urlopen)
    received = module._UrllibTransport().request(method='GET', url='https://api.github.test', headers={}, body=None)
    assert received.headers == {'Retry-After': '7'}
