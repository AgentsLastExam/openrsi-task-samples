"""Route entrypoints must resolve in the exported skill bundle."""
from pathlib import Path
import re
import pytest

SKILLS = Path(__file__).resolve().parents[1] / '.agents/skills'

def links(path):
    return {(path.parent / t.split('#')[0]).resolve() for t in
            re.findall(r'\[[^\]]+\]\(([^)]+)\)', path.read_text())
            if not t.startswith('#') and not re.match(r'^[A-Za-z][A-Za-z0-9+.-]*:', t)}

@pytest.mark.parametrize('skill', ['rsi-proposal-interview', 'science-task-agent',
    'harbor-task-validator', 'cluster-harbor-task-validator',
    'rsi-task-runner', 'cluster-rsi-task-runner', 'trajectory-auditor'])
def test_local_reference_closure(skill):
    for document in (SKILLS / skill).rglob('*.md'):
        for target in links(document):
            assert target.is_relative_to(SKILLS.resolve()), (document, target)
            assert target.is_file(), (document, target)


def test_benchmark_interview_does_not_load_discovery_workflow():
    refs = SKILLS / 'rsi-proposal-interview/references'
    linked = links(refs / 'benchmark-workflow.md')
    assert refs / 'schema/benchmark-proposal.template.md' in linked
    assert refs / 'proposal-review-benchmark.md' in linked
    for other in ('interview-rounds.md', 'proposal-authoring.md',
                  'onboarding.md', 'schema/science-contract.template.yaml'):
        assert refs / other not in linked
    discovery = links(refs / 'discovery-workflow.md')
    assert refs / 'interview-rounds.md' in discovery
    assert refs / 'proposal-review-discovery.md' in discovery


def test_standalone_validation_route_copies_match():
    source = SKILLS / 'science-task-agent/references'
    for skill in ('harbor-task-validator', 'cluster-harbor-task-validator'):
        refs = SKILLS / skill / 'references'
        for filename in ('benchmark-execution-validation.md', 'science-execution-validation.md', 'compute-validation.md'):
            assert (refs / filename).read_bytes() == (source / filename).read_bytes()


def test_both_runners_and_routes_share_the_reverification_workflow():
    source = SKILLS / 'rsi-task-runner/references/scientific-reverification.md'
    for name in ('rsi-task-runner', 'cluster-rsi-task-runner'):
        skill = SKILLS / name
        workflow = skill / 'references/scientific-reverification.md'
        assert workflow.read_bytes() == source.read_bytes()
        for entry in ('SKILL.md', 'references/discovery-run.md', 'references/benchmark-run.md'):
            assert workflow in links(skill / entry)


def test_benchmark_publication_does_not_reenter_discovery_authoring():
    refs = SKILLS / 'rsi-proposal-interview/references'
    # Follow the authoring-to-publication handoff, not just the entry's direct links.
    workflow = refs / 'benchmark-workflow.md'
    publication = refs / 'discussion-submission.md'
    assert publication in links(workflow)
    assert refs / 'proposal-authoring.md' not in links(publication)
    assert refs / 'proposal-review-discovery.md' not in links(publication)
    assert 'selected interview workflow' in publication.read_text()


def test_benchmark_build_preserves_science_budget_before_validation():
    refs = SKILLS / 'science-task-agent/references'
    entry = refs / 'benchmark-task.md'
    stages = refs / 'benchmark-build-stages.md'
    policy = refs / 'resource-policy.md'
    assert stages in links(entry)
    assert policy in links(stages)
    assert '## Stage 5' in stages.read_text()
    assert 'explicit deferrals' in policy.read_text()
    assert 'never quietly' in policy.read_text()
    assert 'Science does not create `OVER_BUDGET.flag`' in stages.read_text()
    assert 'no minimum iteration count' in (refs / 'benchmark-execution-validation.md').read_text()
