"""Relay native X Discussion event jobs through the existing AWS queue host.

This is an opt-in queue adapter, not a Discussion scanner or a new service.
Only source Actions identifiers cross into Skills. The Skills controller repeats
the source provenance checks before it reads or changes any Discussion.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
import threading
from urllib.parse import urlencode


SOURCE = "OpenRSI-Foundation/OpenRSI-X"
TARGET = "OpenRSI-Foundation/RSI-Skills"
SOURCE_WORKFLOW = "x-science-events.yml"
TARGET_WORKFLOW = "x-science-intake.yml"
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_MAX_RESPONSE = 2 * 1024 * 1024


class EventTransportError(RuntimeError):
    """Safe diagnostic: never include API response bodies or credentials."""


def _timestamp(value: object) -> float:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("event time must be a UTC timestamp ending in Z")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise ValueError("event time was invalid") from None
    return parsed.timestamp()


def _positive_integer(value: object) -> bool:
    return type(value) is int and value > 0


def _atomic_json(path: Path, value: dict) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".events-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class GitHubEvents:
    """Use the host's existing gh session; never load or copy an App key."""

    def __init__(self, stop_event=None):
        self.stop_event = stop_event or threading.Event()

    def _run(self, endpoint: str, *, body: dict | None = None) -> bytes:
        if self.stop_event.is_set():
            raise EventTransportError("X event relay shutdown requested")
        command = ["gh", "api", endpoint]
        if body is not None:
            command += ["--method", "POST", "--input", "-"]
        try:
            result = subprocess.run(
                command,
                input=json.dumps(body).encode() if body is not None else None,
                capture_output=True, timeout=30, check=False,
            )
            # New gh versions can refuse ZIP bytes containing terminal escape
            # sequences even when captured. Retry only this read, never POST.
            if (body is None and result.returncode
                    and b"terminal escape sequences" in result.stderr
                    and not self.stop_event.is_set()):
                result = subprocess.run(
                    ["gh", "api", "--allow-escape-sequences", endpoint],
                    capture_output=True, timeout=30, check=False,
                )
        except (OSError, subprocess.TimeoutExpired):
            raise EventTransportError("X event relay GitHub request did not complete") from None
        if result.returncode:
            raise EventTransportError("X event relay GitHub access/request failed")
        if len(result.stdout) > _MAX_RESPONSE:
            raise EventTransportError("X event relay GitHub response exceeded its bound")
        return result.stdout

    def __call__(self, endpoint: str, *, binary: bool = False):
        output = self._run(endpoint)
        if binary:
            return output
        try:
            value = json.loads(output)
        except (ValueError, UnicodeError):
            raise EventTransportError("X event relay GitHub response was not JSON") from None
        if not isinstance(value, dict):
            raise EventTransportError("X event relay GitHub response was not an object")
        return value

    def dispatch(self, run_id: int, attempt: int) -> None:
        self._run(f"repos/{TARGET}/actions/workflows/{TARGET_WORKFLOW}/dispatches", body={
            "ref": "main",
            "inputs": {
                "check_only": "false",
                "source_run_id": str(run_id),
                "source_run_attempt": str(attempt),
            },
        })


