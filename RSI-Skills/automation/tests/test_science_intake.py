from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from automation.discussion_task import science_intake as intake
from automation.discussion_task import discussion_labels as labels
from automation.discussion_task.science_intake_github import GitHubRequestError, operation_marker
from automation.github_retry import GitHubTransientError
from automation.discussion_task.proposal import canonical_proposal_hash
from automation.discussion_task.science_intake_github import render_review_marker

YAML = """schema_version: rsi-science-contract/0.7-draft
task_id: synthetic-test
launch_ready: false
target: {}
research_contract: {}
verification_contract: {}
decision_and_feedback: {}
prior_results: []
execution: {}
"""
CONTRACT = '```yaml\n' + YAML + '```\n' 
NOW = '2026-10-25T01:00:00Z'


def discussion():
    return dict(id='D_science34', number=34, title='PRIVATE TITLE', body=CONTRACT,
                createdAt='2026-10-20T00:00:00Z', updatedAt=NOW,
                repository={'nameWithOwner': intake.SOURCE}, category={'name': 'Ideas'},
                author={'id': 'U_author', 'login': 'author', '__typename': 'User'}, closed=False,
                labels={'nodes': [], 'pageInfo': {'hasNextPage': False, 'endCursor': None}})


class Client:
    sleep = staticmethod(lambda _: None)
    clock = staticmethod(lambda: 0)

    def __init__(self, value=None):
        self.discussion = value or discussion()
        self.items, self.sent, self.runs, self.commands = [], [], [], []
        self.owner = False
        self.fail_post = False
        self.calls = []
        self.label_writes = []
        self.available_labels = {'science task': 'L_science', 'general task': 'L_general'}

    def comments(self, _):
        return deepcopy(self.items)

    def command_comments(self, _):
        return deepcopy(self.commands)

    def graphql(self, query, **fields):
        self.calls.append((query, fields))
        if query == labels.LABEL_QUERY:
            name = fields['label']
            node = {'name': name, 'id': self.available_labels[name]} if name in self.available_labels else None
            return {'repository': {'nameWithOwner': intake.SOURCE, 'label': node}}
        if query in (labels.ADD_LABEL, labels.REMOVE_LABEL):
            self.label_writes.append((query, fields))
            current = self.discussion['labels']['nodes']
            if query == labels.ADD_LABEL:
                name = next(name for name, node in self.available_labels.items() if node == fields['label'])
                if not any(node['id'] == fields['label'] for node in current):
                    current.append({'id': fields['label'], 'name': name})
            else:
                current[:] = [node for node in current if node['id'] != fields['label']]
            return {}
        if 'updateDiscussionComment' in query:
            comment = next(c for c in self.items if c['id'] == fields['commentId'])
            comment['body'] = fields['body']
            return {'updateDiscussionComment': {'comment': deepcopy(comment)}}
        if 'addDiscussionComment' in query:
            comment = {'id': f'DC_{len(self.items) + 1}', 'url': '', 'body': fields['body'],
                       'author': {'login': intake.BOT, '__typename': 'Bot'},
                       'createdAt': f'2026-10-25T01:00:{len(self.items):02d}Z',
                       'updatedAt': f'2026-10-25T01:00:{len(self.items):02d}Z'}
            self.items.append(comment)
            return {'addDiscussionComment': {'comment': deepcopy(comment)}}
        if '... on DiscussionComment' in query:
            return {'node': next((deepcopy(c) for c in self.commands if c['id'] == fields['id']), None)}
        return {'node': deepcopy(self.discussion)}

    def read(self, args):
        if '/memberships/' in args[1]:
            return json.dumps({'state': 'active', 'role': 'admin' if self.owner else 'member',
                               'user': {'login': args[1].rsplit('/', 1)[1]}})
        return json.dumps({'workflow_runs': self.runs})

    def call(self, args):
        self.sent.append(args)
        if self.fail_post:
            raise GitHubTransientError(operation='discussion.dispatch')
        return ''


