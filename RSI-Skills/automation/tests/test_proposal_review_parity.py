"""Behavioral regression tests for Science review transport parity."""
import base64
import json
from pathlib import Path

import pytest

from automation.discussion_task import proposal_evidence as evidence
from automation.discussion_task.science_intake_github import review_progress, operation_marker
from automation.discussion_task import science_proposal_review as review
from automation.tests.test_science_proposal_review import Client, payload, result
from automation.discussion_task.render import render_science_request


@pytest.mark.parametrize("ack_before_start", [True, False])
def test_worker_handoff_does_not_supersede_its_own_request(monkeypatch, ack_before_start):
    """Exercise real intake/worker IDs, including a fast worker before the ACK."""
    client = Client()
    request = payload(client)
    common = dict(episode_id=request['review_episode'], bot_login=review.BOT)
    review_progress(client, 'D_test', render_science_request('review', accepted=False),
                    operation='intake.review-pending', **common)

    def acknowledge():
        review_progress(client, 'D_test', render_science_request('review', accepted=True),
                        operation='intake.review-accepted', **common)

    if ack_before_start:
        acknowledge()
    monkeypatch.setenv('GITHUB_RUN_ID', '123')
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '1')
    for _ in range(2):
        review_progress(client, 'D_test', '<!-- rubric-review-status:running -->\nrunning',
                        operation='intake.review-running', run_id='123-1',
                        attempt_id='123-1', **common)
    if not ack_before_start:
        acknowledge()
    assert len(client.notes) == 2
    receipt = client.notes[0]['body']
    assert 'request accepted' in receipt
    assert 'superseded' not in receipt
    assert operation_marker('intake.review-pending', 'x-intake-v1', request['review_episode']) in receipt
    assert operation_marker('intake.review-accepted', 'x-intake-v1', request['review_episode']) in receipt
    worker_id = client.notes[1]['id']
    review.publish_review(client, request, result())
    assert len(client.notes) == 2
    assert client.notes[0]['body'] == receipt
    assert client.notes[1]['id'] == worker_id
    assert 'Science proposal review: Pass' in client.notes[1]['body']
    assert 'superseded' not in client.notes[1]['body']


def test_progress_preserves_dispatch_journal_and_final_authority():
    client = Client()
    request = payload(client)
    common = dict(episode_id=request['review_episode'], bot_login=review.BOT)
    for operation, message in [
        ('intake.review-pending', 'queued'),
        ('intake.review-running', '<!-- rubric-review-status:running -->\nrunning'),
        ('intake.review-accepted', 'accepted'),
    ]:
        review_progress(client, 'D_test', message, operation=operation, **common)
    assert len(client.notes) == 1
    assert 'running' in client.notes[0]['body']
    assert operation_marker('intake.review-pending', 'x-intake-v1', request['review_episode']) in client.notes[0]['body']
    review.publish_review(client, request, result())
    assert len(client.notes) == 1
    assert 'Science proposal review: Pass' in client.notes[0]['body']
    assert client.notes[0]['body'].endswith(operation_marker('intake.review', 'x-intake-v1', request['review_episode']))
    with pytest.raises(review.StaleReview):
        review.notify_failure(client, request, '123')


def test_images_and_repository_are_staged_with_explicit_coverage(tmp_path):
    sha = 'a' * 40
    png = b'\x89PNG\r\n\x1a\nimage'
    calls = []
    def download(url):
        calls.append(url)
        if url.endswith('/image.png'):
            return png
        if '/commits/' in url:
            return json.dumps({'sha': sha}).encode()
        if '/readme?' in url:
            assert url.endswith('?ref=' + sha)
            return json.dumps({'encoding': 'base64', 'path': 'README.md',
                               'content': base64.b64encode(b'precise source').decode()}).encode()
        return json.dumps({'private': False, 'default_branch': 'main'}).encode()
    records = evidence.prepare_evidence('![figure](https://user-images.githubusercontent.com/image.png)\nhttps://github.com/example/repo', tmp_path, download=download)
    assert len(records) == 2
    assert records[0]['status'] == 'available'
    assert records[1]['commit'] == sha
    assert records[1]['coverage'].startswith('Only this file')
    assert (tmp_path / records[1]['path'].removeprefix('run/')).read_text() == 'precise source'


def test_unavailable_and_external_images_are_recorded_without_fetch(tmp_path):
    calls = []
    records = evidence.prepare_evidence('![x](https://127.0.0.1/image.png)', tmp_path,
                                         download=lambda url: calls.append(url))
    assert not calls
    assert records[0]['status'] == 'unavailable'
    assert 'not read' in records[0]['note']


def test_no_repository_is_required(tmp_path):
    assert evidence.prepare_evidence('A mathematical conjecture.', tmp_path,
        download=lambda _: pytest.fail('should not fetch')) == []


def test_redirects_cannot_escape_public_hosts():
    for url in ['http://api.github.com/x', 'https://localhost/x',
                'https://api.github.com:443@evil.test/x', 'https://api.github.com:8000/x']:
        with pytest.raises(ValueError):
            evidence.checked_url(url)


def test_workflow_cancels_reviews_but_not_task_runs():
    text = (Path(__file__).parents[2] / '.github/workflows/discussion-task-worker.yml').read_text()
    assert "'review' || 'task'" in text
    assert "cancel-in-progress: ${{ github.event.action == 'discussion_proposal_review' }}" in text


def test_new_episode_preserves_dispatch_receipts():
    client = Client()
    common = dict(bot_login=review.BOT, operation='intake.review-pending')
    review_progress(client, 'D_test', 'queued', episode_id='a' * 64, **common)
    review_progress(client, 'D_test', 'new queued', episode_id='b' * 64, **common)
    assert 'status:superseded' not in client.notes[0]['body']
    assert len(client.notes) == 2


