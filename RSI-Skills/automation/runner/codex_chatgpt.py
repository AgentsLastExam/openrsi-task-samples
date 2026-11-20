from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence
from uuid import UUID


_WRITE_PERMISSIONS = frozenset({"write", "maintain", "admin"})
_PROFILES = frozenset({"rsi-workspace", "rsi-read-only"})
_EFFORTS = frozenset({"low", "medium", "high", "xhigh"})
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
_CODEX_PATH = Path("/usr/local/bin/codex")
_AUTH_TARGET = Path("/run/rsi-codex/auth.json")
_CAPACITY_RETRY_WINDOW_SECONDS = 30 * 60
_CAPACITY_RETRY_DELAYS = (30, 60, 120, 300)
_CAPACITY_RESUME_PROMPT = (
    "The previous turn was interrupted by temporary model capacity. Continue the "
    "same phase from this conversation and the existing files, preserving all "
    "original instructions. Do not restart completed work or overwrite it. "
    "Any leftover tool processes were stopped before this retry. "
    "Complete the unfinished work and return the required structured result."
)
_STAGED_SCHEMA_NAMES = frozenset(
    {
        "assumptions.schema.json",
        "generation.schema.json",
        "review.schema.json",
    }
)


@dataclass(frozen=True)
class CodexSettings:
    working_directory: Path
    permission_profile: str
    prompt_file: Path
    output_file: Path
    output_schema_file: Path
    model: str
    effort: str
    codex_home: Path
    extra_args: tuple[str, ...]
    codex_user: str

    @classmethod
    def from_environment(cls, environment: Mapping[str, str]) -> "CodexSettings":
        def required(name: str) -> str:
            value = environment.get(name, "")
            if not value:
                raise ValueError(f"missing {name}")
            return value

        if required("RSI_CODEX_SAFETY_STRATEGY") != "unprivileged-user":
            raise ValueError("Codex safety strategy must be unprivileged-user")
        return cls(
            working_directory=Path(required("RSI_CODEX_WORKING_DIRECTORY")),
            permission_profile=required("RSI_CODEX_PERMISSION_PROFILE"),
            prompt_file=Path(required("RSI_CODEX_PROMPT_FILE")),
            output_file=Path(required("RSI_CODEX_OUTPUT_FILE")),
            output_schema_file=Path(required("RSI_CODEX_OUTPUT_SCHEMA_FILE")),
            model=required("RSI_CODEX_MODEL"),
            effort=required("RSI_CODEX_EFFORT"),
            codex_home=Path(required("RSI_CODEX_HOME")),
            extra_args=parse_extra_args(required("RSI_CODEX_ARGS")),
            codex_user=required("RSI_CODEX_USER"),
        )


def parse_extra_args(value: str) -> tuple[str, ...]:
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError("Codex args must be a JSON array") from error
    if not isinstance(decoded, list) or not all(isinstance(item, str) for item in decoded):
        raise ValueError("Codex args must be a JSON array of strings")
    if decoded != []:
        raise ValueError("Codex args must be empty to allow same-session capacity retries")
    return tuple(decoded)


def actor_is_allowed(
    actor: str,
    permission: str,
    allowed_users: Sequence[str],
    allowed_bots: Sequence[str],
) -> bool:
    if permission in _WRITE_PERMISSIONS:
        return True
    if "*" in allowed_users or actor in allowed_users:
        return True
    return actor.endswith("[bot]") and actor in allowed_bots


def _comma_list(value: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _repository_permission(repository: str, actor: str, token: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) is None:
        raise ValueError("invalid GitHub repository")
    if re.fullmatch(r"[A-Za-z0-9-]+(?:\[bot\])?", actor) is None:
        raise ValueError("invalid GitHub actor")
    url = (
        "https://api.github.com/repos/"
        f"{repository}/collaborators/{urllib.parse.quote(actor, safe='')}/permission"
    )
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "rsi-codex-chatgpt-action",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            value = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return "none"
        raise RuntimeError("GitHub actor permission check failed") from error
    permission = value.get("permission") if isinstance(value, dict) else None
    if not isinstance(permission, str):
        raise RuntimeError("GitHub actor permission response was invalid")
    return permission


def _require_regular(path: Path, description: str) -> None:
    try:
        metadata = path.lstat()
    except FileNotFoundError as error:
        raise ValueError(f"missing {description}") from error
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"{description} must be a regular file")


def _require_within(path: Path, root: Path, description: str) -> None:
    try:
        path.relative_to(root)
    except ValueError as error:
        raise ValueError(f"{description} is outside its trusted root") from error


