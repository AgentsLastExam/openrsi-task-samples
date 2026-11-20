"""Skills-owned intake -> isolated review controller -> task publication contract.

GitHub, model and Git boundaries are simulated. Every controller is real and all
intake/review modules import from this Skills checkout; no Index feature ref or
live credentials are required. Worker source profiles run in isolated processes.
"""
import copy
import hashlib
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
X = 'OpenRSI-Foundation/OpenRSI-X'
BOT = 'rsi-index-task-dispatcher[bot]'
CONTRACT_SHA = 'fd2ae6d0de4bc9443aeee6d9eb39a9aaac5c70db91880b3c07b6eb3373c643a4'


def intake_module(monkeypatch):
    from automation.discussion_task import science_intake
    assert Path(science_intake.__file__).resolve().is_relative_to(ROOT)
    return science_intake


def retained_discussion():
    retained = json.loads((Path(__file__).parent/'fixtures/science-discussion-34.json').read_text())
    # Exercise current explicit routing without rewriting the historical fixture.
    retained['body'] = retained['body'].replace('task_id:', 'science_track: scientific_discovery\ntask_id:', 1)
    return {
        **retained, 'number': 34, 'createdAt': '2026-10-23T00:00:00Z',
        'category': {'name': 'Ideas'},
        'repository': {'nameWithOwner': X},
        'labels': {'nodes': [], 'pageInfo': {'hasNextPage': False, 'endCursor': None}},
        'author': {'id': 'U_author', 'databaseId': 42, 'login': 'task-author', '__typename': 'User'},
    }


