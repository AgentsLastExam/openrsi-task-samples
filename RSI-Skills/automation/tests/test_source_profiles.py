import os
from pathlib import Path
import subprocess
import sys
import pytest
from automation.discussion_task.source import profile

ROOT = Path(__file__).resolve().parents[2]


def test_namespaces_are_disjoint_and_index_is_stable():
    old = profile("OpenRSI-Foundation/OpenRSI-Index")
    new = profile("OpenRSI-Foundation/OpenRSI-X")
    assert old.state_branch(34) == "discussion/34"
    assert new.state_branch(34) == "science-x/discussion/34"
    assert old.category == "Task Ideas" and new.category == "Ideas"
    with pytest.raises(ValueError): profile("attacker/repository")
    with pytest.raises(ValueError): new.state_branch(True)


@pytest.mark.parametrize("repository", ["OpenRSI-Foundation/OpenRSI-Index", "OpenRSI-Foundation/OpenRSI-X"])
def test_state_and_dispatch_reject_cross_origin(repository):
    code = r'''from automation.discussion_task.source import SOURCE
from automation.discussion_task.state import _validate_source
from automation.discussion_task.cli import _dispatch, InvalidInput
from automation.discussion_task.generated_tree import repository_name
other = "OpenRSI-Foundation/OpenRSI-X" if SOURCE.name == "OpenRSI-Index" else "OpenRSI-Foundation/OpenRSI-Index"
source = dict(repository=SOURCE.repository, discussion_number=34, discussion_node_id="D_34", discussion_url=f"https://github.com/{SOURCE.repository}/discussions/34", author_login="author", author_id=1)
assert _validate_source(source).repository == SOURCE.repository
source.update(repository=other, discussion_url=f"https://github.com/{other}/discussions/34")
try: _validate_source(source)
except ValueError: pass
else: raise AssertionError("cross-origin state accepted")
try: _dispatch(dict(source_repository=other,discussion_number=34,discussion_node_id="D_34",triggering_comment_node_id="DC_34",trigger_kind="proposal_pass"))
except InvalidInput: pass
else: raise AssertionError("cross-origin dispatch accepted")
assert repository_name("example",34) == SOURCE.task_prefix + "example-d34"
'''
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                            env={**os.environ,"RSI_SOURCE_REPOSITORY":repository},capture_output=True,text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('repository', ['OpenRSI-Foundation/OpenRSI-Index', 'OpenRSI-Foundation/OpenRSI-X', 'outsider/repo'])
def test_actual_worker_payload_step_exports_only_allowlisted_origin(tmp_path,repository):
    import json
    import yaml
    workflow=yaml.safe_load((ROOT/'.github/workflows/discussion-task-worker.yml').read_text())
    step=next(s for s in workflow['jobs']['agent']['steps'] if s['name']=='Validate dispatch payload')
    event=tmp_path/'event.json';output=tmp_path/'out';envfile=tmp_path/'env'
    event.write_text(json.dumps({'client_payload':dict(source_repository=repository, discussion_number=34,
        discussion_node_id='D_34',triggering_comment_node_id='DC_34',trigger_kind='proposal_pass')}))
    result=subprocess.run(['/bin/bash','-c',step['run']],cwd=ROOT,env={**os.environ,
        'PATH':str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH'],
        'PYTHONPATH':str(ROOT),'RSI_SOURCE_REPOSITORY':repository,'RSI_EVENT_NAME':'repository_dispatch',
        'RSI_EVENT_PATH':str(event),'RSI_CONTROLLER_ROOT':str(tmp_path/'controller'),
        'GITHUB_OUTPUT':str(output),'GITHUB_ENV':str(envfile)},capture_output=True,text=True)
    if repository=='outsider/repo':
        assert result.returncode != 0
        assert not output.exists() and not envfile.exists()
    else:
        assert result.returncode==0,result.stderr
        assert f'source_repository={repository}\n' in output.read_text()
        assert f'RSI_STATE_PREFIX={profile(repository).state_prefix}\n' in envfile.read_text()
        assert json.loads((tmp_path/'controller/dispatch.json').read_text())['source_repository']==repository


def test_workflow_titles_preserve_index_and_identify_x():
    from pathlib import Path
    import yaml
    root = Path(__file__).resolve().parents[2]
    for name in ('discussion-task-worker.yml', 'discussion-task-reset.yml'):
        title = yaml.safe_load((root / '.github/workflows' / name).read_text())['run-name']
        conditional = "${{ (github.event.client_payload.source_repository || inputs.source_repository) == 'OpenRSI-Foundation/OpenRSI-X' && ' origin:OpenRSI-Foundation/OpenRSI-X' || '' }}"
        prefix = "${{ (github.event.client_payload.source_repository || inputs.source_repository) == 'OpenRSI-Foundation/OpenRSI-X' && 'Science' || 'Discussion' }}"
        assert title.startswith(prefix + ' #')
        assert title.endswith(conditional)
        assert 'origin:' not in title.removesuffix(conditional)