def reader(body):
    if body.count('schema_version:') > 1:
        raise ValueError('ambiguous')
    return body.split('```yaml\n', 1)[1].split('```', 1)[0] if '```yaml\n' in body else None


def engine(client, **kwargs):
    return intake.Intake(client, intake.Policy('2026-10-24T00:00:00Z', frozenset({34})),
                         contract_reader=reader, **kwargs)


def command(client, body='/task', *, actor='author', node_id='DC_command', created=NOW):
    item = dict(id=node_id, body=body, createdAt=created, updatedAt=NOW,
                author={'id': 'U_' + actor, 'login': actor, '__typename': 'User'},
                discussion={'id': client.discussion['id'], 'repository': {'nameWithOwner': intake.SOURCE}})
    client.commands.append(item)
    return item


def trusted_review(client, *, decision='Pass', body=None, author=None, node_id='DC_review'):
    text = client.discussion['body'] if body is None else body
    review = dict(id=node_id, createdAt=NOW, updatedAt=NOW,
                  author=author or {'login': intake.BOT, '__typename': 'Bot'},
                  body=intake.SCIENCE_MARKER + '\n<!-- rubric-review-status:completed -->\n' +
                    render_review_marker(decision, canonical_proposal_hash(client.discussion['title'], text),
                                         client.discussion['id']))
    client.items.append(review)
    return review


def test_newer_reject_blocks_previous_pass_at_dispatch():
    client = Client(); passed = trusted_review(client)
    reject = trusted_review(client, decision='Reject', node_id='DC_new')
    reject['updatedAt'] = '2026-10-25T02:00:00Z'
    assert engine(client).dispatch(client.discussion, passed['id']) == 'superseded'
    assert not client.sent


def test_allowlist_and_required_cutoff():
    with pytest.raises(ValueError): intake.Policy('')
    with pytest.raises(ValueError): intake.Policy('2026-10-24')
    with pytest.raises(ValueError): intake.Policy(NOW, frozenset({True}))
    assert intake.Policy(NOW).accepts(discussion())  # Fresh edits of old proposals are eligible.
    assert intake.Policy(NOW, frozenset({34})).accepts(discussion())


def test_graphql_transport_keeps_private_variables_out_of_argv_and_cleans_files():
    inspected = []
    def call(args):
        assert 'PRIVATE BODY' not in ' '.join(args)
        path = Path(args[args.index('--input') + 1]); inspected.append(path)
        request = json.loads(path.read_text())
        assert request['variables']['body'] == 'PRIVATE BODY'
        assert path.stat().st_mode & 0o777 == 0o600
        return json.dumps({'data': {'ok': True}})
    client = intake.SafeGitHubClient(call=call)
    assert client.graphql('mutation($body:String!){do(body:$body)}', body='PRIVATE BODY') == {'ok': True}
    assert not inspected[0].exists()


def test_source_and_dispatch_tokens_are_scoped(monkeypatch):
    monkeypatch.setenv('SOURCE_GITHUB_TOKEN','secret-source'); monkeypatch.setenv('DISPATCH_GITHUB_TOKEN','secret-target')
    used = []
    def runner(args, **kwargs):
        used.append(kwargs['env']['GH_TOKEN'])
        assert 'SOURCE_GITHUB_TOKEN' not in kwargs['env']
        assert 'DISPATCH_GITHUB_TOKEN' not in kwargs['env']
        return SimpleNamespace(stdout='HTTP/2 200 OK\n\n{}', stderr='', returncode=0)
    client = intake.SafeGitHubClient(runner=runner)
    client.read(['api','/orgs/OpenRSI-Foundation/memberships/test'])
    client.read(['api','/repos/OpenRSI-Foundation/RSI-Skills/actions/runs'])
    assert used == ['secret-source','secret-target']


