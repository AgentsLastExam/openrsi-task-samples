from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest

from automation.discussion_task.recovery_checkpoint import (
    CheckpointError, restore_checkpoint, save_checkpoint,
)
from .test_publish import state


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def fixture(tmp_path):
    current = state().to_dict()
    before = copy.deepcopy(current)
    before['phase'] = 'CONFIRMED'
    before['result'] = None
    preparation = {
        'schema': 1,
        'dispatch': {'source_repository': 'OpenRSI-Foundation/OpenRSI-Index', 'discussion_number': 128, 'discussion_node_id': 'D_kw128', 'triggering_comment_node_id': 'DC_confirm', 'trigger_kind': 'comment'},
        'state_before': before, 'candidate_state': before,
        'plan': {'mode': 'GENERATE', 'feedback': ['Keep complete scientific feedback'], 'processed_comment_ids': ['DC_confirm'], 'rejected_command_ids': []},
        'confirm_comment_id': 'DC_confirm', 'viewer_login': 'bot',
        'authorized_actors': [{'login': 'task-author', 'id': 42}],
        'comments': {'schema': 1, 'comments': [
            {'node_id': 'DC_confirm', 'body': '/task confirm', 'author_login': 'task-author', 'author_id': 42, 'created_at': '2026-09-13T00:00:00Z', 'updated_at': '2026-09-13T00:00:00Z'},
        ]},
        'public_input_sha256': {'proposal': 'd' * 64, 'feedback': 'e' * 64, 'comments': 'f' * 64},
    }
    proposed = tmp_path / 'controller' / 'proposed-state'
    write(proposed / 'state.json', current)
    write(proposed / 'agent' / 'generation-result.json', {'full': 'scientific model output'})
    write(proposed / 'controller' / 'blocked-reply.json', {'text': 'Complete scientific feedback' * 100})
    controller = tmp_path / 'controller'
    write(controller / 'blocked-reply.json', {'text': 'Complete scientific feedback' * 100})
    prep = tmp_path / 'workspace' / 'run' / 'preparation.json'
    write(prep, preparation)
    remote = tmp_path / 'state'
    write(remote / 'state.json', before)
    outputs = {'prepare': {'mode': 'GENERATE', 'changed': 'true', 'state_changed': 'false', 'preparation_sha256': 'a' * 64}, 'apply': {'result': 'PASS', 'changed': 'true', 'validation_attestation_sha256': 'b' * 64, 'task_tree_sha256': 'c' * 64}, 'selection': {'slug': 'safe-task'}}
    return preparation, proposed, controller, prep, remote, outputs


@pytest.mark.parametrize('push_already_succeeded', [False, True])
def test_teardown_and_resume_preserves_full_output_without_model(tmp_path, push_already_succeeded):
    preparation, proposed, controller, prep, remote, outputs = fixture(tmp_path)
    archive = tmp_path / 'durable'
    archive.mkdir()
    save_checkpoint(archive, run_id='123', attempt='1', skills_commit='b' * 40,
                    expected_head='1' * 40, preparation=prep, proposed_state=proposed,
                    controller=controller, outputs=outputs, now=1000)
    if push_already_succeeded:
        import shutil
        shutil.rmtree(remote)
        shutil.copytree(proposed, remote)
        preparation['state_before'] = json.loads((proposed / 'state.json').read_text())
        preparation['candidate_state'] = copy.deepcopy(preparation['state_before'])
        preparation['plan'] = {'mode': 'NOOP', 'feedback': [], 'processed_comment_ids': [], 'rejected_command_ids': []}
        preparation['confirm_comment_id'] = None
    preparation['comments']['comments'].append({'node_id': 'DC_notice', 'body': 'Retrying soon', 'author_login': 'bot', 'author_id': 100, 'created_at': '2026-09-13T00:01:00Z', 'updated_at': '2026-09-13T00:01:00Z'})
    write(prep, preparation)
    restored = tmp_path / 'new-controller'
    result = restore_checkpoint(archive, run_id='123', skills_commit='b' * 40,
                                expected_head=('2' if push_already_succeeded else '1') * 40,
                                preparation=prep, state_root=remote, controller=restored,
                                workspace_run=tmp_path / 'new-workspace' / 'run', now=1100)
    model_calls = []
    if not result['restored']:
        model_calls.append('expensive Codex')
    assert model_calls == []
    assert result['already_applied'] is push_already_succeeded
    assert result['outputs'] == outputs
    assert (restored / 'blocked-reply.json').read_bytes() == (controller / 'blocked-reply.json').read_bytes()
    assert (restored / 'proposed-state' / 'agent' / 'generation-result.json').read_bytes() == (proposed / 'agent' / 'generation-result.json').read_bytes()
    assert list((archive / 'trusted' / '123').iterdir())


@pytest.mark.parametrize('change', ['proposal', 'feedback', 'reset', 'state', 'trigger', 'skills'])
def test_changed_context_rejects_checkpoint_without_overwriting(tmp_path, change):
    preparation, proposed, controller, prep, remote, outputs = fixture(tmp_path)
    archive = tmp_path / 'durable'; archive.mkdir()
    save_checkpoint(archive, run_id='123', attempt='1', skills_commit='b' * 40,
                    expected_head='1' * 40, preparation=prep, proposed_state=proposed,
                    controller=controller, outputs=outputs, now=1000)
    if change == 'proposal':
        preparation['candidate_state']['proposal']['sha256'] = '9' * 64
    elif change in {'feedback', 'reset'}:
        added = dict(preparation['comments']['comments'][0], node_id='DC_new', body='/reset' if change == 'reset' else '/task use another dataset')
        preparation['comments']['comments'].append(added)
    elif change == 'trigger':
        preparation['dispatch']['triggering_comment_node_id'] = 'DC_other'
    write(prep, preparation)
    restored = tmp_path / 'new-controller'
    result = restore_checkpoint(archive, run_id='123', skills_commit=('9' if change == 'skills' else 'b') * 40,
                                expected_head=('9' if change == 'state' else '1') * 40,
                                preparation=prep, state_root=remote, controller=restored,
                                workspace_run=tmp_path / 'new-workspace' / 'run', now=1100)
    assert result['restored'] is False
    assert not restored.exists()