def _require_staged_schema_tree(path: Path, root: Path) -> None:
    # Proposal review is a separate job: it stages only its own strict schema.
    names = (frozenset({"science-proposal-review.schema.json"})
             if path.name == "science-proposal-review.schema.json" else _STAGED_SCHEMA_NAMES)
    if path.parent != root or path.name not in names:
        raise ValueError("output schema is outside its trusted root")
    try:
        root_metadata = root.lstat()
        entries = tuple(root.iterdir())
    except OSError as error:
        raise ValueError("output schema root is invalid") from error
    if (
        not stat.S_ISDIR(root_metadata.st_mode)
        or stat.S_IMODE(root_metadata.st_mode) != 0o555
        or {entry.name for entry in entries} != names
    ):
        raise ValueError("output schema root is invalid")
    for entry in entries:
        metadata = entry.lstat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or stat.S_IMODE(metadata.st_mode) != 0o444
        ):
            raise ValueError("output schema tree is invalid")


def _check_file_as_user(
    path: Path,
    user: str,
    *,
    nonempty: bool = False,
) -> None:
    checks = [("!", "-L"), ("-f",)]
    if nonempty:
        checks.append(("-s",))
    environment = {
        "HOME": "/home/runner",
        "LANG": "C.UTF-8",
        "PATH": "/usr/local/bin:/usr/bin:/bin",
    }
    for operands in checks:
        command = [
            "/usr/bin/sudo",
            "-u",
            user,
            "--",
            "/usr/bin/test",
            *operands,
            str(path),
        ]
        result = subprocess.run(
            command,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=environment,
        )
        if result.returncode != 0:
            raise ValueError("Codex output slot failed its isolated-user file check")


def validate_settings(
    settings: CodexSettings,
    *,
    github_workspace: Path,
    runner_temp: Path,
) -> None:
    workspace = github_workspace.resolve(strict=True)
    working = settings.working_directory.resolve(strict=True)
    expected_working = workspace / "agent-workspace"
    if working != expected_working:
        raise ValueError("unexpected Codex working directory")
    if settings.permission_profile not in _PROFILES:
        raise ValueError("unsupported Codex permission profile")
    if settings.effort not in _EFFORTS:
        raise ValueError("unsupported Codex reasoning effort")
    if _MODEL.fullmatch(settings.model) is None:
        raise ValueError("invalid Codex model")
    if settings.codex_user != "rsi-codex":
        raise ValueError("Codex must run as rsi-codex")
    if settings.extra_args:
        raise ValueError("Codex args must be empty to allow same-session capacity retries")

    prompt_path = Path(os.path.abspath(settings.prompt_file))
    if settings.prompt_file != prompt_path:
        raise ValueError("prompt path is not canonical")
    _require_regular(prompt_path, "prompt")
    prompt = prompt_path.resolve(strict=True)
    schema_path = Path(os.path.abspath(settings.output_schema_file))
    if settings.output_schema_file != schema_path:
        raise ValueError("output schema path is not canonical")
    schema_root = expected_working / ".schemas"
    _require_staged_schema_tree(schema_path, schema_root)
    schema = schema_path.resolve(strict=True)
    output = Path(os.path.abspath(settings.output_file))
    home = settings.codex_home.resolve(strict=True)
    _require_regular(schema, "output schema")
    _require_within(prompt, workspace / "trusted/skills/automation/prompts", "prompt")
    _require_within(schema, schema_root, "output schema")
    _require_within(output, expected_working / "slots", "output slot")
    _check_file_as_user(output, settings.codex_user)
    _require_within(home, runner_temp.resolve(strict=True) / "rsi-codex-homes", "Codex home")

    if schema.name == "science-proposal-review.schema.json" and (
        settings.permission_profile != "rsi-read-only"
        or prompt.name != "science-proposal-review.md"
        or output != expected_working / "slots/proposal-review/result.json"
        or home != runner_temp.resolve(strict=True) / "rsi-codex-homes/proposal-review"
    ):
        raise ValueError("proposal review must use its isolated read-only phase")

    auth_link = settings.codex_home / "auth.json"
    if not auth_link.is_symlink() or auth_link.resolve(strict=True) != _AUTH_TARGET:
        raise ValueError("Codex home does not use the mounted authentication file")
    auth_metadata = _AUTH_TARGET.stat()
    if not stat.S_ISREG(auth_metadata.st_mode) or stat.S_IMODE(auth_metadata.st_mode) != 0o600:
        raise ValueError("mounted authentication file must be a 0600 regular file")