def test_pagination_lists_all_discussions_and_rejects_cursor_loops():
    calls = []
    def graphql(query, **fields):
        calls.append(fields['cursor'])
        return {'repository':{'discussions':{'nodes':[{'id':len(calls)}],
            'pageInfo':{'hasNextPage':len(calls)<2,'endCursor':'cursor'}}}}
    client = SimpleNamespace(graphql=graphql)
    assert list(intake.discussions(client)) == [{'id':1},{'id':2}]
    seen = {'repeat'}
    with pytest.raises(ValueError):
        intake.next_cursor({'pageInfo':{'hasNextPage':True,'endCursor':'repeat'}},seen)


def test_replies_paginate_and_preserve_exact_ids():
    client = intake.SafeGitHubClient(call=lambda _: '')
    client.comments = lambda _: [{'id':'DC_parent'}]
    def graphql(query, **fields):
        assert fields['id'] == 'DC_parent'
        page2 = fields['cursor'] is not None
        return {'node':{'replies':{'nodes':[{'id':'reply2' if page2 else 'reply1'}],
            'pageInfo':{'hasNextPage':not page2,'endCursor':'cursor'}}}}
    client.graphql = graphql
    assert [c['id'] for c in client.command_comments('D_34')] == ['DC_parent','reply1','reply2']


@pytest.mark.parametrize('suffix', ['target: {}\n', 'extra: [unterminated\n', 'extra: &cycle [*cycle]\n',
                                    'extra: .nan\n', 'extra: {1: value}\n', 'extra: '+ '['*65 + '0' + ']'*65])
def test_contract_parser_rejects_ambiguous_malformed_cyclic_or_unbounded_data(suffix):
    body = '```yaml\n' + YAML + suffix + '\n```\n'
    assert not intake.contract_is_valid(body, reader)


def test_contract_parser_accepts_acyclic_alias_without_changing_source():
    body = CONTRACT.replace('target: {}', 'target: &target {statement: synthetic}').replace('research_contract: {}', 'research_contract: *target')
    original = body
    assert intake.contract_is_valid(body, reader)
    assert body == original


def test_actor_queries_use_type_fragments():
    for query in [intake.LIST_QUERY, intake.DISCUSSION_QUERY, intake.COMMENT_QUERY, intake.REPLIES_QUERY]:
        assert 'author { id' not in query
        assert '... on User { id }' in query
        assert '... on Bot { id }' in query


def test_review_queued_once_then_trusted_pass_generates_once():
    client = Client()
    assert engine(client).process(client.discussion) == 'review_queued'
    assert engine(client).process(client.discussion) == 'review_queued'
    assert len(client.sent) == 1
    assert 'event_type=discussion_proposal_review' in client.sent[0]
    fields = dict(arg.split('=', 1) for arg in client.sent[0] if arg.startswith('client_payload['))
    assert set(fields) == {f'client_payload[{key}]' for key in
                          ('source_repository','discussion_number','discussion_node_id','proposal_sha256','review_episode')}
    assert len(fields['client_payload[review_episode]']) == 64
    assert not any('PRIVATE' in arg or 'schema_version' in arg for arg in client.sent[0])
    trusted_review(client)
    assert engine(client).process(client.discussion) == 'dispatched'
    assert engine(client).process(client.discussion) == 'already_dispatched'
    assert len(client.sent) == 2
    assert 'event_type=discussion_task_command' in client.sent[1]


def test_reject_never_queues_review_or_task_again():
    client = Client(); trusted_review(client, decision='Reject')
    for _ in range(2):
        assert engine(client).process(client.discussion) == 'reviewed'
    assert not client.sent


@pytest.mark.parametrize('body', ['', CONTRACT + CONTRACT])
def test_invalid_contract_does_not_dispatch(body):
    client = Client(); client.discussion['body'] = body
    assert engine(client).process(client.discussion) == 'reviewed'
    assert not client.sent
    assert 'No review was performed' in client.items[0]['body']


@pytest.mark.parametrize('forged', [True, False])
def test_forged_or_stale_review_queues_fresh_review(forged):
    client = Client()
    trusted_review(client, body=None if forged else 'old',
                   author={'login': 'attacker', '__typename': 'User'} if forged else None)
    assert engine(client).process(client.discussion) == 'review_queued'
    assert len(client.sent) == 1 and 'event_type=discussion_proposal_review' in client.sent[0]


