from __future__ import annotations

import json
import io
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from .test_recovery_checkpoint import fixture, write
from automation.discussion_task.recovery_checkpoint import restore_checkpoint, save_checkpoint
from automation.github_retry import GitHubTransientError, emit_retry_diagnostic
from automation.runner.github_recovery import GitHubAdapter, RecoveryController, Run, Store, classify_failure

ROOT = Path(__file__).resolve().parents[2]


def workflow():
    return yaml.load((ROOT / '.github/workflows/discussion-task-worker.yml').read_text(), Loader=yaml.BaseLoader)


def enabled(expression, context):
    def lookup(match):
        value = context.get(match[1], {})
        if match[2] == 'outcome':
            return repr(value.get('outcome', 'skipped'))
        return repr(value.get('outputs', {}).get(match[3], ''))
    expression = re.sub(r'steps\.([\w-]+)\.(outcome|outputs\.([\w-]+))', lookup, expression)
    expression = expression.replace('&&', ' and ').replace('||', ' or ')
    expression = re.sub(r'!(?!=)', ' not ', expression)
    return bool(eval(expression, {'__builtins__': {}, 'always': lambda: True, 'cancelled': lambda: False, 'success': lambda: True}))


@pytest.mark.parametrize(
    ('action', 'reserved', 'authorized', 'durable', 'push', 'reply'),
    [
        ('REPLY', True, False, False, False, True),
        ('NONE', True, False, False, False, False),
        ('RESUME', True, True, False, True, True),
        ('RESUME', False, True, True, True, True),
        ('RESUME', False, True, False, False, False),
        ('RESUME', True, False, False, False, False),
        ('RESUME', False, False, True, False, False),
    ],
)
def test_publisher_routes_durable_state_without_republishing(
    action, reserved, authorized, durable, push, reply,
):
    context = {
        'publication': {'outputs': {
            'action': action, 'reservation_present': str(reserved).lower(),
        }},
        'preflight': {'outputs': {'authorized': str(authorized).lower()}},
        'reservation-state-push': {'outcome': 'success' if durable else 'skipped'},
        'reservation-state-token-revoke': {'outcome': 'success' if durable else 'skipped'},
    }
    steps = workflow()['jobs']['publisher']['steps']
    # Evaluate the actual workflow gates in order, including the reservation
    # that survives after PUBLISHED. A reply must never enter content mutation.
    for step_id in (
        'checkpoint', 'target-token', 'content-authority', 'complete',
        'target-token-revoke', 'finalize', 'final-state-token',
        'final-state-push', 'final-state-token-revoke',
        'publication-reply-discussion-token',
    ):
        step = next(step for step in steps if step.get('id') == step_id)
        run = enabled(step['if'], context)
        expected = reply if step_id == 'publication-reply-discussion-token' else push
        assert run is expected, step['name']
        context[step_id] = {'outcome': 'success' if run else 'skipped'}
    for name in (
        'Retry accepted assumptions reply after publication',
        'Post authoritative publication reply',
    ):
        step = next(step for step in steps if step['name'] == name)
        assert enabled(step['if'], context) is reply


@pytest.mark.parametrize('already_applied', [False, True])
def test_real_workflow_resume_gates_skip_every_model_and_retain_push_reply_outputs(tmp_path, already_applied):
    prepared, proposed, controller, preparation, remote, outputs = fixture(tmp_path)
    # An exhausted generation can have full BLOCKED scientific feedback to post.
    outputs['apply']['result'] = 'BLOCKED'
    outputs['blocked-artifact'] = {'kind': 'internal-blocked', 'reply_artifact_sha256': 'd' * 64}
    archive = tmp_path / 'durable'; archive.mkdir()
    save_checkpoint(archive, run_id='123', attempt='1', skills_commit='b' * 40,
                    expected_head='1' * 40, preparation=preparation, proposed_state=proposed,
                    controller=controller, outputs=outputs, now=1000)
    if already_applied:
        import shutil
        shutil.rmtree(remote)
        shutil.copytree(proposed, remote)
        prepared['state_before'] = json.loads((remote / 'state.json').read_text())
        prepared['candidate_state'] = prepared['state_before']
        prepared['plan'] = {'mode': 'NOOP', 'feedback': [], 'processed_comment_ids': [], 'rejected_command_ids': []}
        prepared['confirm_comment_id'] = None
        write(preparation, prepared)
    recovered = tmp_path / 'recovered'
    result = restore_checkpoint(archive, run_id='123', skills_commit='b' * 40,
                                expected_head=('2' if already_applied else '1') * 40,
                                preparation=preparation, state_root=remote, controller=recovered,
                                workspace_run=tmp_path / 'new-workspace/run')
    assert result['restored']
    steps = workflow()['jobs']['agent']['steps']
    selected = next(step for step in steps if step.get('id') == 'completed')
    output = tmp_path / 'outputs'
    env = dict(os.environ, PYTHONPATH=str(ROOT), GITHUB_REPOSITORY='OpenRSI-Foundation/RSI-Skills',
               GITHUB_WORKSPACE=str(tmp_path), GITHUB_OUTPUT=str(output),
               RSI_CONTROLLER_ROOT=str(recovered), RSI_RESTORED='true')
    executed = subprocess.run(['bash', '-euc', selected['run']], env=env, cwd=tmp_path, capture_output=True, text=True)
    assert executed.returncode == 0, executed.stderr
    values = dict(line.split('=', 1) for line in output.read_text().splitlines())
    assert values['apply_result'] == 'BLOCKED'
    assert values['blocked_artifact_reply_artifact_sha256'] == 'd' * 64
    context = {
        'recovery': {'outputs': {'restored': 'true', 'already_applied': str(already_applied).lower()}},
        'event': {'outcome': 'success', 'outputs': {'dry_run': 'false'}},
        'prepare': {'outcome': 'success', 'outputs': {'mode': 'GENERATE'}},
        'assumptions': {'outcome': 'skipped', 'outputs': {'status': 'READY', 'phase': 'CONFIRMED', 'auto_bound': 'true'}},
        'completed': {'outcome': 'success', 'outputs': values},
        'state-write-token': {'outcome': 'success'},
        'state-push': {'outcome': 'skipped' if already_applied else 'success'},
        'reply-discussion-token': {'outcome': 'success'},
    }
    models = [step for step in steps if step.get('uses', '').endswith('codex-chatgpt')]
    assert models
    assert [step['name'] for step in models if enabled(step['if'], context)] == []
    write_token = next(step for step in steps if step.get('id') == 'state-write-token')
    assert enabled(write_token['if'], context) is (not already_applied)
    reply = next(step for step in steps if step['name'] == 'Post authoritative BLOCKED reply')
    assert enabled(reply['if'], context)


