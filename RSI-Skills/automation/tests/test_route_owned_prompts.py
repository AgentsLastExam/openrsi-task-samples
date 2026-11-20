"""The controller loads exactly the selected route's maintained prompt."""
from pathlib import Path
from types import SimpleNamespace
import hashlib
import json
import shutil

import pytest
from automation.runner.codex_chatgpt import read_route_prompt

ROOT = Path(__file__).resolve().parents[2]

@pytest.mark.parametrize('stage', ['assumptions', 'generate', 'review', 'correct'])
@pytest.mark.parametrize('route', ['general', 'benchmark', 'discovery'])
def test_route_prompt_selection(tmp_path, stage, route):
    prompts = tmp_path / 'prompts'
    shutil.copytree(ROOT / 'automation/prompts', prompts)
    run = tmp_path / 'run'; run.mkdir()
    proposal = (ROOT / '.agents/skills/rsi-proposal-interview/references/schema/benchmark-proposal.template.md').read_bytes() if route == 'benchmark' else b'approved discovery proposal'
    (run/'proposal.md').write_bytes(proposal)
    (run/'pipeline.json').write_text(json.dumps({'pipeline':'general' if route=='general' else 'science', 'proposal_sha256':hashlib.sha256(proposal).hexdigest()}))
    settings = SimpleNamespace(prompt_file=prompts/f'{stage}.md', working_directory=tmp_path)
    expected = prompts / (f'{stage}.md' if route=='general' else f'{route}-{stage}.md')
    assert read_route_prompt(settings) == expected.read_text()
    if route == 'benchmark':
        assert 'benchmark-task-template.md' in read_route_prompt(settings)
        assert 'discovery-build-stages.md' not in read_route_prompt(settings)


def test_changed_source_cannot_select_a_different_route(tmp_path):
    run=tmp_path/'run';run.mkdir()
    (run/'proposal.md').write_text('changed')
    (run/'pipeline.json').write_text(json.dumps({'pipeline':'science','proposal_sha256':'wrong'}))
    settings=SimpleNamespace(prompt_file=ROOT/'automation/prompts/generate.md',working_directory=tmp_path)
    with pytest.raises(ValueError,match='proposal differs'):
        read_route_prompt(settings)
