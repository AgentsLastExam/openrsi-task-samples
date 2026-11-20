"""Offline contracts joining the two repositories and W2 recovery controller."""

from dataclasses import replace
import io
import json
import os
from pathlib import Path
import subprocess

import yaml

from automation.github_retry import (
    GitHubTransientError, emit_retry_diagnostic, retry_call,
)
from automation.runner.github_recovery import (
    Episode, GitHubAdapter, RecoveryController, Run, Store, classify_failure,
)


SKILLS = Path(__file__).resolve().parents[2]


def exam_checkout():
    configured = os.environ.get("RSI_PUBLIC_CHECKOUT")
    if configured:
        return Path(configured)
    # Match the existing sibling-checkout convention; a worktree's .git points
    # back to the original Skills checkout rather than another worktree.
    root = SKILLS
    if (root / ".git").is_file():
        common = subprocess.check_output(
            ["git", "rev-parse", "--git-common-dir"], cwd=root, text=True,
        ).strip()
        root = (root / common).resolve().parent
    return root.parent / "OpenRSI-Index"


def test_public_and_private_retry_policy_remain_identical():
    assert (SKILLS / "automation/github_retry.py").read_bytes() == (
        exam_checkout() / "checks/github_retry.py"
    ).read_bytes()


def test_notice_dispatch_payload_matches_public_workflow(monkeypatch):
    # Resolve the checkout first: in a worktree exam_checkout() runs git,
    # which the subprocess.run stub below would intercept.
    checkout = exam_checkout()
    requests = []

    def invoke(argv, **kwargs):
        requests.append((argv, json.loads(kwargs["input"])))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", invoke)
    episode = Episode(
        "episode123", "OpenRSI-Foundation/RSI-Skills", 91,
        "discussion-task-worker.yml", 66, "github.token", 100, 86500, 1, 1, 700,
    )
    GitHubAdapter().dispatch_notice(episode, "retrying")
    workflow = yaml.safe_load((
        checkout / ".github/workflows/discussion-recovery-notice.yml"
    ).read_text())
    triggers = workflow.get("on", workflow.get(True))
    expected = triggers["workflow_dispatch"]["inputs"]
    assert set(requests[0][1]["inputs"]) == set(expected)
    assert requests[0][1]["ref"] == "main"
    assert "discussion-recovery-notice.yml/dispatches" in requests[0][0][-1]
    assert workflow["run-name"] == "rsi-recovery:${{ inputs.episode_id }}:${{ inputs.status }}"


def test_discussion_run_titles_keep_number_after_yaml_parsing():
    for checkout, names in (
        (exam_checkout(), ("discussion-review.yml", "discussion-task-dispatch.yml")),
        (SKILLS, ("discussion-task-worker.yml", "discussion-task-reset.yml")),
    ):
        for name in names:
            workflow = yaml.safe_load((checkout / ".github/workflows" / name).read_text())
            title = workflow["run-name"]
            if checkout == SKILLS:
                prefix = "${{ (github.event.client_payload.source_repository || inputs.source_repository) == 'OpenRSI-Foundation/OpenRSI-X' && 'Science' || 'Discussion' }}"
                assert title.startswith(prefix + " #${{"), name
                # YAML must preserve the number expression after the dynamic
                # source prefix, including its # character (not a YAML comment).
                for label in ("Science", "Discussion"):
                    assert title.replace(prefix, label, 1).startswith(label + " #${{"), name
            else:
                assert title.startswith("Discussion #${{"), name


def test_offline_setup_outage_short_retry_to_durable_recovery(tmp_path):
    """Token500 -> short exhaustion -> restart -> deferred rerun -> success."""
    now = [100.0]
    waits = []
    calls = []

    def wait(seconds):
        waits.append(seconds)
        now[0] += seconds

    def token_request():
        calls.append(now[0])
        raise GitHubTransientError(500, operation="github.token")

    diagnostic = io.StringIO()
    try:
        retry_call(token_request, sleep=wait, clock=lambda: now[0])
    except GitHubTransientError as error:
        emit_retry_diagnostic(error, stream=diagnostic)
    assert waits == [1, 5, 10, 30, 60]
    assert len(calls) == 6

    class OfflineGitHub:
        current = Run("OpenRSI-Foundation/RSI-Skills", 91, 1,
                      "discussion-task-worker.yml", "completed", "failure",
                      99, now[0], 66)

        def __init__(self):
            self.reruns = []
            self.notices = set()

        def discover(self, enabled_at):
            return [self.current]

        def get_run(self, repository, run_id):
            assert (repository, run_id) == (self.current.repository, self.current.id)
            return self.current

        def failure(self, run):
            return classify_failure("Create Public read token", diagnostic.getvalue(),
                                    failed_at=run.updated_at)

        def superseded(self, run):
            return False

        def rerun_failed(self, run):
            self.reruns.append((run.id, run.attempt))
            self.current = replace(run, attempt=2, status="in_progress", conclusion=None)

        def dispatch_notice(self, episode, status):
            self.notices.add((episode.id, status))

        def notice_state(self, episode, status):
            return "success" if (episode.id, status) in self.notices else "missing"

    github = OfflineGitHub()
    store = Store(tmp_path / "recovery", enabled_at=99)
    control = RecoveryController(store, github)
    control.tick(now=now[0])
    episode = store.episodes()[0]
    assert episode.first_failure_at == 100
    assert episode.deadline == 86500
    assert episode.next_attempt_at == now[0] + 600
    # This process restart is not a new recovery window or a slot reservation.
    control = RecoveryController(Store(tmp_path / "recovery", enabled_at=500), github)
    control.tick(now=episode.next_attempt_at - 1)
    assert not github.reruns
    control.tick(now=episode.next_attempt_at)
    assert github.reruns == [(91, 1)]
    github.current = replace(github.current, status="completed", conclusion="success")
    control.tick(now=episode.next_attempt_at + 1)
    assert store.episodes()[0].state == "succeeded"
    assert len(github.reruns) == 1