def test_checkpoint_save_precedes_first_state_write_token_and_every_model_is_gated():
    steps = workflow()['jobs']['agent']['steps']
    ids = [step.get('id') for step in steps]
    assert ids.index('recovery') > ids.index('prepare')
    assert ids.index('checkpoint-save') < ids.index('state-write-token')
    for step in steps:
        if step.get('uses', '').endswith('codex-chatgpt'):
            assert "steps.recovery.outputs.restored != 'true'" in step['if']


@pytest.mark.parametrize('job_name', ['agent', 'publisher'])
def test_private_uv_github_download_503_reaches_setup_recovery(job_name):
    setup = next(step for step in workflow()['jobs'][job_name]['steps']
                 if step.get('uses', '').startswith('astral-sh/setup-uv@'))
    failure = classify_failure(setup['name'], 'GitHub request returned error: 503', failed_at=200)
    assert failure is not None
    assert classify_failure(setup['name'], 'HTTP 403 permission denied', failed_at=200) is None
    assert classify_failure(setup['name'], 'Invalid uv version', failed_at=200) is None


def test_final_accepted_reply_outage_recovers_only_publisher_without_model(tmp_path, monkeypatch):
    jobs = workflow()['jobs']
    publisher = jobs['publisher']
    reply = next(step for step in publisher['steps']
                 if step['name'] == 'Retry accepted assumptions reply after publication')
    assert enabled(reply['if'], {
        'publication-reply-discussion-token': {'outcome': 'success'},
        'publication': {'outputs': {'action': 'REPLY'}},
    })
    diagnostic = io.StringIO()
    emit_retry_diagnostic(GitHubTransientError(503, operation='discussion.comment', first_failure_at=120), stream=diagnostic)
    # The external command boundary fails after its own short retry budget.
    # Execute the actual workflow shell to preserve its set -e failure behavior.
    script = 'python3() { printf "%s" "$RSI_TEST_DIAGNOSTIC" >&2; return 75; }\n' + reply['run']
    result = subprocess.run(['bash', '-euc', script], capture_output=True, text=True,
                            env=dict(os.environ, GITHUB_WORKSPACE=str(tmp_path),
                                     RSI_TEST_DIAGNOSTIC=diagnostic.getvalue()))
    assert result.returncode == 75
    publisher_conclusion = 'failure' if result.returncode and reply.get('continue-on-error') != 'true' else 'success'
    job_results = {'agent': 'success', 'publisher': publisher_conclusion}
    assert job_results == {'agent': 'success', 'publisher': 'failure'}
    assert publisher['needs'] == ['agent']

    run = Run('OpenRSI-Foundation/RSI-Skills', 71, 1, 'discussion-task-worker.yml',
              'completed', 'failure', 100, 200, 66)
    requests = []
    adapter = GitHubAdapter()

    def request(path, *, method='GET', text=False, **kwargs):
        requests.append((method, path))
        if path.endswith('/attempts/1/jobs?per_page=100'):
            return {'jobs': [
                {'id': 1, 'name': 'agent', 'conclusion': job_results['agent'], 'steps': []},
                {'id': 2, 'name': 'publisher', 'conclusion': job_results['publisher'],
                 'steps': [{'name': reply['name'], 'conclusion': 'failure',
                            'started_at': '1970-01-01T00:02:00Z', 'completed_at': '1970-01-01T00:03:20Z'}]},
            ]}
        if path.endswith('/jobs/2/logs'):
            return '1970-01-01T00:03:20Z ' + result.stderr
        assert method == 'POST' and path.endswith('/rerun-failed-jobs')
        return {}

    monkeypatch.setattr(adapter, '_request', request)
    monkeypatch.setattr(adapter, 'discover', lambda enabled_at: [run])
    monkeypatch.setattr(adapter, 'get_run', lambda repository, run_id: run)
    monkeypatch.setattr(adapter, 'superseded', lambda current: False)
    monkeypatch.setattr(adapter, 'dispatch_notice', lambda episode, status: None)
    control = RecoveryController(Store(tmp_path / 'recovery', enabled_at=100), adapter)
    control.tick(now=200)
    control.tick(now=800)
    assert ('POST', 'repos/OpenRSI-Foundation/RSI-Skills/actions/runs/71/rerun-failed-jobs') in requests
    rerun_jobs = [name for name, conclusion in job_results.items() if conclusion == 'failure']
    assert rerun_jobs == ['publisher']
    assert not [step for name in rerun_jobs for step in jobs[name]['steps']
                if step.get('uses', '').endswith('codex-chatgpt')]
