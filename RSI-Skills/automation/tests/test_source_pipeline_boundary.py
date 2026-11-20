"""A source's approval cannot authorize the other pipeline's model work."""
from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[2]
CONTRACT = '```yaml\nschema_version: rsi-science-contract/0.7-draft\ntask_id: route-boundary\n```\n'


def rows(domain, training):
    return (f"| Task Type | Domain | {domain} |\n"
            f"| Task Type | Involves model training | {training} |\n")


@pytest.mark.parametrize("source_name", ["OpenRSI-Index", "OpenRSI-X"])
def test_prepare_enforces_source_pipeline_before_reading_approval_or_materializing_inputs(
    source_name, tmp_path, capsys, request,
):
    repository = f"OpenRSI-Foundation/{source_name}"
    if os.environ.get("RSI_ROUTE_BOUNDARY_CHILD") != "1":
        # Source profiles are deliberately selected once at process startup.
        result = subprocess.run([
            sys.executable, "-m", "pytest", f"{__file__}::{request.node.name}", "-q",
        ], cwd=ROOT, capture_output=True, text=True, timeout=60, env={
            **os.environ, "RSI_SOURCE_REPOSITORY": repository, "RSI_ROUTE_BOUNDARY_CHILD": "1",
        })
        assert result.returncode == 0, result.stdout + result.stderr
        return

    from automation.discussion_task.source import SOURCE
    from .test_cli import (
        FakeGitHubClient, command_paths, configure_automatic_pass, invoke,
        prepare_args, runtime, write_json,
    )

    assert SOURCE.repository == repository

    class ObservedClient(FakeGitHubClient):
        comment_fetches = 0

        def fetch_all_comments(self, *args, **kwargs):
            self.comment_fetches += 1
            return super().fetch_all_comments(*args, **kwargs)

    expected_route = "science" if source_name == "OpenRSI-X" else "general"
    cases = [
        ("legacy-general", "Legacy model development proposal.", "general"),
        ("ai4ai-training", rows("AI4AI", "Yes"), "general"),
        ("ai4ai-fixed", rows("AI4AI", "No"), "general"),
        ("science-training", rows("AI4Sci", "Yes"), "general"),
        ("explicit-science", rows("AI4Sci", "No") + CONTRACT, "science"),
        ("legacy-science", CONTRACT, "science"),
        ("missing-contract", rows("AI4Sci", "No"), None),
        ("partial-answers", "| Task Type | Domain | AI4Sci |\n" + CONTRACT, None),
        ("duplicate-answers", rows("AI4AI", "Yes") * 2, None),
        ("unknown-domain", rows("UNTRUSTED_DOMAIN_DO_NOT_ECHO", "No"), None),
        ("general-contract-conflict", rows("AI4Sci", "Yes") + CONTRACT, None),
    ]
    for name, body, route in cases:
        paths = command_paths(tmp_path / name)
        client = ObservedClient()
        client.discussion = replace(
            client.discussion, repository=repository, repository_name=source_name,
            category_name=SOURCE.category, body=body,
            url=f"https://github.com/{repository}/discussions/{client.discussion.number}",
        )
        # Even a current, genuine bot Pass cannot authorize the wrong pipeline.
        marker = configure_automatic_pass(client)
        write_json(paths["dispatch"], {
            "source_repository": repository,
            "discussion_number": client.discussion.number,
            "discussion_node_id": client.discussion.node_id,
            "triggering_comment_node_id": marker.node_id,
            "trigger_kind": "proposal_pass",
        })
        expected_code = 3 if route is None else (0 if route == expected_route else 4)
        result, diagnostic = invoke(capsys, prepare_args(paths), runtime(client), expected_code=expected_code)
        assert "UNTRUSTED_DOMAIN_DO_NOT_ECHO" not in diagnostic
        assert client.upserts == [] and client.deletions == []
        assert not paths["state"].exists()
        if expected_code:
            assert result == {
                "ok": False,
                "error": "invalid-input" if expected_code == 3 else "authorization-failed",
            }, name
            assert client.comment_fetches == 0, name
            assert all(not paths[key].exists() for key in ("proposal", "preparation", "feedback", "comments")), name
        else:
            assert result["mode"] == "ASSUME", name
            assert client.comment_fetches == 1, name
            assert paths["proposal"].read_bytes() == body.encode(), name
