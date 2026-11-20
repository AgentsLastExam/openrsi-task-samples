from pathlib import Path
import json
import pytest
from automation.discussion_task.pipeline import select, contract_text, materialize

CONTRACT='schema_version: rsi-science-contract/0.7-draft\ntask_id: test\n'
BODY='Science proposal\n```yaml\n'+CONTRACT+'```\n'

def test_general_remains_general():
    assert select('| Task Type | Domain | AI4AI |\n| Task Type | Involves model training | No |')=='general'

def test_existing_science_contract_routes_without_intake_rows():
    assert select(BODY)=='science'
    assert contract_text(BODY)==CONTRACT

def test_ambiguous_contract_fails_closed():
    with pytest.raises(ValueError):select(BODY+BODY)

def test_missing_science_contract_cannot_fall_through():
    with pytest.raises(ValueError):
        select('| Task Type | Domain | AI4Sci |\n| Task Type | Involves model training | No |')

def test_materialization_preserves_exact_contract_and_binds_proposal(tmp_path):
    root=Path(__file__).resolve().parents[2]
    proposal=tmp_path/'proposal.md';proposal.write_text(BODY)
    result=materialize(proposal,tmp_path,root/'.agents/skills')
    assert result['skill']=='science-task-agent'
    assert (tmp_path/'science-contract.yaml').read_bytes()==CONTRACT.encode()
    assert json.loads((tmp_path/'pipeline.json').read_text())==result

@pytest.mark.parametrize('mutation', ['change', 'delete'])
def test_authoritative_validation_rejects_contract_drift(tmp_path, monkeypatch, capsys, mutation):
    from automation.discussion_task import pipeline
    task=tmp_path/'task';(task/'tests').mkdir(parents=True)
    if mutation=='change':(task/'tests/science-contract.yaml').write_text(CONTRACT+'extra: true\n')
    proposal=tmp_path/'proposal.md';proposal.write_text(BODY)
    monkeypatch.setattr('sys.argv',['pipeline','validate',str(task),'--proposal',str(proposal),'--json'])
    with pytest.raises(SystemExit) as result:pipeline.main()
    assert result.value.code==1
    assert json.loads(capsys.readouterr().out)['findings'][0]['code']=='SOURCE_CONTRACT_MISMATCH'

def test_retained_discussion_34_routes_and_preserves_approved_hash():
    import hashlib
    data=json.loads((Path(__file__).parent/'fixtures/science-discussion-34.json').read_text())
    assert select(data['body'])=='science'
    assert hashlib.sha256(contract_text(data['body']).encode()).hexdigest()=='ac2dec326a2cb00db5a700c347755ab611a86bbb2b4e281a103cde5e721f41ae'


@pytest.mark.parametrize('source,expected_skill', [
    ('science', 'science-task-agent'),
    ('general', 'harbor-task-agent'),
])
def test_validation_uses_approved_proposal_not_agent_pipeline_claim(
    tmp_path, monkeypatch, source, expected_skill,
):
    """A generated routing claim cannot swap the authoritative validator."""
    from automation.discussion_task import pipeline
    import sys

    body = json.loads((Path(__file__).parent/'fixtures/science-discussion-34.json').read_text())['body']
    proposal = tmp_path/'proposal.md'
    proposal.write_text(body if source == 'science' else 'General model development task.\n')
    task = tmp_path/'task'
    (task/'tests').mkdir(parents=True)
    if source == 'science':
        (task/'tests/science-contract.yaml').write_text(contract_text(body))
    (task/'pipeline.json').write_text(json.dumps({
        'pipeline': 'general' if source == 'science' else 'science',
        'skill': 'harbor-task-agent' if source == 'science' else 'science-task-agent',
    }))
    commands = []

    def validator(command):
        commands.append(command)
        return 7

    monkeypatch.setattr(pipeline.subprocess, 'call', validator)
    monkeypatch.setattr(sys, 'argv', [
        'pipeline', 'validate', str(task), '--proposal', str(proposal),
        '--harness-root', str(tmp_path/'harness'), '--json',
    ])
    with pytest.raises(SystemExit) as result:
        pipeline.main()
    assert result.value.code == 7  # Preserve the actual validator's failure.
    assert len(commands) == 1
    assert commands[0][1] == '-B'  # Task-local imports must remain read-only.
    script = Path(commands[0][2])
    assert script == Path(__file__).resolve().parents[2]/'.agents/skills'/expected_skill/'scripts/validate_task.py'
    assert script.is_file()
    assert commands[0][3:] == [str(task), '--harness-root', str(tmp_path/'harness'), '--json']