def test_untrusted_checkpoint_and_credential_files_are_rejected(tmp_path):
    preparation, proposed, controller, prep, remote, outputs = fixture(tmp_path)
    archive = tmp_path / 'durable'; archive.mkdir()
    write(controller / 'auth.json', {'access_token': 'never archive'})
    with pytest.raises(CheckpointError):
        save_checkpoint(archive, run_id='123', attempt='1', skills_commit='b' * 40,
                        expected_head='1' * 40, preparation=prep, proposed_state=proposed,
                        controller=controller, outputs=outputs, now=1000)
    assert not (archive / 'trusted' / '123' / '1').exists()


@pytest.mark.parametrize('tamper', ['content', 'permissions', 'symlink'])
def test_tampered_archive_fails_closed_before_restore_writes(tmp_path, tamper):
    _, proposed, controller, prep, remote, outputs = fixture(tmp_path)
    archive = tmp_path / 'durable'
    archive.mkdir()
    saved = save_checkpoint(archive, run_id='123', attempt='1', skills_commit='b' * 40,
                            expected_head='1' * 40, preparation=prep, proposed_state=proposed,
                            controller=controller, outputs=outputs)
    target = saved / 'controller/blocked-reply.json'
    if tamper == 'content':
        target.write_text('changed after trusted save')
    elif tamper == 'permissions':
        target.chmod(0o644)
    else:
        target.unlink()
        target.symlink_to(controller / 'blocked-reply.json')
    restored = tmp_path / 'new-controller'
    previous_state = (remote / 'state.json').read_bytes()
    with pytest.raises(CheckpointError):
        restore_checkpoint(archive, run_id='123', skills_commit='b' * 40,
                           expected_head='1' * 40, preparation=prep, state_root=remote,
                           controller=restored, workspace_run=tmp_path / 'new-workspace/run')
    assert not restored.exists()
    assert (remote / 'state.json').read_bytes() == previous_state


def test_scientific_auth_fixture_and_executable_survive_without_filename_filtering(tmp_path):
    _, proposed, controller, prep, remote, outputs = fixture(tmp_path)
    write(proposed / 'agent/output/tests/fixtures/auth.json', {'scenario': 'scientific fixture, not credentials'})
    script = proposed / 'agent/output/run.sh'
    script.write_text('#!/bin/sh\nexit 0\n')
    script.chmod(0o755)
    archive = tmp_path / 'durable'
    archive.mkdir()
    save_checkpoint(archive, run_id='123', attempt='1', skills_commit='b' * 40,
                    expected_head='1' * 40, preparation=prep, proposed_state=proposed,
                    controller=controller, outputs=outputs)
    restored = tmp_path / 'new-controller'
    result = restore_checkpoint(archive, run_id='123', skills_commit='b' * 40,
                                expected_head='1' * 40, preparation=prep, state_root=remote,
                                controller=restored, workspace_run=tmp_path / 'new-workspace/run')
    assert result['restored']
    assert json.loads((remote / 'agent/output/tests/fixtures/auth.json').read_text()) == {
        'scenario': 'scientific fixture, not credentials',
    }
    assert (remote / 'agent/output/run.sh').stat().st_mode & 0o100


def test_real_git_head_reconciles_lost_push_despite_fresh_uncommitted_observations(tmp_path):
    import shutil
    import subprocess

    prepared, proposed, controller, prep, remote, outputs = fixture(tmp_path)
    archive = tmp_path / 'durable'
    archive.mkdir()
    save_checkpoint(archive, run_id='123', attempt='1', skills_commit='b' * 40,
                    expected_head='1' * 40, preparation=prep, proposed_state=proposed,
                    controller=controller, outputs=outputs)
    shutil.rmtree(remote)
    shutil.copytree(proposed, remote)
    for arguments in (
        ['init', '--quiet'], ['add', '--all'],
        ['-c', 'user.name=Checkpoint Test', '-c', 'user.email=checkpoint@example.invalid',
         '-c', 'commit.gpgsign=false', 'commit', '--quiet', '-m', 'published proposed State'],
    ):
        subprocess.run(['git', *arguments], cwd=remote, check=True, capture_output=True)
    prepared['candidate_state'] = json.loads((remote / 'state.json').read_text())
    prepared['state_before'] = prepared['candidate_state']
    prepared['plan'] = {'mode': 'NOOP'}
    prepared['confirm_comment_id'] = None
    write(prep, prepared)
    write(remote / 'agent/new-local-observation.json', {'not': 'part of Git HEAD'})
    result = restore_checkpoint(archive, run_id='123', skills_commit='b' * 40,
                                expected_head='2' * 40, preparation=prep, state_root=remote,
                                controller=tmp_path / 'new-controller',
                                workspace_run=tmp_path / 'new-workspace/run')
    assert result['restored'] and result['already_applied']