def build_codex_command(
    settings: CodexSettings,
    *,
    codex_path: Path = _CODEX_PATH,
    session_id: str | None = None,
) -> list[str]:
    command = [
        "/usr/bin/sudo",
        "-u",
        settings.codex_user,
        "--",
        "/usr/bin/env",
        f"CODEX_HOME={settings.codex_home}",
        "CODEX_INTERNAL_ORIGINATOR_OVERRIDE=codex_github_action",
        str(codex_path),
        "exec",
        "--json",
        "--skip-git-repo-check",
        "--cd",
        str(settings.working_directory),
        "--output-last-message",
        str(settings.output_file),
        "--output-schema",
        str(settings.output_schema_file),
        "--model",
        settings.model,
        "--config",
        f'model_reasoning_effort="{settings.effort}"',
        *settings.extra_args,
        "--config",
        f'default_permissions="{settings.permission_profile}"',
    ]
    if session_id is not None:
        command.extend(["resume", str(UUID(session_id)), "-"])
    return command


@dataclass(frozen=True)
class AttemptResult:
    returncode: int
    session_id: str | None = None
    error: str = ""


def _run_attempt(
    command: list[str], prompt: str, environment: Mapping[str, str]
) -> AttemptResult:
    session_id = None
    last_error = ""
    terminal_error = None
    completed = False
    # Keep the complete event stream in the job log, but retain only metadata
    # here. Tool output mentioning capacity must never trigger a retry.
    with subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        env=environment,
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        try:
            process.stdin.write(prompt)
            process.stdin.close()
        except BrokenPipeError:
            pass
        for line in process.stdout:
            print(line, end="", flush=True)
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "thread.started":
                value = event.get("thread_id")
                if isinstance(value, str):
                    try:
                        session_id = str(UUID(value))
                    except ValueError:
                        pass
            elif kind == "turn.started":
                last_error, terminal_error, completed = "", None, False
            elif kind == "error" and isinstance(event.get("message"), str):
                last_error = event["message"]
            elif kind == "turn.failed":
                error = event.get("error")
                terminal_error = (
                    error.get("message", "turn failed")
                    if isinstance(error, dict) else "turn failed"
                )
            elif kind == "turn.completed":
                completed = True
        error = "" if completed else terminal_error if terminal_error is not None else last_error
        return AttemptResult(
            process.wait(), session_id, error if isinstance(error, str) else ""
        )


def _prepare_capacity_retry(
    settings: CodexSettings, environment: Mapping[str, str]
) -> None:
    # This user belongs to this job's isolated container. Finish any leftover
    # tools before resuming; another phase or Discussion cannot run as it here.
    def stop(signal: str) -> None:
        result = subprocess.run(
            ["/usr/bin/sudo", "/usr/bin/pkill", f"-{signal}", "-u", settings.codex_user],
            env=environment, check=False,
        )
        if result.returncode not in (0, 1):
            raise RuntimeError("Could not stop previous Codex tools before capacity retry")

    def running() -> bool:
        result = subprocess.run(
            ["/usr/bin/pgrep", "-u", settings.codex_user],
            env=environment, stdout=subprocess.DEVNULL, check=False,
        )
        if result.returncode not in (0, 1):
            raise RuntimeError("Could not check previous Codex tools before capacity retry")
        return result.returncode == 0

    stop("TERM")
    for _ in range(5):
        if not running():
            break
        time.sleep(1)
    if running():
        stop("KILL")
        for _ in range(5):
            if not running():
                break
            time.sleep(1)
        if running():
            raise RuntimeError("Previous Codex tools remained before capacity retry")
    # Clear only the scratch result, never generated task files. A successful
    # resumed turn must write its own final result rather than reuse a stale one.
    _check_file_as_user(settings.output_file, settings.codex_user)
    result = subprocess.run(
        ["/usr/bin/sudo", "-u", settings.codex_user, "--", "/usr/bin/python3", "-c",
         "import os, sys; os.unlink(sys.argv[1]); "
         "os.close(os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))",
         str(settings.output_file)],
        env=environment, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError("Could not clear the Codex result slot before capacity retry")


def run_with_capacity_retry(
    settings: CodexSettings, prompt: str, environment: Mapping[str, str]
) -> int:
    session_id = None
    deadline = None
    retries = 0
    while True:
        result = _run_attempt(
            build_codex_command(settings, session_id=session_id),
            _CAPACITY_RESUME_PROMPT if session_id else prompt,
            environment,
        )
        if result.session_id:
            session_id = result.session_id
        if result.returncode <= 0 or result.returncode >= 128 or re.search(
            r"\bSelected model is at capacity\b", result.error, re.I
        ) is None:
            return result.returncode
        if deadline is None:
            deadline = time.monotonic() + _CAPACITY_RETRY_WINDOW_SECONDS
        delay = _CAPACITY_RETRY_DELAYS[min(retries, len(_CAPACITY_RETRY_DELAYS) - 1)]
        exhausted = RuntimeError(
            f"{result.error} Automatic same-session retries exhausted the "
            f"{_CAPACITY_RETRY_WINDOW_SECONDS // 60}-minute capacity retry window "
            f"after {retries} retries. This is a model service capacity issue, "
            "not a proposal rejection. Retry with /task when capacity recovers."
        )
        if time.monotonic() + delay >= deadline:
            raise exhausted
        _prepare_capacity_retry(settings, environment)
        print(
            f"Model capacity temporarily unavailable; retry {retries + 1} in {delay}s "
            f"using the same model and {'session' if session_id else 'phase'}. "
            "Existing task files are preserved.", flush=True,
        )
        time.sleep(delay)
        if time.monotonic() >= deadline:
            raise exhausted
        retries += 1


def _record_failure(settings: CodexSettings, error: Exception) -> None:
    root = os.environ.get("RSI_CONTROLLER_ROOT")
    if root:
        directory = Path(root)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "workflow-error.json").write_text(
            json.dumps({
                "command": f"codex.{settings.output_file.parent.name}",
                "details": f"Codex phase {settings.output_file.parent.name}: {error}",
            }) + "\n", encoding="utf-8",
        )


