import copy
import hashlib
import json
from pathlib import Path

import pytest
import yaml

from automation.discussion_task import recovery_notice as notice
from automation.github_retry import GitHubTransientError


def request():
    return dict(source_repository=notice.SKILLS, source_run_id='71', discussion_number='34',
                episode_id=hashlib.sha256(f'{notice.SKILLS}/71'.encode()).hexdigest()[:24], status='retrying')


class Client:
    def __init__(self):
        self.run = dict(id=71, repository=dict(full_name=notice.SKILLS), event='repository_dispatch',
                        display_title=f'Science #34 review:{"a" * 64} origin:{notice.SOURCE}',
                        path='.github/workflows/discussion-task-worker.yml')
        self.comments = []
        self.calls = []
        self.lost_response = False

    def _request_json(self, method, endpoint):
        assert (method, endpoint) == ('GET', f'/repos/{notice.SKILLS}/actions/runs/71')
        return self.run

    def _graphql(self, query, variables):
        self.calls.append((query, variables))
        if query == notice._DISCUSSION:
            return dict(repository=dict(nameWithOwner=notice.SOURCE, discussion=dict(id='D_x', number=34)))
        if query == notice._COMMENTS:
            return dict(node=dict(id='D_x', comments=dict(nodes=self.comments,
                        pageInfo=dict(hasNextPage=False, endCursor=None))))
        assert query == notice._ADD
        self.comments.append(dict(id='DC_x', body=variables['body'],
                                 author=dict(login='rsi-index-task-dispatcher[bot]', __typename='Bot')))
        if self.lost_response:
            self.lost_response = False
            raise GitHubTransientError(operation='github.graphql.write')
        return dict(addDiscussionComment=dict(comment=dict(id='DC_x')))


def post(run_client=None, discussion_client=None, **changes):
    run_client = run_client or Client()
    discussion_client = discussion_client or Client()
    notice.post_notice(run_client, discussion_client, bot_login='rsi-index-task-dispatcher', **(request() | changes))
    return discussion_client


@pytest.mark.parametrize('prefix', ['Science', 'Discussion'])
@pytest.mark.parametrize('kind', ['task', 'reset', 'review'])
def test_verifies_exact_skills_run_and_posts_only_to_x(kind, prefix):
    run_client = Client()
    run_client.run['display_title'] = f'{prefix} #34 {kind}:{"a" * 64} origin:{notice.SOURCE}'
    if kind == 'reset':
        run_client.run['path'] = '.github/workflows/discussion-task-reset.yml'
    client = post(run_client)
    assert len(client.comments) == 1
    assert 'recovery.retrying' in client.comments[0]['body']
    assert all(variables.get('id', 'D_x') == 'D_x' for _, variables in client.calls)


@pytest.mark.parametrize('changes', [
    dict(source_repository='OpenRSI-Foundation/OpenRSI-Index'),
    dict(source_repository=notice.SOURCE), dict(source_run_id='-1'),
    dict(source_run_id='1' * 30), dict(discussion_number='2147483648'),
    dict(discussion_number='034'), dict(episode_id='foreign'), dict(status='arbitrary'),
])
def test_invalid_inputs_fail_before_posting(changes):
    client = Client()
    with pytest.raises(ValueError):
        post(discussion_client=client, **changes)
    assert client.calls == []


@pytest.mark.parametrize('changes', [
    dict(id=72), dict(repository=dict(full_name=notice.SOURCE)), dict(event='push'),
    dict(path='.github/workflows/unrelated.yml'),
    dict(display_title=f'Discussion #35 task:C origin:{notice.SOURCE}'),
    dict(display_title='Discussion #34 task:C'),
    dict(display_title='Science #34 task:C'),
    dict(display_title='Science #34 task:C origin:OpenRSI-Foundation/OpenRSI-Index'),
    dict(display_title=f'Science #34 review:short origin:{notice.SOURCE}'),
    dict(display_title=f'Discussion #34 task:C origin:{notice.SOURCE} extra'),
])
def test_unrelated_run_or_origin_cannot_choose_x_destination(changes):
    run_client, client = Client(), Client()
    run_client.run.update(changes)
    with pytest.raises(ValueError):
        post(run_client, client)
    assert client.calls == []


def test_lost_mutation_response_reconciles_without_duplicate(monkeypatch):
    monkeypatch.setattr(notice, 'retry_call', lambda call: __import__('automation.github_retry', fromlist=['retry_call']).retry_call(call, sleep=lambda _: None))
    client = Client()
    client.lost_response = True
    post(discussion_client=client)
    post(discussion_client=client)
    assert len(client.comments) == 1
    assert sum(query == notice._ADD for query, _ in client.calls) == 1


def test_only_matching_bot_marker_deduplicates():
    client = post()
    forged = copy.deepcopy(client.comments[0])
    forged['author'] = dict(login='rsi-index-task-dispatcher', __typename='User')
    client.comments = [forged]
    post(discussion_client=client)
    assert len(client.comments) == 2
    post(discussion_client=client, status='exhausted')
    assert len(client.comments) == 3


def test_cli_disabled_without_reading_tokens(monkeypatch):
    monkeypatch.delenv('RSI_X_BOT_ENABLED', raising=False)
    with pytest.raises(ValueError, match='disabled'):
        notice.main()


def test_workflow_uses_existing_app_and_own_actions_token_only():
    root = Path(__file__).resolve().parents[2]
    text = (root / '.github/workflows/discussion-recovery-notice.yml').read_text()
    workflow = yaml.safe_load(text)
    job = workflow['jobs']['notice']
    assert "vars.RSI_X_BOT_ENABLED == 'true'" in job['if']
    assert job['permissions'] == {'contents': 'read', 'actions': 'read'}
    app = next(step for step in job['steps'] if step.get('id') == 'comment-token')['with']
    assert app['private-key'] == '${{ secrets.RSI_DISPATCH_APP_PRIVATE_KEY }}'
    assert app['repositories'] == 'OpenRSI-X'
    assert app['permission-discussions'] == 'write'
    assert 'RUBRIC_API_KEY' not in text and 'OpenRSI-Index' not in text
    assert not any('recovery-notice' in item[1] for item in __import__('automation.runner.github_recovery', fromlist=['WORKFLOWS']).WORKFLOWS)