@pytest.mark.parametrize('tamper', ['none', 'stale-proposal', 'forged-review-author'])
def test_central_intake_to_science_worker(tmp_path, capsys, monkeypatch, tamper):
    if os.environ.get('RSI_CENTRAL_ROUTE_CHILD') != '1':
        intake_module(monkeypatch)
        env = {**os.environ, 'RSI_SOURCE_REPOSITORY': X, 'RSI_CENTRAL_ROUTE_CHILD': '1'}
        env['PATH'] = str(Path(sys.executable).parent) + os.pathsep + env['PATH']
        result = subprocess.run(
            [sys.executable, '-m', 'pytest', f'{__file__}::test_central_intake_to_science_worker[{tamper}]', '-q'],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return

    from automation.discussion_task import pipeline
    from automation.discussion_task.models import DiscussionComment, Phase, TaskState
    from automation.discussion_task.proposal import canonical_proposal_hash
    from automation.discussion_task.source import SOURCE
    from .test_cli import FIXTURES, apply_assumptions_args, command_paths, invoke, prepare_args, write_json
    from . import test_end_to_end as lifecycle

    assert SOURCE.repository == X
    central = intake_module(monkeypatch)
    discussion = retained_discussion()
    client = CentralClient(discussion)
    intake = central.Intake(
        client, central.Policy(created_since='2026-10-24T00:00:00Z', allowed_numbers=frozenset({34})),
        bot_login=BOT, contract_reader=pipeline.contract_text,
    )
    assert intake.process(discussion) == 'review_queued'
    assert client.discussion['labels']['nodes'] == [{'id': 'L_science', 'name': 'science task'}]
    assert client.events == ['discussion_proposal_review']
    assert len(client.dispatched) == 1
    review_payload = client.dispatched[0]

    # Simulate only the model boundary; use the actual staging, versioned result
    # validation and fresh-source approval publisher from the worker.
    from automation.discussion_task import science_proposal_review as reviewer
    controller, workspace = tmp_path/'review-controller', tmp_path/'review-workspace'
    reviewer.stage_review(client, review_payload, controller, workspace)
    snapshot = json.loads((workspace/'run/proposal.json').read_text())
    assert snapshot == {'title': discussion['title'], 'body': discussion['body']}
    assert hashlib.sha256((workspace/'run/science-contract.yaml').read_bytes()).hexdigest() == CONTRACT_SHA
    result = {
        'policy_version': reviewer.POLICY_VERSION, 'followups': [],
        'decision': 'Pass', 'summary': 'Fixture review passes the scientific gates.',
        'gates': {name: {'passes': True, 'evidence': 'Explicit evidence in the retained fixture.', 'gap': ''}
                  for name in reviewer.GATES},
        'sources': ['Retained proposal fixture; no external scientific claims verified in this test.'],
    }
    reviewer.publish_review(client, review_payload, result)
    assert intake.process(discussion) == 'dispatched'
    assert intake.process(discussion) == 'already_dispatched'
    assert client.events == ['discussion_proposal_review', 'discussion_task_command']
    assert len(client.dispatched) == 2
    payload = client.dispatched[-1]
    assert payload['source_repository'] == X
    assert payload['discussion_number'] == 34
    assert payload['discussion_node_id'] == discussion['id']
    assert payload['trigger_kind'] == 'proposal_pass'
    marker = next(comment for comment in client.posted if comment['id'] == payload['triggering_comment_node_id'])

    http = lifecycle.DiscussionHTTP()
    http.viewer = BOT
    http.discussion.update(
        repository=X, repository_name='OpenRSI-X', category_name='Ideas', number=34,
        node_id=discussion['id'], title=discussion['title'], body=discussion['body'], url=discussion['url'],
    )
    http.set_source_comments([DiscussionComment(
        node_id=marker['id'], body=marker['body'], author_login=BOT if tamper != 'forged-review-author' else 'attacker',
        author_id=100, created_at='2026-10-24T00:00:00Z', updated_at='2026-10-24T00:00:00Z',
    )])
    if tamper == 'stale-proposal':
        http.discussion['body'] += '\nChanged after review.\n'
    paths = command_paths(tmp_path)
    write_json(paths['dispatch'], payload)
    runtime = lifecycle.discussion_runtime(http)
    if tamper != 'none':
        rejected, _ = invoke(capsys, prepare_args(paths), runtime, expected_code=4)
        assert rejected == {'error': 'authorization-failed', 'ok': False}
        assert not paths['state'].exists()
        assert not paths['proposal'].exists()
        assert http.mutations == 0
        return

    prepared, _ = invoke(capsys, prepare_args(paths), runtime)
    assert prepared['mode'] == 'ASSUME'
    assert paths['proposal'].read_bytes() == discussion['body'].encode()
    route = pipeline.materialize(paths['proposal'], paths['private'], ROOT/'.agents/skills')
    assert route['pipeline'] == 'science' and route['skill'] == 'science-task-agent'
    contract = (paths['private']/'science-contract.yaml').read_bytes()
    assert hashlib.sha256(contract).hexdigest() == CONTRACT_SHA
    invoke(capsys, apply_assumptions_args(paths, FIXTURES/'assumptions-result.json'), runtime)
    state = TaskState.from_dict(json.loads(paths['state'].read_text()))
    assert state.source.repository == X and state.source.discussion_number == 34
    assert state.proposal.sha256 == canonical_proposal_hash(discussion['title'], discussion['body'])
    assert state.confirmation.confirmed_by_comment_id == marker['id']

    # Generation remains synthetic, but use a complete public Science package
    # and the actual Science validator JSON at the controller handoff. A
    # General six-key report would hide this integration's schema mismatch.
    from .test_science_validation_handoff import load_science_fixture, real_report
    science_fixture = load_science_fixture()
    import yaml
    requirements = yaml.safe_load(contract)['verification_contract']['requirements']
    monkeypatch.setattr(science_fixture, 'CONTRACT', contract.decode())
    monkeypatch.setattr(science_fixture, 'IDS', [item['id'] for item in requirements])

    def science_output(output):
        science_fixture.write_package(output).rename(output/'metric-task')
        config = output/'metric-task/task.toml'
        config.write_text(config.read_text().replace('name = "rsi/toy-science"', 'name = "rsi/metric-task"')
                          .replace('cpus = 2', 'cpus = 4'))
        report = real_report(science_fixture, paths, monkeypatch)
        assert report['ok'] is True and report['errors'] == 0, report['findings']
        assert report['profile'] == 'public' and report['superseded']
        assert report['public_science']['contract_sha256'] == CONTRACT_SHA
        assert report['public_science']['ids'] == [item['id'] for item in requirements]

    monkeypatch.setattr(lifecycle, 'make_task_output', science_output)
    publication = lifecycle.run_split_publication_lifecycle(paths, http, capsys)
    publication['publish_http'].assert_done()
    publication['publish_runner'].assert_done()
    final = TaskState.from_dict(json.loads(paths['state'].read_text()))
    assert final.phase is Phase.PUBLISHED
    assert final.source.repository == X and final.source.discussion_number == 34
    assert final.publication.repository_url == 'https://github.com/OpenRSI-Foundation/x-metric-task-d34'
    assert (paths['repository']/'metric-task/tests/science-contract.yaml').read_bytes() == contract
    lifecycle.assert_publication_reply(http.bot_comments[-1], final)
    replies = [request['json']['variables'] for request in http.requests
               if request['json'] and 'AddDiscussionTaskReply' in request['json']['query']]
    assert replies and all(reply['discussionId'] == discussion['id'] for reply in replies)
    sources = [request['json']['variables'] for request in http.requests
               if request['json'] and 'DiscussionTaskSource' in request['json']['query']]
    assert sources and all(source == {'owner': 'OpenRSI-Foundation', 'name': 'OpenRSI-X', 'number': 34}
                           for source in sources)


class CentralClient:
    """API-only boundary adapter for Skills intake and review (no live I/O)."""

    def __init__(self, discussion):
        self.discussion = copy.deepcopy(discussion)
        self.posted = []
        self.dispatched = []
        self.events = []
        self.sleep = self.clock = None

    def comments(self, discussion_id):
        assert discussion_id == self.discussion['id']
        return copy.deepcopy(self.posted)

    command_comments = comments

    def graphql(self, query, **fields):
        from automation.discussion_task import discussion_labels as labels
        if query == labels.LABEL_QUERY:
            assert fields['label'] == 'science task'
            return {'repository': {'nameWithOwner': X, 'label': {'id': 'L_science', 'name': 'science task'}}}
        if query == labels.ADD_LABEL:
            assert fields == {'labelable': self.discussion['id'], 'label': 'L_science'}
            self.discussion['labels']['nodes'] = [{'id': 'L_science', 'name': 'science task'}]
            return {}
        if query.lstrip().startswith('query'):
            assert fields == {'id': self.discussion['id']}
            return {'node': copy.deepcopy(self.discussion)}
        if 'updateDiscussionComment' in query:
            comment = next(c for c in self.posted if c['id'] == fields['commentId'])
            comment['body'] = fields['body']
            return {'updateDiscussionComment': {'comment': {'id': comment['id'], 'url': ''}}}
        assert 'addDiscussionComment' in query
        assert fields['discussionId'] == self.discussion['id']
        comment = {
            'id': f'DC_central_{len(self.posted)}', 'body': fields['body'],
            'author': {'login': BOT, '__typename': 'Bot'},
            'createdAt': '2026-10-24T00:00:00Z', 'updatedAt': '2026-10-24T00:00:00Z',
        }
        self.posted.append(comment)
        return {'addDiscussionComment': {'comment': {'id': comment['id'], 'url': ''}}}

    def read(self, args):
        assert args[0] == 'api'
        assert args[1].startswith('/repos/OpenRSI-Foundation/RSI-Skills/actions/workflows/discussion-task-worker.yml/runs?')
        return json.dumps({'workflow_runs': [], 'total_count': 0})

    def call(self, args):
        assert args[:4] == ['api', '--method', 'POST', '/repos/OpenRSI-Foundation/RSI-Skills/dispatches']
        assert args[4] == '-f'
        event = args[5].removeprefix('event_type=')
        assert event in {'discussion_proposal_review', 'discussion_task_command'}
        self.events.append(event)
        payload = {}
        for mode, argument in zip(args[6::2], args[7::2]):
            key, value = argument.split('=', 1)
            assert key.startswith('client_payload[') and key.endswith(']')
            payload[key[len('client_payload['):-1]] = int(value) if mode == '-F' else value
        self.dispatched.append(payload)
        return ''