class DiscussionEventBridge:
    """One bounded unit of event-queue work per existing supervisor tick.

    The write-ahead journal is host-only, outside runner slot mounts. A timeout
    after dispatch is reconciled by its unique target run name; it is never
    blindly retried. Unresolved writes require operator inspection after a day.
    """

    def __init__(self, config: dict, root: Path, *, client=None, loader=None):
        base_keys = {"enabled", "start_at", "discussion_numbers"}
        if set(config) not in (base_keys | {"trusted_sha"}, base_keys | {"trusted_workflow_blob"}):
            raise ValueError("X event relay config fields were invalid")
        from automation.discussion_task.science_events import validate_pin
        validate_pin(config.get("trusted_sha", ""), config.get("trusted_workflow_blob", ""))
        if config["enabled"] is not True:
            raise ValueError("X event relay requires an approved source commit")
        self.start_at = _timestamp(config["start_at"])
        numbers = config["discussion_numbers"]
        if numbers != "*" and (not isinstance(numbers, list) or not numbers
                or any(not _positive_integer(number) for number in numbers)
                or len(set(numbers)) != len(numbers)):
            raise ValueError("X event relay requires an explicit nonempty Discussion allowlist")
        self.config, self.allowed = config, None if numbers == "*" else frozenset(numbers)
        self.defer_until = 0.0
        self.stop_event = threading.Event()
        self.client = client or GitHubEvents(self.stop_event)
        if loader is None:
            from automation.discussion_task.science_events import load_source_event
            loader = load_source_event
        self.loader = loader
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = root / "ledger.json"
        if not self.path.exists():
            _atomic_json(self.path, {"schema": 1, "entries": {}, "page": 1})
        self._read()

    def _read(self) -> dict:
        value = json.loads(self.path.read_text(encoding="utf-8"))
        if (value.get("schema") != 1 or not isinstance(value.get("entries"), dict)
                or not _positive_integer(value.get("page"))):
            raise ValueError("X event relay journal was invalid")
        return value

    def _save(self, value: dict) -> None:
        _atomic_json(self.path, value)

    def _eligible_run(self, row: dict) -> bool:
        try:
            return (
                row.get("event") in {"discussion", "discussion_comment"}
                and row.get("status") == "completed"
                and row.get("conclusion") == "success"
                and row.get("path") == f".github/workflows/{SOURCE_WORKFLOW}"
                and row.get("head_branch") == "main"
                and isinstance(row.get("head_sha"), str) and bool(_SHA.fullmatch(row["head_sha"]))
                and (not self.config.get("trusted_sha") or row["head_sha"] == self.config["trusted_sha"])
                and row.get("repository", {}).get("full_name") == SOURCE
                and row.get("head_repository", {}).get("full_name") == SOURCE
                and _positive_integer(row.get("id"))
                and _positive_integer(row.get("run_attempt"))
                and _timestamp(row.get("created_at")) >= self.start_at
            )
        except (ValueError, AttributeError):
            return False

    @staticmethod
    def _target_matches(run: dict, entry: dict) -> bool:
        return (
            run.get("display_title") == f"X Science event {entry['source_run_id']}-{entry['source_run_attempt']}"
            and run.get("event") == "workflow_dispatch"
            and run.get("path") == f".github/workflows/{TARGET_WORKFLOW}"
            and run.get("head_branch") == "main"
            and run.get("repository", {}).get("full_name") == TARGET
            and _positive_integer(run.get("id"))
        )

    @staticmethod
    def _attention(entry: dict, reason: str) -> None:
        entry.update(status="operator_attention", reason=reason)
        print(f"X event {entry['source_run_id']}-{entry['source_run_attempt']} needs operator attention: {reason}.", file=sys.stderr)

    def _reconcile(self, state: dict, key: str, entry: dict, now: float) -> None:
        page = entry.get("reconcile_page", 1)
        query = urlencode({"event": "workflow_dispatch", "per_page": 100, "page": page,
                           "created": ">=" + datetime.fromtimestamp(entry["requested_at"] - 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
        result = self.client(f"repos/{TARGET}/actions/workflows/{TARGET_WORKFLOW}/runs?{query}")
        runs = result.get("workflow_runs")
        if not isinstance(runs, list):
            raise EventTransportError("X event relay target run listing was invalid")
        matches = [run for run in runs if self._target_matches(run, entry)]
        if len(matches) > 1:
            self._attention(entry, "duplicate_target_dispatches")
        elif matches:
            entry.update(status="observed", target_run_id=matches[0]["id"], next_check_at=now + 60)
        elif now - entry["requested_at"] >= 86400:
            self._attention(entry, "dispatch_not_observed")
        else:
            entry.update(reconcile_page=page + 1 if len(runs) == 100 else 1,
                         next_check_at=now + 60)
        state["entries"][key] = entry
        self._save(state)

    def _track_target(self, state: dict, key: str, entry: dict, now: float) -> None:
        run = self.client(f"repos/{TARGET}/actions/runs/{entry['target_run_id']}")
        if not self._target_matches(run, entry) or run.get("id") != entry["target_run_id"]:
            self._attention(entry, "target_run_identity_changed")
        elif run.get("status") != "completed":
            entry.update(next_check_at=now + 60)
        elif run.get("conclusion") != "success":
            self._attention(entry, "target_run_did_not_succeed")
        elif not _positive_integer(run.get("run_attempt")):
            self._attention(entry, "target_run_attempt_missing")
        else:
            entry.update(status="verifying", target_run_attempt=run["run_attempt"], next_check_at=now)
        state["entries"][key] = entry
        self._save(state)

    def _verify_target_job(self, state: dict, key: str, entry: dict) -> None:
        result = self.client(f"repos/{TARGET}/actions/runs/{entry['target_run_id']}/attempts/{entry['target_run_attempt']}/jobs?per_page=100")
        jobs = result.get("jobs")
        if not isinstance(jobs, list) or result.get("total_count", len(jobs)) > 100:
            self._attention(entry, "target_job_listing_invalid")
        else:
            intake = [job for job in jobs if job.get("name") == "intake"]
            if len(intake) != 1 or intake[0].get("status") != "completed" or intake[0].get("conclusion") != "success":
                self._attention(entry, "target_intake_did_not_succeed")
            else:
                entry["status"] = "completed"
        state["entries"][key] = entry
        self._save(state)

    def _discover(self, state: dict, now: float) -> None:
        # GitHub caps filtered run searches at 1000 results. List unfiltered
        # workflow runs and apply the start boundary locally instead, so an
        # established deployment does not stop accepting events after run 1000.
        query = urlencode({"per_page": 100, "page": state["page"]})
        result = self.client(f"repos/{SOURCE}/actions/workflows/{SOURCE_WORKFLOW}/runs?{query}")
        runs = result.get("workflow_runs")
        if not isinstance(runs, list):
            raise EventTransportError("X event relay source run listing was invalid")
        for row in reversed(runs):
            if not isinstance(row, dict) or not self._eligible_run(row):
                continue
            run_id, attempt = row["id"], row["run_attempt"]
            key = f"{run_id}-{attempt}"
            if key in state["entries"]:
                continue
            try:
                options = ({"trusted_workflow_blob": self.config["trusted_workflow_blob"]}
                           if "trusted_workflow_blob" in self.config else {})
                event = self.loader(self.client, run_id, attempt, self.config.get("trusted_sha", ""), **options)
                if self.allowed is not None and event["discussion_number"] not in self.allowed:
                    reason = "discussion_outside_allowlist"
                else:
                    reason = None
            except (ValueError, KeyError, TypeError):
                reason = "source_event_provenance_invalid"
            if reason is not None:
                state["entries"][key] = {"status": "ignored", "reason": reason}
                self._save(state)
                return
            # Only validated identifiers are persisted or sent. Never copy a
            # proposal, comment body, model instruction, URL or shell command.
            entry = {
                "status": "pending", "source_run_id": run_id,
                "source_run_attempt": attempt, "requested_at": now,
                "next_check_at": now + 60,
                "discussion_number": event["discussion_number"],
            }
            state["entries"][key] = entry
            self._save(state)
            self.client.dispatch(run_id, attempt)
            # HTTP 204 acknowledges a request, not successful intake. Keep the
            # durable intent pending until the real target run and job pass.
            entry["dispatch_acknowledged"] = True
            self._save(state)
            return
        # Runs are newest first. Only stop at an entirely old page; malformed
        # metadata cannot hide the pages behind it. Revisit pages on each sweep
        # so an initially queued run or a later rerun can still be discovered.
        try:
            old_page = bool(runs) and all(_timestamp(row["created_at"]) < self.start_at for row in runs)
        except (KeyError, TypeError, ValueError):
            old_page = False
        state["page"] = state["page"] + 1 if len(runs) == 100 and not old_page else 1
        self._save(state)

    def _tick(self, state: dict, now: float) -> None:
        due = sorted(
            ((key, entry) for key, entry in state["entries"].items()
             if entry.get("status") in {"pending", "observed", "verifying"}
             and now >= entry.get("next_check_at", 0)),
            key=lambda item: (item[1].get("next_check_at", 0), item[1]["requested_at"], item[0]),
        )
        # Alternate discovery with the oldest due target. A slow or missing
        # dispatch cannot starve newer source events or other pending targets.
        if due and not state.get("discover_next", False):
            key, entry = due[0]
            state["discover_next"] = True
            if entry["status"] == "pending":
                self._reconcile(state, key, entry, now)
            elif entry["status"] == "observed":
                self._track_target(state, key, entry, now)
            else:
                self._verify_target_job(state, key, entry)
        else:
            state["discover_next"] = False
            self._discover(state, now)

    def tick(self, *, now: float) -> None:
        """A relay fault must not stop the General worker queue or its recovery."""
        if now < self.defer_until:
            return
        if self.stop_event.is_set():
            return
        try:
            state = self._read()
            if now < state.get("next_request_at", 0):
                return
            self._tick(state, now)
            state = self._read()
            if state.pop("failures", None) is not None:
                state.pop("next_request_at", None)
                self._save(state)
        except Exception as error:
            # Refresh after a possibly successful write-ahead save. Never
            # overwrite a pending dispatch with an older in-memory snapshot.
            try:
                state = self._read()
                failures = state.get("failures", 0) + 1
                state.update(failures=failures,
                             last_error_type=type(error).__name__, last_failure_at=now,
                             next_request_at=now + (60, 120, 300, 600)[min(failures - 1, 3)])
                self._save(state)
            except Exception:
                pass
            self.defer_until = now + 60
            print("X event relay deferred; inspect its host journal and access before retrying.", file=sys.stderr)


class BackgroundDiscussionEvents:
    """A single relay thread never stalls or overlaps normal queue allocation."""

    def __init__(self, bridge):
        self.bridge = bridge
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="x-discussion-events")
        self.future = None
        self.closed = False

    def tick(self, *, now: float) -> None:
        if self.closed:
            return
        if self.future is not None:
            if not self.future.done():
                return
            try:
                self.future.result()
            except Exception:
                print("X event relay background work stopped; normal worker allocation continues.", file=sys.stderr)
        self.future = self.executor.submit(self.bridge.tick, now=now)

    def close(self) -> None:
        self.closed = True
        self.bridge.stop_event.set()
        # Do not interrupt a POST or release the pool lock while its journal
        # writer is still active. One in-flight gh call has a 30 second bound;
        # the stop flag prevents subsequent calls and new dispatches.
        self.executor.shutdown(wait=True, cancel_futures=False)


def configured_bridge(config_path: Path | None, archive_root: Path, *, repository: str):
    """Missing/disabled config performs no API calls and creates no journal."""
    if config_path is None:
        return None
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("invalid configuration")
        if config.get("enabled") is False:
            return None
        if repository != TARGET:
            raise ValueError("relay requires the existing Skills pool")
        return BackgroundDiscussionEvents(DiscussionEventBridge(config, archive_root / "discussion-events"))
    except Exception:
        print("X event relay is disabled: its explicit host configuration is invalid.", file=sys.stderr)
        return None
