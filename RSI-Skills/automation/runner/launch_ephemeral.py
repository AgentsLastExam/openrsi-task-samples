from __future__ import annotations

import argparse
import fcntl
import math
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import time
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path


_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_IMAGE = re.compile(r"[A-Za-z0-9_./-]+:[A-Za-z0-9_.-]+\Z")
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_JOB_LABEL = re.compile(r"rsi-task-run-[1-9][0-9]*-[1-9][0-9]*\Z")
_CONTROL_LABEL = re.compile(r"rsi-control-run-[1-9][0-9]*-[1-9][0-9]*-(event|intake|proposal_handoff|publisher|reset|notice)\Z")


def _runner_uid() -> int:
    return 1001 if os.getuid() == 1000 else 1000


class LauncherError(RuntimeError):
    """The host could not safely launch exactly one task runner."""


@dataclass(frozen=True)
class RunnerConfig:
    repository: str
    auth_file: Path | None
    archive_root: Path
    runner_slot: int | None = None
    provider_config: Path | None = None
    job_label: str | None = None
    image: str = "rsi-task-worker:2.337.0"
    runner_version: str = "2.337.0"
    runner_sha256: str = (
        "70920811a4f8ad4328818682bca5c6469c1c942fab52448868071d0063816613"
    )
    recovery_root: Path | None = None
    launch_failure_file: Path | None = None
    control_only: bool = False


def _metadata(path: Path, label: str) -> os.stat_result:
    try:
        return path.lstat()
    except FileNotFoundError:
        raise LauncherError(f"{label} was missing") from None


def validate_config(config: RunnerConfig) -> None:
    if _REPOSITORY.fullmatch(config.repository) is None:
        raise LauncherError("repository slug was invalid")
    if _IMAGE.fullmatch(config.image) is None:
        raise LauncherError("runner image name was invalid")
    if _VERSION.fullmatch(config.runner_version) is None:
        raise LauncherError("runner version was invalid")
    if _SHA256.fullmatch(config.runner_sha256) is None:
        raise LauncherError("runner checksum was invalid")
    if config.runner_slot is not None and config.runner_slot not in {1, 2, 3, 4, 5, 6}:
        raise LauncherError("runner slot was invalid")
    label_pattern = _CONTROL_LABEL if config.control_only else _JOB_LABEL
    if config.control_only and (config.auth_file is not None or config.provider_config is not None
                                or config.recovery_root is not None or config.job_label is None):
        raise LauncherError("control runner requires an exact job label and no model or recovery mounts")
    if not config.control_only and config.auth_file is None:
        raise LauncherError("task runner requires a Codex auth file")
    if (
        config.job_label is not None
        and label_pattern.fullmatch(config.job_label) is None
    ):
        raise LauncherError("runner job label was invalid")
    mount_paths = [config.archive_root]
    if config.auth_file is not None:
        mount_paths.append(config.auth_file)
    if config.recovery_root is not None:
        mount_paths.append(config.recovery_root)
    if config.provider_config is not None:
        mount_paths.append(config.provider_config)
    for path in mount_paths:
        if ":" in str(path) or "\n" in str(path) or "\r" in str(path):
            raise LauncherError("runner mount path was invalid")

    if config.auth_file is not None:
        auth = _metadata(config.auth_file, "Codex auth file")
        if stat.S_ISLNK(auth.st_mode) or not stat.S_ISREG(auth.st_mode):
            raise LauncherError("Codex auth file was not a regular file")
        if auth.st_uid != os.getuid() or auth.st_gid != os.getgid():
            raise LauncherError("Codex auth file was not owned by the launcher")
        if stat.S_IMODE(auth.st_mode) != 0o600:
            raise LauncherError("Codex auth file must have mode 0600")
        if auth.st_uid == _runner_uid():
            raise LauncherError("Codex auth UID collided with the runner UID")

    if config.provider_config is not None:
        provider = _metadata(config.provider_config, "provider configuration")
        if stat.S_ISLNK(provider.st_mode) or not stat.S_ISREG(provider.st_mode):
            raise LauncherError("provider configuration was not a regular file")
        if provider.st_uid != os.getuid() or provider.st_gid != os.getgid():
            raise LauncherError("provider configuration was not owned by the launcher")
        if stat.S_IMODE(provider.st_mode) != 0o644:
            raise LauncherError("provider configuration must have mode 0644")

    archive = _metadata(config.archive_root, "archive root")
    if stat.S_ISLNK(archive.st_mode) or not stat.S_ISDIR(archive.st_mode):
        raise LauncherError("archive root was not a regular directory")
    if archive.st_uid != os.getuid() or archive.st_gid != os.getgid():
        raise LauncherError("archive root was not owned by the launcher")
    if stat.S_IMODE(archive.st_mode) not in {0o700, 0o770}:
        raise LauncherError("archive root must have mode 0700 or 0770")
    if config.recovery_root is not None:
        recovery = _metadata(config.recovery_root, "recovery root")
        if stat.S_ISLNK(recovery.st_mode) or not stat.S_ISDIR(recovery.st_mode):
            raise LauncherError("recovery root was not a regular directory")
        if recovery.st_uid != os.getuid() or recovery.st_gid != os.getgid():
            raise LauncherError("recovery root was not owned by the launcher")
        if stat.S_IMODE(recovery.st_mode) not in {0o700, 0o770}:
            raise LauncherError("recovery root must have mode 0700 or 0770")


