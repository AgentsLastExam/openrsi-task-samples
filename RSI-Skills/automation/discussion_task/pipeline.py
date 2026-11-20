"""Trusted routing from the approved proposal, never from dispatch claims."""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

if __package__:
    from .intake_routing import contract_text, intake_answers, parse_intake, is_benchmark
else:  # The worker invokes this trusted script by path.
    from intake_routing import contract_text, intake_answers, parse_intake, is_benchmark


def select(proposal: str) -> str:
    return parse_intake(proposal).pipeline


def materialize(proposal: Path, output: Path, skills: Path) -> dict:
    # Preserve source line endings rather than normalizing the approved YAML.
    text = proposal.read_bytes().decode('utf-8')
    route = select(text)
    if route == 'science':
        for name in ('science-task-agent', 'harbor-task-agent', 'task-validation'):
            if not (skills/name/'SKILL.md').is_file():
                raise ValueError(f'missing required skill: {name}')
        if is_benchmark(text):
            (output/'science-contract.yaml').unlink(missing_ok=True)
        else:
            (output/'science-contract.yaml').write_text(contract_text(text))
    result = dict(pipeline=route, skill='science-task-agent' if route=='science' else 'harbor-task-agent',
                  proposal_sha256=hashlib.sha256(proposal.read_bytes()).hexdigest())
    (output/'pipeline.json').write_text(json.dumps(result, indent=2)+'\n')
    return result


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('command',choices=['prepare','validate'])
    parser.add_argument('path',type=Path)
    parser.add_argument('--harness-root',type=Path)
    parser.add_argument('--proposal',type=Path)
    parser.add_argument('--json',action='store_true')
    args=parser.parse_args()
    skills=Path(__file__).resolve().parents[2]/'.agents/skills'
    if args.command=='prepare':
        print(json.dumps(materialize(args.path,args.path.parent,skills)))
        return
    if args.proposal is None:
        parser.error('validate requires --proposal from trusted controller inputs')
    proposal = args.proposal.read_bytes().decode('utf-8')
    route = select(proposal)
    skill = 'science-task-agent' if route == 'science' else 'harbor-task-agent'
    contract = args.path/'tests/science-contract.yaml'
    if route == 'science' and not is_benchmark(proposal):
        import yaml  # required; never silently skip contract checks
        expected = contract_text(proposal).encode()
        if not contract.is_file() or contract.read_bytes() != expected:
            print(json.dumps(dict(ok=False, task_dir=str(args.path), profile=None,
                superseded=[], errors=1, warnings=0,
                findings=[dict(severity='ERROR',code='SOURCE_CONTRACT_MISMATCH',
                path=str(contract),message='Generated contract differs from approved source')],
                compiler=dict(status='not-requested',detail=''))))
            raise SystemExit(1)
    elif contract.exists():
        raise ValueError('Proposal without a Science YAML contract cannot add one through task output')
    # Science checks import the task's Judge library. Bytecode caches inside
    # that task would invalidate the protected tree hash during publication.
    command=[sys.executable,'-B',str(skills/skill/'scripts/validate_task.py'),str(args.path)]
    if route == 'science' and is_benchmark(proposal):
        command += ['--source-proposal', str(args.proposal)]
    if args.harness_root:command+=['--harness-root',str(args.harness_root)]
    if args.json:command+=['--json']
    raise SystemExit(subprocess.call(command))

if __name__=='__main__':main()