@pytest.mark.parametrize('actor,owner,authorized', [('author',False,True),('maintainer',True,True),('stranger',False,False)])
def test_authorized_command_exact_id(actor, owner, authorized):
    client = Client(); trusted_review(client); client.owner = owner; command(client, actor=actor)
    assert engine(client).process(client.discussion) == ('commands_checked' if authorized else 'dispatched')
    assert any('DC_command' in arg for arg in client.sent[0]) == authorized


@pytest.mark.parametrize('edit', [False, True])
def test_commands_before_cutoff_or_edited_are_ignored(edit):
    client = Client(); trusted_review(client)
    item = command(client, body='/reset', created='2026-10-20T00:00:00Z' if not edit else NOW)
    if edit: item['updatedAt'] = '2026-10-25T02:00:00Z'
    assert engine(client).process(client.discussion) == 'dispatched'
    assert not any('discussion_task_reset' in arg for args in client.sent for arg in args)


def test_reset_reply_is_ignored():
    client = Client(); trusted_review(client)
    command(client, body='/reset')['replyTo'] = {'id': 'DC_parent'}
    assert engine(client).process(client.discussion) == 'dispatched'


def test_reset_invalid_contract_allowed_and_suppresses_same_version_automatic_generation():
    client = Client(); client.discussion['body'] = 'invalid'; command(client, body='/reset')
    assert engine(client).process(client.discussion) == 'commands_checked'
    assert engine(client).process(client.discussion) == 'commands_checked'
    assert len(client.sent) == 1 and 'event_type=discussion_task_reset' in client.sent[0]
    client.discussion['body'] = CONTRACT
    assert engine(client).process(client.discussion) == 'review_queued'
    assert len(client.sent) == 2


@pytest.mark.parametrize('prefix', ['Science', 'Discussion'])
@pytest.mark.parametrize('mode', ['review', 'task'])
def test_uncertain_dispatch_reconciles_after_restart_without_reposting(mode, prefix):
    client = Client(); client.fail_post = True
    if mode == 'task': trusted_review(client)
    with pytest.raises(GitHubTransientError):
        engine(client).process(client.discussion)
    assert len(client.sent) == 1
    assert engine(client).process(client.discussion) == ('review_pending' if mode == 'review' else 'pending')
    assert len(client.sent) == 1
    trigger = intake.review_episode(client.discussion, client.items) if mode == 'review' else 'DC_review'
    client.runs.append({'event':'repository_dispatch', 'display_title':
        f'{prefix} #34 {mode}:{trigger} origin:OpenRSI-Foundation/OpenRSI-X'})
    assert engine(client).process(client.discussion) == ('review_queued' if mode == 'review' else 'dispatched')
    assert len(client.sent) == 1


def test_review_reversion_is_a_new_episode_but_each_episode_queues_once():
    client = Client(); episodes = []
    for version in ('A','B','A'):
        client.discussion['body'] = CONTRACT + version
        assert engine(client).process(client.discussion) == 'review_queued'
        assert engine(client).process(client.discussion) == 'review_queued'
        episodes.append(next(v for v in client.sent[-1] if 'client_payload[review_episode]=' in v))
        review = trusted_review(client, decision='Reject', node_id='DC_review_' + str(len(episodes)))
        review['updatedAt'] = f'2026-10-25T02:00:0{len(episodes)}Z'
    assert len(set(episodes)) == len(client.sent) == 3


def test_review_accepted_journal_does_not_treat_model_failure_as_reject_or_repeat_spend():
    client = Client()
    assert engine(client).process(client.discussion) == 'review_queued'
    client.runs.append({'event':'repository_dispatch','conclusion':'failure','display_title':
        f'Science #34 review:{intake.review_episode(client.discussion, client.items)} origin:{intake.SOURCE}'})
    assert engine(client).process(client.discussion) == 'review_queued'
    assert len(client.sent) == 1
    assert not any('rsi-proposal-review:' in item['body'] for item in client.items)