def registration_command(config: RunnerConfig) -> list[str]:
    return [
        "gh",
        "api",
        "--include",
        "--method",
        "POST",
        f"repos/{config.repository}/actions/runners/registration-token",
        "--jq",
        ".token",
    ]


def docker_build_command(config: RunnerConfig) -> list[str]:
    repository_root = Path(__file__).resolve().parents[2]
    return [
        "docker",
        "build",
        "--build-arg",
        f"RUNNER_VERSION={config.runner_version}",
        "--build-arg",
        f"RUNNER_SHA256={config.runner_sha256}",
        "--build-arg",
        f"RUNNER_UID={_runner_uid()}",
        "--build-arg",
        f"RUNNER_GID={os.getgid()}",
        "--tag",
        config.image,
        str(repository_root / "runner"),
    ]


def _runner_name(config: RunnerConfig) -> str:
    host = re.sub(r"[^A-Za-z0-9_.-]", "-", socket.gethostname())[:40]
    if config.runner_slot is not None:
        return f"rsi-task-worker-{host}-slot-{config.runner_slot}"
    return f"rsi-task-worker-{host}-{os.getpid()}"


def docker_run_command(config: RunnerConfig, *, boot_id: str | None = None) -> list[str]:
    runner_name = _runner_name(config)
    labels = "self-hosted,Linux,X64," + ("rsi-x-control" if config.control_only else "rsi-task-worker")
    if config.job_label is not None:
        labels += f",{config.job_label}"
    command = [
        "docker",
        "run",
        "-i",
        "--rm",
        "--name",
        runner_name,
        "--env",
        f"RSI_RUNNER_REPOSITORY_URL=https://github.com/{config.repository}",
        "--env",
        f"RSI_RUNNER_NAME={runner_name}",
        "--env",
        f"RSI_RUNNER_LABELS={labels}",
    ]
    if not config.control_only:
        command += ["--cap-add=ALL", "--security-opt=seccomp=unconfined",
                    "--security-opt=apparmor=unconfined", "--volume",
                    f"{config.auth_file.resolve()}:/run/rsi-codex/auth.json:rw", "--volume",
                    f"{config.archive_root.resolve()}:/rsi-run-output:rw"]
    if config.provider_config is not None:
        command.extend(
            [
                "--env",
                "RSI_CODEX_PROVIDER_CONFIG=/run/rsi-codex/provider.toml",
                "--volume",
                f"{config.provider_config.resolve()}:/run/rsi-codex/provider.toml:ro",
            ]
        )
    if config.recovery_root is not None:
        command += ["--env", "RSI_RECOVERY_ROOT=/rsi-recovery", "--volume",
                    f"{config.recovery_root.resolve()}:/rsi-recovery:rw"]
    if boot_id is not None:
        command += ["--env", f"RSI_RUNNER_BOOT_ID={boot_id}"]
    command.append(config.image)
    return command


