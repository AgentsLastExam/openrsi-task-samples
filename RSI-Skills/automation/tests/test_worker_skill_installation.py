"""Exercise the exact Skill copy commands used by the AWS worker."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
SKILLS = ROOT / '.agents/skills'
WORKFLOW = ROOT / '.github/workflows/discussion-task-worker.yml'
COPY = re.compile(
    r'^\s*(cp -a trusted/skills/\.agents/skills/(?P<name>[a-z-]+) '
    r'agent-workspace/\.agents/skills/(?P=name))\s*$', re.MULTILINE)


@pytest.fixture
def installed(tmp_path):
    (tmp_path/'trusted').mkdir()
    source = tmp_path/'trusted/skills'
    source.symlink_to(ROOT, target_is_directory=True)
    skills = tmp_path/'agent-workspace/.agents/skills'
    skills.mkdir(parents=True)
    commands = list(COPY.finditer(WORKFLOW.read_text()))
    assert commands, 'worker must install its Skills'
    for match in commands:
        subprocess.run(shlex.split(match[1]), cwd=tmp_path, check=True)
    source.unlink()  # Installed tools and references cannot fall back to the checkout.
    return skills


def test_worker_installs_reference_and_audit_dependencies(installed):
    for name in ('task-validation', 'task-intake', 'rsi-proposal-interview',
                 'trajectory-auditor'):
        assert (installed/name/'SKILL.md').is_file()
    for document in installed.rglob('*.md'):
        for target in re.findall(r'\[[^\]]*\]\(([^)]+)\)', document.read_text()):
            if target.startswith('#') or re.match(r'^[A-Za-z][A-Za-z0-9+.-]*:', target):
                continue
            path = (document.parent/target.split('#', 1)[0]).resolve()
            assert path.is_relative_to(installed.resolve()), (document, target)
            assert path.is_file(), (document, target)
    assert (installed/'trajectory-auditor/scripts/collect_evidence.py').is_file()


@pytest.mark.parametrize('route', ['general', 'benchmark-minimize', 'benchmark-maximize', 'discovery'])
def test_worker_installed_validator_runs_without_authoring_checkout(installed, tmp_path, route):
    if route == 'discovery':
        fixture = SKILLS/'science-task-agent/tests/test_public_science_validator.py'
        spec = importlib.util.spec_from_file_location('worker_discovery_fixture', fixture)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        task = module.write_package(tmp_path)
    else:
        task = tmp_path/'representative-task'
        shutil.copytree(SKILLS/'science-task-agent/tests/fixtures/representative-task', task)
        if route.startswith('benchmark'):
            direction = route.split('-')[1]
            config=task/'task.toml'
            config.write_text(config.read_text().replace('category = "ML"\nsubcategory = "Training"',
                'category = "Science"\nsubcategory = "Physics"\nscience_track = "benchmark"'))
            readme=task/'README.md'
            readme.write_text(readme.read_text().replace('--score-direction maximize', f'--score-direction {direction}'))
            template=installed/'rsi-proposal-interview/references/schema/benchmark-proposal.template.md'
            (task/'tests/proposal.md').write_text(template.read_text().replace('<minimize or maximize>', direction))
    name = 'harbor-task-agent' if route == 'general' else 'science-task-agent'
    command=[sys.executable, '-B', str(installed/name/'scripts/validate_task.py'), str(task), '--json']
    result=subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    report=json.loads(result.stdout)
    assert report['ok'] and report['errors'] == 0
    if route.startswith('benchmark'):
        assert report['profile'] == 'benchmark'
        assert report['science']['score_direction'] == direction
        # Keep the existing clean-image restriction; correcting docs must not loosen it.
        config.write_text(config.read_text().replace('[metadata.rsi_harness.verifier]',
                                                   '[metadata.rsi_harness.verifier]\nclean_image = false'))
        failed=subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
        assert failed.returncode == 1
        assert 'BENCHMARK_JUDGE' in {item['code'] for item in json.loads(failed.stdout)['findings']}