def test_reset_remains_available_while_review_is_queued():
    client = Client()
    assert engine(client).process(client.discussion) == 'review_queued'
    command(client, body='/reset')
    assert engine(client).process(client.discussion) == 'commands_checked'
    assert 'event_type=discussion_task_reset' in client.sent[1]


def test_pending_review_command_held_without_approving_task():
    client = Client(); command(client)
    assert engine(client).process(client.discussion) == 'commands_checked'
    assert len(client.sent) == 1 and 'event_type=discussion_proposal_review' in client.sent[0]
    assert any('current passing Science' in item['body'] for item in client.items)


def test_preview_is_readonly():
    client = Client()
    assert engine(client, preview=True).process(client.discussion) == 'ready'
    assert not client.sent and not client.items and not client.label_writes


def intake_rows(domain, training):
    return (f'| Task Type | Domain | {domain} |\n'
            f'| Task Type | Involves model training | {training} |\n')


@pytest.mark.parametrize('domain,training,label,expected', [
    ('AI4AI', 'Yes', 'general task', 'wrong_pipeline'),
    ('AI4AI', 'No', 'general task', 'wrong_pipeline'),
    ('AI4Sci', 'Yes', 'science task', 'wrong_pipeline'),
    ('AI4Sci', 'No', 'science task', 'review_queued'),
])
def test_domain_labels_and_pipeline_matrix(domain, training, label, expected):
    client = Client()
    client.discussion['body'] = intake_rows(domain, training)
    if expected == 'review_queued':
        client.discussion['body'] += CONTRACT
    before = canonical_proposal_hash(client.discussion['title'], client.discussion['body'])
    assert engine(client).process(client.discussion) == expected
    assert [item['name'] for item in client.discussion['labels']['nodes']] == [label]
    assert bool(client.sent) == (expected == 'review_queued')
    assert canonical_proposal_hash(client.discussion['title'], client.discussion['body']) == before
    engine(client).process(client.discussion)
    assert len(client.label_writes) == 1


@pytest.mark.parametrize('domain,training,contract', [
    ('AI4AI', 'Yes', CONTRACT), ('AI4AI', 'No', CONTRACT),
    ('AI4Sci', 'Yes', CONTRACT), ('AI4Sci', 'No', ''),
])
def test_conflicting_contract_is_tagged_by_domain_but_never_reviewed(domain, training, contract):
    client = Client()
    client.discussion['body'] = intake_rows(domain, training) + contract
    trusted_review(client)
    assert engine(client).process(client.discussion) == 'invalid_intake'
    assert not client.sent
    expected = 'science task' if domain == 'AI4Sci' else 'general task'
    assert [item['name'] for item in client.discussion['labels']['nodes']] == [expected]


@pytest.mark.parametrize('rows', [
    '| Task Type | Domain | AI4Sci |\n',
    intake_rows('AI4Sci', 'No') + '| Task Type | Involves model training | Yes |\n',
    intake_rows('Unregistered', 'No'),
])
def test_malformed_intake_never_reviews_or_labels(rows):
    client = Client()
    client.discussion['body'] = rows + CONTRACT
    assert engine(client, preview=True).process(client.discussion) == 'invalid_intake'
    assert engine(client).process(client.discussion) == 'invalid_intake'
    assert not client.sent and not client.label_writes


def test_missing_domain_label_stops_before_review_dispatch():
    client = Client()
    client.available_labels = {}
    with pytest.raises(labels.MissingLabelError):
        engine(client).process(client.discussion)
    assert not client.sent and not client.items and not client.label_writes


def test_reset_remains_available_when_domain_labels_are_missing():
    client = Client()
    client.available_labels = {}
    command(client, body='/reset')
    assert engine(client).process(client.discussion) == 'commands_checked'
    assert 'event_type=discussion_task_reset' in client.sent[0]
    assert not client.label_writes


def test_queue_rechecks_version_and_latest_review_before_request():
    client = Client(); snapshot = deepcopy(client.discussion)
    client.discussion['body'] += 'edited'
    assert engine(client).queue_review(snapshot, []) == 'superseded'
    client = Client(); comments = client.comments('id'); trusted_review(client)
    assert engine(client).queue_review(client.discussion, comments) == 'superseded'
    assert not client.sent


