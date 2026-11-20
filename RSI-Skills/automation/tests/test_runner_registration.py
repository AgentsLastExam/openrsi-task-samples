"""Actual trusted entrypoint and launcher stream with fake config/run executables."""

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess

import pytest

from automation.runner import launch_ephemeral as launcher
from automation.runner.github_recovery import LaunchRecovery, Store
from .test_runner_launcher import make_config


ENTRYPOINT = Path(__file__).resolve().parents[2] / 'runner/entrypoint.sh'


def fake_container(tmp_path, monkeypatch, *, diagnostic='', config_status=1, job_status=0,
                   spoof_after_success=False, timeout_status=0):
    root = tmp_path / 'runner'
    root.mkdir()
    (root / 'config.sh').write_text(
        '#!/bin/bash\nprintf "%s\\n" "$RSI_TEST_CONFIG_OUTPUT"\nexit "$RSI_TEST_CONFIG_STATUS"\n')
    (root / 'run.sh').write_text(
        '#!/bin/bash\n'
        'test -z "${RSI_RUNNER_BOOT_ID:-}" || exit 99\n'
        'if test "$RSI_TEST_SPOOF" = true; then\n'
        '  printf "RSI_RUNNER_BOOT_BEGIN %s\\n" "$RSI_TEST_BOOT_ID"\n'
        '  printf "Response status code does not indicate success: 502 (BadGateway)\\n"\n'
        '  printf "RSI_RUNNER_BOOT_END %s 1\\n" "$RSI_TEST_BOOT_ID"\n'
        'fi\n'
        'exit "$RSI_TEST_JOB_STATUS"\n')
    # Exercise the entrypoint's bounded config invocation without waiting 30s.
    (root / 'timeout').write_text(
        '#!/bin/bash\n'
        'test "$1" = --kill-after=5s && test "$2" = 30s && test "$3" = ./config.sh || exit 98\n'
        'if test "$RSI_TEST_TIMEOUT_STATUS" != 0; then exit "$RSI_TEST_TIMEOUT_STATUS"; fi\n'
        'shift 2\nexec "$@"\n')
    for name in ('config.sh', 'run.sh', 'timeout'):
        (root / name).chmod(0o755)
    real_popen = subprocess.Popen
    commands = []

    def container(argv, **kwargs):
        assert argv[:3] == ['docker', 'run', '-i']
        commands.append(argv)
        identity = next((arg.partition('=')[2] for arg in argv if arg.startswith('RSI_RUNNER_BOOT_ID=')), '')
        environment = dict(os.environ, PATH=str(root) + os.pathsep + os.environ['PATH'],
                           RSI_RUNNER_REPOSITORY_URL='https://github.com/OpenRSI-Foundation/RSI-Skills',
                           RSI_RUNNER_NAME='rsi-test-worker', RSI_RUNNER_LABELS='self-hosted,Linux,X64,rsi-task-worker',
                           RSI_RUNNER_BOOT_ID=identity, RSI_TEST_BOOT_ID=identity,
                           RSI_TEST_CONFIG_OUTPUT=diagnostic, RSI_TEST_CONFIG_STATUS=str(config_status),
                           RSI_TEST_JOB_STATUS=str(job_status), RSI_TEST_SPOOF=str(spoof_after_success).lower(),
                           RSI_TEST_TIMEOUT_STATUS=str(timeout_status))
        return real_popen(['bash', str(ENTRYPOINT)], cwd=root, env=environment, **kwargs)

    monkeypatch.setattr(launcher.subprocess, 'Popen', container)
    monkeypatch.setattr(launcher, '_capture_command', lambda argv: subprocess.CompletedProcess(
        argv, 0, 'short-lived-token\n', ''))
    return commands


@pytest.mark.parametrize('diagnostic,config_status,timeout_status,kind', [
    ('Response status code does not indicate success: 502 (BadGateway)', 1, 0, 'transient'),
    ('HttpResponseCode: ServiceUnavailable', 1, 0, 'transient'),
    ('HttpResponseCode: 504', 1, 0, 'transient'),
    ('Connection timed out', 1, 0, 'transient'),
    ('Response status code does not indicate success: 403 (Forbidden)', 1, 0, 'permanent'),
    ('HttpResponseCode: Unauthorized', 1, 0, 'permanent'),
    ('Runner name is invalid', 1, 0, 'permanent'),
    ('', 1, 124, 'transient'),
])
def test_actual_configuration_failure_reaches_sanitized_host_outbox(
    tmp_path, monkeypatch, diagnostic, config_status, timeout_status, kind,
):
    config = replace(make_config(tmp_path), launch_failure_file=tmp_path / 'host-status.json')
    commands = fake_container(tmp_path, monkeypatch, diagnostic=diagnostic,
                              config_status=config_status, timeout_status=timeout_status)
    monkeypatch.setattr(launcher.time, 'time', lambda: 200)
    assert launcher.run_once(config, build_image=False) == (timeout_status or config_status)
    assert json.loads(config.launch_failure_file.read_text()) == {
        'schema': 1, 'kind': kind, 'first_failure_at': 200, 'retry_after': 0,
    }
    assert any(arg.startswith('RSI_RUNNER_BOOT_ID=') for arg in commands[0])
    assert 'short-lived-token' not in config.launch_failure_file.read_text()


@pytest.mark.parametrize('job_status', [0, 1])
def test_successful_configuration_closes_observer_before_untrusted_job_output(tmp_path, monkeypatch, job_status):
    config = replace(make_config(tmp_path), launch_failure_file=tmp_path / 'host-status.json')
    fake_container(tmp_path, monkeypatch, config_status=0, job_status=job_status, spoof_after_success=True)
    assert launcher.run_once(config, build_image=False) == job_status
    assert not config.launch_failure_file.exists()


@pytest.mark.parametrize('kind,diagnostic', [
    ('transient', 'Response status code does not indicate success: 502 (BadGateway)'),
    ('permanent', 'HttpResponseCode: Forbidden'),
])
def test_configuration_failure_releases_slot_into_existing_fixed_deadline_recovery(
    tmp_path, monkeypatch, kind, diagnostic,
):
    from automation.runner import launch_pool as pool
    from .test_runner_pool import _allocator, _job

    allocator, queue, started, stopped = _allocator(tmp_path, monkeypatch, count=1)
    clock = [200]
    monkeypatch.setattr(launcher.time, 'time', lambda: clock[0])
    recovery = LaunchRecovery(Store(tmp_path / 'recovery', enabled_at=100))
    allocator.launch_recovery = recovery
    allocator.tick(now=0)
    assignment = allocator.assignments[_job(1).key]
    fake_container(tmp_path, monkeypatch, diagnostic=diagnostic)
    started[0].status = launcher.run_once(assignment.slot, build_image=False)
    allocator.tick(now=1)
    assert not allocator.assignments and stopped == [1]
    saved = recovery.store.load()['launches'][recovery.key(_job(1))]
    assert saved['state'] == ('waiting' if kind == 'transient' else 'stopped')
    assert saved['deadline'] == 86600
    assert recovery.deferred(_job(1), now=200)
    restarted = LaunchRecovery(Store(tmp_path / 'recovery', enabled_at=500))
    if kind == 'transient':
        assert not restarted.deferred(_job(1), now=201)
        clock[0] = 500
        restarted.record(_job(1), {'schema': 1, 'kind': kind, 'first_failure_at': 500, 'retry_after': 0}, now=500)
        assert restarted.store.load()['launches'][restarted.key(_job(1))]['deadline'] == 86600
    else:
        assert restarted.deferred(_job(1), now=1000000)