def read_route_prompt(settings: CodexSettings) -> str:
    """Select a route-owned prompt using the controller's approved input."""
    prompt = settings.prompt_file
    if prompt.stem not in {"assumptions", "generate", "review", "correct"}:
        return prompt.read_text(encoding="utf-8")
    pipeline_path = settings.working_directory / "run/pipeline.json"
    if not pipeline_path.is_file():
        return prompt.read_text(encoding="utf-8")
    pipeline = json.loads(pipeline_path.read_text())
    if pipeline.get("pipeline") != "science":
        return prompt.read_text(encoding="utf-8")
    from automation.discussion_task.intake_routing import is_benchmark
    import hashlib
    proposal = (settings.working_directory / "run/proposal.md").read_bytes()
    if hashlib.sha256(proposal).hexdigest() != pipeline.get("proposal_sha256"):
        raise ValueError("approved proposal differs from trusted pipeline hash")
    route = "benchmark" if is_benchmark(proposal.decode("utf-8")) else "discovery"
    selected = prompt.with_name(f"{route}-{prompt.name}")
    _require_regular(selected, "route prompt")
    _require_within(selected.resolve(strict=True), prompt.parent.resolve(strict=True), "route prompt")
    return selected.read_text(encoding="utf-8")


def main() -> int:
    try:
        settings = CodexSettings.from_environment(os.environ)
        workspace = Path(os.environ["GITHUB_WORKSPACE"])
        runner_temp = Path(os.environ["RUNNER_TEMP"])
        validate_settings(settings, github_workspace=workspace, runner_temp=runner_temp)
        resolved_codex = _CODEX_PATH.resolve(strict=True)
        _require_regular(resolved_codex, "Codex executable")
        _require_within(
            resolved_codex,
            Path("/usr/local/lib/node_modules/@openai/codex"),
            "Codex executable",
        )
        if not os.access(_CODEX_PATH, os.X_OK):
            raise ValueError("Codex executable is not executable")

        actor = os.environ["GITHUB_ACTOR"]
        allowed_users = _comma_list(os.environ.get("RSI_CODEX_ALLOW_USERS", ""))
        allowed_bots = _comma_list(os.environ.get("RSI_CODEX_ALLOW_BOT_USERS", ""))
        if actor in allowed_users or (actor.endswith("[bot]") and actor in allowed_bots):
            permission = "none"
        else:
            permission = _repository_permission(
                os.environ["GITHUB_REPOSITORY"],
                actor,
                os.environ["RSI_GITHUB_TOKEN"],
            )
        if not actor_is_allowed(actor, permission, allowed_users, allowed_bots):
            raise PermissionError(f"GitHub actor {actor!r} is not authorized to run Codex")

        prompt = read_route_prompt(settings)
        print(
            "Running Codex with mounted authentication as the isolated "
            f"{settings.codex_user} user."
        )
        environment = {
            "HOME": os.environ.get("HOME", "/home/runner"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "PATH": "/usr/local/bin:/usr/bin:/bin",
        }
        try:
            returncode = run_with_capacity_retry(settings, prompt, environment)
        except RuntimeError as error:
            _record_failure(settings, error)
            raise
        if returncode != 0:
            return returncode
        _check_file_as_user(settings.output_file, settings.codex_user, nonempty=True)
        return 0
    except (KeyError, OSError, RuntimeError, ValueError, PermissionError) as error:
        print(f"Codex action failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