def test_cli_fails_closed_and_never_exposes_private_errors(monkeypatch, capsys):
    monkeypatch.delenv('RSI_X_BOT_ENABLED', raising=False)
    assert intake.main([]) == 0
    monkeypatch.setenv('RSI_X_BOT_ENABLED','true'); monkeypatch.setenv('RSI_SCIENCE_PIPELINE_ENABLED','true')
    monkeypatch.setenv('GITHUB_REPOSITORY','PRIVATE BAD INPUT')
    assert intake.main([]) == 1
    assert 'PRIVATE' not in str(capsys.readouterr())


def test_workflow_reuses_only_existing_credentials_and_no_index_or_model_api():
    text = (Path(__file__).parents[2]/'.github/workflows/x-science-intake.yml').read_text()
    assert "github.repository == 'OpenRSI-Foundation/RSI-Skills'" in text
    assert 'secrets.RSI_DISPATCH_APP_PRIVATE_KEY' in text
    assert 'vars.RSI_X_INTAKE_START_AT' in text
    assert 'vars.RSI_X_BOT_ENABLED' in text and 'vars.RSI_SCIENCE_PIPELINE_ENABLED' in text
    assert 'cancel-in-progress: false' in text
    assert all(value not in text for value in ('RUBRIC','OPENAI','OpenRSI-Index','discussion.body',
        'discussion.title','upload-artifact','tee ','set -x','workflow_call'))
    assert "vars.RSI_X_CONTROL_RUNNER_ENABLED == 'true'" in text
    assert 'rsi-control-run-{0}-{1}-intake' in text
    assert 'SOURCE_GITHUB_TOKEN:' in text and 'DISPATCH_GITHUB_TOKEN:' in text
    assert 'default: true' in text


@pytest.mark.parametrize('prefix', ['Science', 'Discussion'])
def test_dispatch_run_reconciliation_requires_source_suffix_and_correct_event(prefix):
    from automation.discussion_task.science_intake_github import dispatch_exists
    client = Client(); episode = 'e' * 64
    request = {'event_type':'discussion_proposal_review','client_payload':{
        'source_repository':intake.SOURCE,'discussion_number':34,'review_episode':episode}}
    client.runs = [{'display_title':f'{prefix} #34 review:{episode}','event':'repository_dispatch'}]
    assert not dispatch_exists(client, request)
    client.runs[0]['display_title'] += ' origin:' + intake.SOURCE
    assert dispatch_exists(client, request)
    client.runs[0]['event'] = 'workflow_dispatch'
    assert not dispatch_exists(client, request)

def test_reset_before_first_review_stops_automatic_same_version_review():
    client = Client(); command(client, body='/reset')
    assert engine(client).process(client.discussion) == 'commands_checked'
    assert engine(client).process(client.discussion) == 'commands_checked'
    assert len(client.sent) == 1 and 'event_type=discussion_task_reset' in client.sent[0]
    client.discussion['body'] += '\nNew version'
    assert engine(client).process(client.discussion) == 'review_queued'

@pytest.mark.parametrize('status,body,stderr,transient', [
    (403, '{"message":"resource inaccessible"}', 'PRIVATE TOKEN', False),
    (403, '{"message":"secondary rate limit"}', 'PRIVATE TOKEN', True),
    (503, 'PRIVATE RESPONSE', 'PRIVATE TOKEN', True),
    (404, 'PRIVATE RESPONSE', 'PRIVATE TOKEN', False),
])
def test_http_failures_keep_private_payloads_out_of_errors(status, body, stderr, transient):
    from automation.discussion_task.science_intake_github import _gh_once
    def runner(*args, **kwargs):
        return SimpleNamespace(returncode=1, stdout=f'HTTP/2 {status}\n\n{body}', stderr=stderr)
    with pytest.raises(GitHubTransientError if transient else GitHubRequestError) as caught:
        _gh_once(['api','private'], runner=runner)
    assert 'PRIVATE' not in str(caught.value)