def test_new_episode_retires_only_running_review_on_worker_start():
    client = Client()
    common = dict(bot_login=review.BOT)
    review_progress(client, 'D_test', '<!-- rubric-review-status:running --> old run',
                    operation='intake.review-running', episode_id='a' * 64,
                    attempt_id='123-1', **common)
    review_progress(client, 'D_test', 'new request', operation='intake.review-pending',
                    episode_id='b' * 64, **common)
    assert 'status:running' in client.notes[0]['body']
    review_progress(client, 'D_test', '<!-- rubric-review-status:running --> new run',
                    operation='intake.review-running', episode_id='b' * 64,
                    attempt_id='124-1', **common)
    assert 'status:superseded' in client.notes[0]['body']
    assert 'superseded' not in client.notes[1]['body']
    assert 'status:running' in client.notes[2]['body']


@pytest.mark.parametrize("ref", ["release/science", None])
def test_declared_repository_files_use_one_pinned_revision(tmp_path, ref):
    sha = "b" * 40
    calls = []
    def download(url):
        calls.append(url)
        if "/commits/" in url:
            return json.dumps({"sha": sha}).encode()
        if "/contents/" in url or "/readme?" in url:
            assert url.endswith("?ref=" + sha)
            path = "proof.txt" if "/contents/" in url else "README.md"
            return json.dumps({"encoding":"base64", "path":path,
                "content":base64.b64encode(path.encode()).decode()}).encode()
        return json.dumps({"private":False, "default_branch":"main"}).encode()
    body = "| Repository URL | https://github.com/example/repo |\n| Repository evidence paths | `proof.txt` |"
    if ref:
        body += "\n| Exact ref | `" + ref + "` |"
    records = evidence.prepare_evidence(body,tmp_path,download=download)
    assert {r["repository_path"] for r in records} == {"README.md", "proof.txt"}
    assert all(r["commit"] == sha and r["requested_ref"] == (ref or "main") for r in records)
    assert len([u for u in calls if "/commits/" in u]) == 1


def test_rerun_has_own_comment_and_preserves_finished_attempt():
    client = Client()
    common = dict(episode_id='a' * 64, bot_login=review.BOT)
    def post(attempt, operation, body):
        return review_progress(client, 'D_test', body, operation=operation,
                               run_id=attempt, attempt_id=attempt, **common)
    first = post('123-1', 'intake.review-running', '<!-- rubric-review-status:running -->')
    post('123-1', 'intake.review-failure', '<!-- rubric-review-status:failed --> first error')
    previous = client.notes[0]['body']
    second = post('123-2', 'intake.review-running', '<!-- rubric-review-status:running -->')
    assert first['id'] != second['id']
    assert client.notes[0]['body'] == previous
    post('123-2', 'intake.review-running', '<!-- rubric-review-status:running -->')
    assert len(client.notes) == 2  # transport retry is idempotent
    post('123-2', 'intake.review', '<!-- rubric-review-status:completed --> final result')
    assert len(client.notes) == 2
    assert 'final result' in client.notes[1]['body']
    assert client.notes[0]['body'] == previous


def test_new_attempt_retires_unfinished_comment_and_blocks_late_publication():
    client = Client()
    common = dict(episode_id='a' * 64, bot_login=review.BOT)
    for attempt in ('123-1', '123-2'):
        review_progress(client, 'D_test', '<!-- rubric-review-status:running -->',
                        operation='intake.review-running', run_id=attempt, attempt_id=attempt, **common)
    assert 'status:superseded' in client.notes[0]['body']
    previous = [n['body'] for n in client.notes]
    review_progress(client, 'D_test', '<!-- rubric-review-status:running -->',
                    operation='intake.review-running', run_id='123-1', attempt_id='123-1', **common)
    assert [n['body'] for n in client.notes] == previous
    review_progress(client, 'D_test', '<!-- rubric-review-status:completed --> stale result',
                    operation='intake.review', attempt_id='123-1', **common)
    assert [n['body'] for n in client.notes] == previous


def test_controller_publishes_into_current_attempt(monkeypatch):
    client = Client()
    request = payload(client)
    monkeypatch.setenv('GITHUB_RUN_ID', '123')
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '2')
    common = dict(episode_id=request['review_episode'], bot_login=review.BOT)
    review_progress(client, 'D_test', '<!-- rubric-review-status:failed --> old',
                    operation='intake.review-failure', attempt_id='123-1', **common)
    review_progress(client, 'D_test', '<!-- rubric-review-status:running -->',
                    operation='intake.review-running', attempt_id='123-2', **common)
    review.publish_review(client, request, result())
    assert len(client.notes) == 2
    assert 'status:failed' in client.notes[0]['body']
    assert 'Science proposal review: Pass' in client.notes[1]['body']


def test_cancellation_notification_uses_valid_workflow_context():
    import yaml
    workflow = yaml.safe_load((review.ROOT / ".github/workflows/discussion-task-worker.yml").read_text())
    steps = workflow["jobs"]["proposal_review"]["steps"]
    cleanup = next(step for step in steps if step["name"] == "Report incomplete proposal review")
    assert "always()" in cleanup["if"] and "cancelled()" in cleanup["if"]
    # Status functions are allowed in step.if, not in step.env.
    assert cleanup["env"]["RSI_REVIEW_CANCELLED"] == "${{ job.status == 'cancelled' }}"
    publication_token = next(step for step in steps if step.get("id") == "review-publication-token")
    assert publication_token["if"] == "always() && steps.proposal-source.outcome == 'success'"