def _capture_command(argv: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        raise LauncherError("GitHub runner registration timed out after 30 seconds") from None
    except OSError:
        raise LauncherError(f"could not start {argv[0]}") from None


def _open_log(path: Path):
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError:
        raise LauncherError("runner log could not be opened") from None
    os.fchmod(descriptor, 0o600)
    return os.fdopen(descriptor, "a", encoding="utf-8")


def _stream_command(
    argv: list[str],
    *,
    log_path: Path,
    input_text: str | None = None,
    secret: str | None = None,
    on_line: Callable[[str], object] | None = None,
) -> int:
    try:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except OSError:
        raise LauncherError(f"could not start {argv[0]}") from None

    if input_text is not None:
        assert process.stdin is not None
        try:
            process.stdin.write(input_text)
            process.stdin.close()
        except BrokenPipeError:
            pass
    assert process.stdout is not None
    with _open_log(log_path) as log:
        for line in process.stdout:
            safe = line.replace(secret, "[REDACTED]") if secret else line
            if on_line is not None:
                on_line(safe)
            sys.stdout.write(safe)
            sys.stdout.flush()
            log.write(safe)
            log.flush()
    return process.wait()


def _acquire_lock(archive_root: Path) -> int:
    lock_path = archive_root / ".runner.lock"
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(lock_path, flags, 0o600)
        os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        raise LauncherError("another task runner is already active") from None
    except OSError:
        raise LauncherError("runner lock could not be acquired") from None
    return descriptor


def _log_path(archive_root: Path) -> Path:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return archive_root / f"runner-{timestamp}-{os.getpid()}.log"


def _registration_failure(config: RunnerConfig, *, kind: str, first_failure_at=None, retry_after=0) -> None:
    if config.launch_failure_file is None:
        return
    path = config.launch_failure_file
    descriptor, temporary = tempfile.mkstemp(prefix=".registration-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"schema": 1, "kind": kind,
                       "first_failure_at": time.time() if first_failure_at is None else first_failure_at,
                       "retry_after": retry_after}, stream, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _configuration_failure(diagnostic: str, exit_code: int) -> tuple[str, float]:
    """Classify trusted config.sh output only, never workflow/model stdout."""
    from automation.github_retry import transient_http_error
    from automation.runner.github_recovery import classify_failure

    codes = re.findall(
        r'(?i)(?:Response status code does not indicate success:\s*|HttpResponseCode[\'"]?\s*[:=]\s*[\'"]?)([1-5]\d\d|[a-z]+)',
        diagnostic,
    )
    if codes:
        last = codes[-1]
        names = {code.name.replace("_", "").lower(): code.value for code in HTTPStatus}
        status = int(last) if last.isdigit() else names.get(last.lower())
        if status is not None:
            headers = dict(re.findall(
                r'(?im)^(Retry-After|X-RateLimit-Remaining|X-RateLimit-Reset):\s*([^\r\n]+)', diagnostic,
            ))
            signal = transient_http_error(status, headers, {"message": diagnostic}, operation="runner.registration")
            return ("transient", signal.retry_after or 0) if signal else ("permanent", 0)
    if exit_code in {124, 137}:
        return "transient", 0  # Trusted entrypoint's bounded config timeout.
    evidence = classify_failure("GitHub runner registration", diagnostic, failed_at=time.time())
    return ("transient", evidence.retry_after) if evidence else ("permanent", 0)


class _RegistrationBoot:
    """One nonce-identified trusted boot window; success closes it permanently."""
    def __init__(self, config: RunnerConfig):
        self.config = config
        self.identity = secrets.token_hex(16)
        self.active = False
        self.closed = False
        self.lines: list[str] = []
        self.exit_code: int | None = None
        self.first_failure_at: float | None = None

    def observe(self, line: str) -> None:
        if self.closed:
            return
        marker = line.rstrip("\r\n")
        if not self.active:
            if marker == f"RSI_RUNNER_BOOT_BEGIN {self.identity}":
                self.active = True
            return
        match = re.fullmatch(rf"RSI_RUNNER_BOOT_END {self.identity} ([0-9]{{1,3}})", marker)
        if match and int(match[1]) <= 255:
            self.exit_code = int(match[1])
            self.closed = True
            return
        self.lines.append(line)
        if self.first_failure_at is None and _configuration_failure("".join(self.lines), 0)[0] == "transient":
            self.first_failure_at = time.time()

    def record_failure(self) -> None:
        if self.exit_code is None or self.exit_code == 0:
            return
        kind, delay = _configuration_failure("".join(self.lines), self.exit_code)
        _registration_failure(self.config, kind=kind, first_failure_at=self.first_failure_at, retry_after=delay)


def run_once(config: RunnerConfig, *, build_image: bool = True) -> int:
    validate_config(config)
    lock_descriptor = _acquire_lock(config.archive_root)
    log_path = _log_path(config.archive_root)
    try:
        if build_image:
            build_status = _stream_command(
                docker_build_command(config),
                log_path=log_path,
            )
            if build_status != 0:
                return build_status

        try:
            registration = _capture_command(registration_command(config))
        except LauncherError as error:
            _registration_failure(config, kind="transient" if "timed out" in str(error) else "permanent")
            raise
        if registration.returncode != 0:
            from automation.runner.github_recovery import classify_failure, response_parts
            from automation.github_retry import transient_http_error
            evidence = classify_failure("GitHub runner registration", registration.stderr, failed_at=time.time())
            status, headers, body = response_parts(registration.stdout)
            signal = transient_http_error(status, headers, body or {"message": registration.stderr}, operation="runner.registration") if status else None
            _registration_failure(config, kind="transient" if signal or evidence else "permanent",
                                  first_failure_at=evidence.first_failure_at if evidence else None,
                                  retry_after=signal.retry_after if signal else (evidence.retry_after if evidence else 0))
            return registration.returncode
        from automation.runner.github_recovery import response_parts
        token = response_parts(registration.stdout)[2].strip()
        if not token or any(character.isspace() for character in token):
            _registration_failure(config, kind="permanent")
            raise LauncherError("runner registration token was invalid")
        boot = _RegistrationBoot(config)
        status = _stream_command(
            docker_run_command(config, boot_id=boot.identity),
            log_path=log_path,
            input_text=token + "\n",
            secret=token,
            on_line=boot.observe,
        )
        boot.record_failure()
        return status
    finally:
        os.close(lock_descriptor)


def run_continuously(
    config: RunnerConfig,
    *,
    restart_delay: float,
    run: Callable[[RunnerConfig], int] = run_once,
    sleep: Callable[[float], object] = time.sleep,
) -> None:
    while True:
        status = run(config)
        print(
            f"ephemeral runner exited with status {status}; restarting in "
            f"{restart_delay:g} seconds",
            file=sys.stderr,
        )
        sleep(restart_delay)


def _restart_delay(value: str) -> float:
    delay = float(value)
    if not math.isfinite(delay) or not 1.0 <= delay <= 300.0:
        raise argparse.ArgumentTypeError("restart delay must be between 1 and 300")
    return delay


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build and launch one ephemeral RSI task runner."
    )
    parser.add_argument("--repository", required=True)
    parser.add_argument("--auth-file", type=Path)
    parser.add_argument("--control-only", action="store_true")
    parser.add_argument("--archive-root", required=True, type=Path)
    parser.add_argument("--recovery-root", type=Path)
    parser.add_argument("--launch-failure-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--runner-slot", type=int, choices=(1, 2, 3, 4, 5, 6))
    parser.add_argument("--provider-config", type=Path)
    parser.add_argument("--job-label")
    parser.add_argument("--skip-build", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--continuous", action="store_true")
    parser.add_argument("--restart-delay", type=_restart_delay, default=5.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        config = RunnerConfig(
            arguments.repository,
            arguments.auth_file,
            arguments.archive_root,
            runner_slot=arguments.runner_slot,
            provider_config=arguments.provider_config,
            job_label=arguments.job_label,
            recovery_root=arguments.recovery_root,
            launch_failure_file=arguments.launch_failure_file,
            control_only=arguments.control_only,
        )
        if arguments.continuous:
            run_continuously(
                config,
                restart_delay=arguments.restart_delay,
                run=lambda current: run_once(
                    current,
                    build_image=not arguments.skip_build,
                ),
            )
            return 0
        return run_once(config, build_image=not arguments.skip_build)
    except KeyboardInterrupt:
        return 0
    except LauncherError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