def test_comment_retry_reconciles_accepted_mutation_without_duplicate():
    client = Client(); original = client.graphql
    def graphql(query, **fields):
        result = original(query, **fields)
        if 'addDiscussionComment' in query:
            raise GitHubTransientError(operation='discussion.github')
        return result
    client.graphql = graphql
    assert engine(client).note(client.discussion, 'Private notice', 'intake.test', 'episode')['id'] == 'DC_1'
    assert len(client.items) == 1


def test_comments_reject_wrong_discussion_and_cursor_cycles():
    client = intake.SafeGitHubClient(call=lambda _: '')
    client.graphql = lambda *args, **kwargs: {'node':{'id':'different'}}
    with pytest.raises(GitHubRequestError): client.comments('expected')
    client.graphql = lambda *args, **kwargs: {'node':{'id':'expected','comments':{
        'nodes':[], 'pageInfo':{'hasNextPage':True,'endCursor':'same'}}}}
    with pytest.raises(ValueError, match='pagination'): client.comments('expected')


def test_dispatch_reconciliation_paginates_until_exact_run():
    from automation.discussion_task.science_intake_github import dispatch_exists
    client = Client(); calls = []
    request = {'event_type':'discussion_proposal_review','client_payload':{
        'source_repository':intake.SOURCE,'discussion_number':34,'review_episode':'e'*64}}
    def read(args):
        calls.append(args)
        return json.dumps({'workflow_runs': ([{}]*100 if len(calls)==1 else [{
            'event':'repository_dispatch', 'display_title':f'Science #34 review:{"e"*64} origin:{intake.SOURCE}'}])})
    client.read = read
    assert dispatch_exists(client, request)
    assert len(calls) == 2 and 'page=2' in calls[1][1]


def test_operation_marker_rejects_untrusted_identity_injection():
    for value in ('injected\nbody', '<!-- marker -->', 'a'*201):
        with pytest.raises(ValueError): operation_marker('intake.test', 'run', value)


def test_completed_marker_is_compatible_with_existing_worker_authority():
    from automation.discussion_task.proposal import parse_review_marker
    digest = canonical_proposal_hash('title','body')
    marker = parse_review_marker(render_review_marker('Pass',digest,'D_1'),'D_1')
    assert marker.schema == 2 and marker.decision == 'Pass' and marker.proposal_sha256 == digest


def test_pending_review_without_run_posts_one_uncertain_delivery_notice_without_resubmitting():
    client = Client(); client.fail_post = True
    with pytest.raises(GitHubTransientError):
        engine(client).process(client.discussion)
    for _ in range(3):
        assert engine(client).process(client.discussion) == 'review_pending'
    assert len(client.sent) == 1
    notices = [item for item in client.items if 'Review request delivery is uncertain:' in item['body']]
    assert len(notices) == 1
    assert 'maintainer must verify' in notices[0]['body']
    assert 'repair the pending request journal' in notices[0]['body']
    assert 'Posting /task does not retry' in notices[0]['body']
    command(client)
    assert engine(client).process(client.discussion) == 'commands_checked'
    assert len(client.sent) == 1
    assert len([item for item in client.items if 'Review request delivery is uncertain:' in item['body']]) == 1


@pytest.mark.parametrize("version, accepted", [
    ("0.7-draft", True), ("0.8-draft", True), ("0.9-draft", False), ("0.10-draft", False),
])
def test_contract_parser_accepts_current_and_historical_versions(version, accepted):
    body = CONTRACT.replace("0.7-draft", version)
    assert intake.contract_is_valid(body, reader) is accepted


def test_current_contract_keeps_exact_source_for_review():
    client = Client()
    client.discussion["body"] = CONTRACT.replace("0.7-draft", "0.8-draft")
    # The structural parser must preserve the exact bytes handed to review.
    raw = reader(client.discussion["body"])
    assert intake.contract_is_valid(client.discussion["body"], reader)
    assert "0.8-draft" in raw
