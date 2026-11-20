from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest


ROOT = Path(__file__).resolve().parents[2]
SKILLS = ROOT / ".agents/skills"


@pytest.fixture(scope="module", params=("harbor-task-agent", "harbor-task-refiner"))
def validator_module(request: pytest.FixtureRequest) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        request.param.replace("-", "_") + "_validate_task",
        SKILLS / request.param / "scripts/validate_task.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "dont_write_bytecode", True)
        spec.loader.exec_module(module)
    return module


def error_codes(validator: object) -> set[str]:
    return {
        finding.code
        for finding in validator.findings
        if finding.severity == "ERROR"
    }


@pytest.mark.parametrize("validator_module", ["harbor-task-agent"], indirect=True)
def test_submission_cap_does_not_require_time_for_every_judge_run(
    tmp_path: Path, validator_module: ModuleType
) -> None:
    (tmp_path / "README.md").write_text("rsi run --max-submissions 32\n")
    validator = validator_module.Validator(tmp_path)
    validator.config = {
        "agent": {"timeout_sec": 48 * 60 * 60},
        "verifier": {"timeout_sec": 4 * 60 * 60},
    }

    validator._task_config()

    assert error_codes(validator).isdisjoint(
        {"TIMEOUT_INVALID", "TIMEOUT_BUDGET_INVALID"}
    )


@pytest.mark.parametrize("validator_module", ["harbor-task-agent"], indirect=True)
@pytest.mark.parametrize("phase", ["agent", "verifier"])
@pytest.mark.parametrize("timeout", [0, -1, True, "3600", None])
def test_task_timeouts_still_require_positive_numbers(
    tmp_path: Path, validator_module: ModuleType, phase: str, timeout: object
) -> None:
    validator = validator_module.Validator(tmp_path)
    validator.config = {
        "agent": {"timeout_sec": 48 * 60 * 60},
        "verifier": {"timeout_sec": 4 * 60 * 60},
    }
    validator.config[phase]["timeout_sec"] = timeout

    validator._task_config()

    assert "TIMEOUT_INVALID" in error_codes(validator)


@pytest.mark.parametrize(
    ("work_gpus", "judge_gpus", "expected"),
    [
        (0, 0, set()),
        (0, 1, set()),
        (1, 0, set()),
        (1, 1, set()),
        (-1, 0, {"WORK_GPU_INVALID"}),
        (True, 0, {"WORK_GPU_INVALID"}),
        (0.0, 0, {"WORK_GPU_INVALID"}),
        ("0", 0, {"WORK_GPU_INVALID"}),
        (None, 0, {"WORK_GPU_INVALID"}),
        # The Harness compiler owns the Judge schema; gpus defaults to 0.
        (0, None, set()),
        (0, "0", set()),
    ],
)
def test_phase_gpu_counts_require_explicit_nonnegative_integers(
    tmp_path: Path,
    validator_module: ModuleType,
    work_gpus: object,
    judge_gpus: object,
    expected: set[str],
) -> None:
    validator = validator_module.Validator(tmp_path)
    validator.config = {
        "environment": {} if work_gpus is None else {"gpus": work_gpus},
        "metadata": {
            "rsi_harness": {
                "verifier": {} if judge_gpus is None else {"gpus": judge_gpus}
            }
        },
    }

    validator._task_config()

    assert error_codes(validator) & {"WORK_GPU_INVALID"} == expected


def task_config(**judge: object) -> dict[str, object]:
    return {
        "environment": {"gpus": 0, "workdir": "/workspace"},
        "metadata": {"rsi_harness": {"verifier": dict(judge)}},
        "agent": {"timeout_sec": 3600},
        "verifier": {"timeout_sec": 600},
    }


def finding_codes(validator: object, severity: str) -> set[str]:
    return {f.code for f in validator.findings if f.severity == severity}


@pytest.mark.parametrize(
    ("judge", "errors", "warnings"),
    [
        ({}, set(), set()),
        ({"visibility": "hidden", "clean_image": True}, set(), set()),
        ({"visibility": "public"}, {"JUDGE_VISIBILITY_PUBLIC"}, set()),
        ({"model_access": True}, {"JUDGE_METADATA_NOT_GENERAL"}, set()),
        ({"judge_model": "gpt-5"}, {"JUDGE_METADATA_NOT_GENERAL"}, set()),
        ({"judge_model_effort": "high"}, {"JUDGE_METADATA_NOT_GENERAL"}, set()),
        ({"clean_image": False}, set(), {"CLEAN_IMAGE_DISABLED"}),
    ],
)
def test_judge_metadata_applies_general_task_policy_only(
    tmp_path: Path,
    validator_module: ModuleType,
    judge: dict[str, object],
    errors: set[str],
    warnings: set[str],
) -> None:
    policy = {
        "JUDGE_VISIBILITY_PUBLIC",
        "JUDGE_METADATA_NOT_GENERAL",
        "CLEAN_IMAGE_DISABLED",
    }
    validator = validator_module.Validator(tmp_path)
    validator.config = task_config(**judge)

    validator._task_config()

    assert finding_codes(validator, "ERROR") & policy == errors
    assert finding_codes(validator, "WARNING") & policy == warnings


@pytest.mark.parametrize(
    ("workdir", "judge", "error", "warning"),
    [
        ("/", {}, "ROOT_WORKDIR_UNCLEAN", None),
        ("/", {"clean_image": False}, None, "ROOT_WORKDIR_COST"),
        ("/logs/agent", {}, "WORKDIR_INVALID", None),
        ("/logs", {}, "WORKDIR_INVALID", None),
    ],
)
def test_workdir_keeps_the_clean_judge_and_engine_mounts(
    tmp_path: Path,
    validator_module: ModuleType,
    workdir: str,
    judge: dict[str, object],
    error: str | None,
    warning: str | None,
) -> None:
    validator = validator_module.Validator(tmp_path)
    validator.config = task_config(**judge)
    validator.config["environment"]["workdir"] = workdir

    validator._task_config()

    root = {"ROOT_WORKDIR_UNCLEAN", "WORKDIR_INVALID"}
    assert finding_codes(validator, "ERROR") & root == ({error} if error else set())
    if warning:
        assert warning in finding_codes(validator, "WARNING")


def sandbox_task(tmp_path: Path, phases: tuple[str, ...]) -> dict[str, object]:
    inner = tmp_path / "tests/suite/fix-git"
    (inner / "tests").mkdir(parents=True)
    (inner / "solution").mkdir()
    (inner / "task.toml").write_text('[environment]\ndocker_image = "x"\n')
    (inner / "tests/test.sh").write_text(
        "pip install pytest==8.0.0\necho 1 > /logs/verifier/reward.txt\n"
    )
    (inner / "solution/solve.sh").write_text("cat /tests/expected.txt\n")
    (tmp_path / "tests/test.sh").write_text(
        "#!/bin/bash\nharbor run -p /tests/suite/fix-git\n"
        "python3 -c 'open(\"/logs/verifier/reward.json\", \"x\")'\n"
    )
    dev = tmp_path / "environment/dev/hello"
    (dev / "tests").mkdir(parents=True)
    (dev / "task.toml").write_text("")
    (dev / "tests/test.sh").write_text("echo dev\n")
    (dev / "requirements.txt").write_text("pytest\n")
    (dev / "solution").mkdir()
    (dev / "solution/solve.sh").write_text("echo hi\n")
    (tmp_path / "environment/Dockerfile").write_text("FROM python:3.12\n")
    (tmp_path / "README.md").write_text(
        "rsi-harness run --primary-reward reward --score-direction maximize\n"
    )
    config = task_config()
    config["metadata"]["rsi_harness"]["sandbox"] = {
        "version": 2,
        "environments": {phase: {"network": ["none"], "pull": True} for phase in phases},
    }
    return config


def test_inner_harbor_tasks_are_opaque_under_a_matching_sandbox_grant(
    tmp_path: Path, validator_module: ModuleType
) -> None:
    config = sandbox_task(tmp_path, ("work", "judge"))
    validator = validator_module.Validator(tmp_path)
    validator.config = config

    validator._environment()
    validator._verifier()
    validator._readme()

    errors = finding_codes(validator, "ERROR")
    assert errors.isdisjoint(
        {
            "VERIFIER_RUNTIME_INSTALL",
            "LEGACY_REWARD_FORBIDDEN",
            "TEST_ASSET_MISSING",
            "PIP_UNPINNED",
            "README_MAX_SUBMISSIONS",
        }
    )
    assert "README_SANDBOX_POLICY" in errors
    assert [
        f.path for f in validator.findings if f.code == "ENVIRONMENT_PRIVATE_MATERIAL"
    ] == ["environment/dev/hello/solution/solve.sh"]

    (tmp_path / "README.md").write_text(
        "rsi-harness run --primary-reward reward --score-direction maximize "
        "--sandbox-policy /etc/rsi/policy.toml --max-submissions 0\n"
    )
    validator = validator_module.Validator(tmp_path)
    validator.config = config
    validator._readme()
    assert finding_codes(validator, "ERROR") == {"README_MAX_SUBMISSIONS"}


@pytest.mark.parametrize("version", [1, 2])
def test_inner_harbor_tasks_need_a_version_2_judge_grant(
    tmp_path: Path, validator_module: ModuleType, version: int
) -> None:
    config = sandbox_task(tmp_path, ("work",) if version == 2 else ())
    if version == 1:
        # Version 1 profiles run offline commands, not Harbor tasks.
        config["metadata"]["rsi_harness"]["sandbox"] = {
            "version": 1,
            "judge": {"profiles": ["offline-python"]},
        }
    validator = validator_module.Validator(tmp_path)
    validator.config = config

    validator._verifier()

    assert {"VERIFIER_RUNTIME_INSTALL", "LEGACY_REWARD_FORBIDDEN"} <= finding_codes(
        validator, "ERROR"
    )


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("Omit `--max-submissions` for unlimited submissions.", set()),
        ("--max-submissions 8", set()),
        ("--max-submissions=8", set()),
        ("--max-submissions 0", {"README_MAX_SUBMISSIONS"}),
        ("--max-submissions=-1", {"README_MAX_SUBMISSIONS"}),
        ("--max-submissions 8 or --max-submissions 0", {"README_MAX_SUBMISSIONS"}),
        ("Add `--max-submissions <confirmed-count>` for a cap.", set()),
        ("Pass --max-submissions N for a cap.", set()),
        ('--max-submissions "$CAP"', set()),
    ],
)
def test_submission_cap_is_checked_only_when_given_a_value(
    tmp_path: Path, validator_module: ModuleType, command: str, expected: set[str]
) -> None:
    (tmp_path / "README.md").write_text(
        f"run --primary-reward reward --score-direction maximize {command}\n"
    )
    validator = validator_module.Validator(tmp_path)
    validator.config = task_config()

    validator._readme()

    assert finding_codes(validator, "ERROR") == expected


@pytest.mark.parametrize(
    ("work_gpus", "judge", "gpus_flag", "expected"),
    [
        (0, {}, "", set()),
        (1, {"gpus": 1}, "", set()),
        (0, {"gpus": 2}, "", {"README_GPU_POOL"}),
        (0, {"gpus": 2}, '--gpus "$RSI_GPU_POOL"', set()),
    ],
)
def test_cpu_work_with_a_gpu_judge_needs_a_gpu_pool(
    tmp_path: Path,
    validator_module: ModuleType,
    work_gpus: int,
    judge: dict[str, object],
    gpus_flag: str,
    expected: set[str],
) -> None:
    (tmp_path / "README.md").write_text(
        f"run --primary-reward reward --score-direction maximize {gpus_flag}\n"
    )
    validator = validator_module.Validator(tmp_path)
    validator.config = task_config(**judge)
    validator.config["environment"]["gpus"] = work_gpus

    validator._readme()

    assert finding_codes(validator, "ERROR") == expected


def test_sandbox_tasks_ship_a_valid_operator_policy(
    tmp_path: Path,
    validator_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = sandbox_task(tmp_path, ("judge",))
    validator = validator_module.Validator(tmp_path)
    validator.config = config
    validator._operator_policy()
    assert finding_codes(validator, "ERROR") == {"SANDBOX_POLICY_MISSING"}

    (tmp_path / "operator-policy.toml").write_text("version = 2\n")
    validator = validator_module.Validator(tmp_path)
    validator.config = config
    validator._operator_policy()
    assert not validator.findings

    detail = '{"operator_policy": "invalid: max_builds must be greater than 0"}'
    monkeypatch.setattr(
        validator_module, "run_compiler", lambda *_: ("passed", detail)
    )
    validator_module.main([str(tmp_path), "--json", "--harness-root", "/h"])
    findings = json.loads(capsys.readouterr().out)["findings"]
    assert {
        "code": "SANDBOX_POLICY_INVALID",
        "message": "max_builds must be greater than 0",
    } in [{"code": f["code"], "message": f["message"]} for f in findings]


@pytest.fixture(
    scope="module",
    params=("multi-node-harbor-task-agent", "bluevela-multi-node-harbor-task-agent"),
)
def cluster_validator(request: pytest.FixtureRequest) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        request.param.replace("-", "_") + "_validate_task",
        SKILLS / request.param / "scripts/validate_task.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "dont_write_bytecode", True)
        spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("workdir", "judge", "errors"),
    [
        ("/", {}, {"ROOT_WORKDIR_UNSUPPORTED"}),
        ("/", {"clean_image": False}, {"ROOT_WORKDIR_UNSUPPORTED", "CLEAN_IMAGE_IGNORED"}),
        ("/workspace", {"clean_image": False}, {"CLEAN_IMAGE_IGNORED"}),
        ("/workspace", {}, set()),
    ],
)
def test_cluster_judges_are_always_clean(
    tmp_path: Path,
    cluster_validator: ModuleType,
    workdir: str,
    judge: dict[str, object],
    errors: set[str],
) -> None:
    validator = cluster_validator.Validator(tmp_path)
    validator.config = task_config(**judge)
    validator.config["environment"]["workdir"] = workdir

    validator._task_config()

    codes = {"ROOT_WORKDIR_UNSUPPORTED", "CLEAN_IMAGE_IGNORED"}
    assert finding_codes(validator, "ERROR") & codes == errors


def test_pip_option_values_are_not_requirements(validator_module: ModuleType) -> None:
    command = (
        "--no-cache --python /opt/venv/bin/python "
        "--exclude-newer 2025-10-05T00:00:00Z vllm==0.11.0"
    )

    assert validator_module.Validator._pip_requirements(command) == ["vllm==0.11.0"]


@pytest.fixture(scope="module")
def preflight_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "harbor_task_validator_preflight",
        SKILLS / "harbor-task-validator/scripts/preflight_task.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "dont_write_bytecode", True)
        spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("work_gpus", "judge_gpus"), [(0, 0), (0, 1), (1, 0), (1, 1)])
def test_baseline_judge_requirements_are_independent_of_work_gpus(
    preflight_module: ModuleType, work_gpus: int, judge_gpus: int
) -> None:
    config = {
        "environment": {"gpus": work_gpus},
        "metadata": {"rsi_harness": {"verifier": {"gpus": judge_gpus}}},
        "verifier": {"timeout_sec": 60, "network_mode": "no-network"},
    }

    assert preflight_module.baseline_judge_requirements(config) == (
        judge_gpus,
        60.0,
        "no-network",
    )


@pytest.mark.parametrize(
    ("sandbox", "phases"),
    [
        (None, []),
        ({"version": 1, "judge": {"profiles": ["offline-python"]}}, ["judge"]),
        ({"version": 2, "environments": {"work": {}, "judge": {}}}, ["work", "judge"]),
    ],
)
def test_planner_reports_the_sandbox_phases_that_need_a_policy(
    preflight_module: ModuleType, sandbox: dict | None, phases: list[str]
) -> None:
    rsi_harness = {} if sandbox is None else {"sandbox": sandbox}
    config = {"metadata": {"rsi_harness": rsi_harness}}

    assert preflight_module.sandbox_phases(config) == phases


def test_default_image_tag_is_lowercase(
    tmp_path: Path, preflight_module: ModuleType
) -> None:
    task = tmp_path / "post-training-qwen-122B-rl"
    (task / "environment").mkdir(parents=True)
    (task / "environment" / "Dockerfile").write_text("FROM scratch\n")

    tag = preflight_module.default_image_tag(task)

    assert tag.startswith("rsi-preflight-post-training-qwen-122b-rl:")
    assert tag == tag.lower()


def test_environment_inspection_does_not_request_gpus(
    tmp_path: Path, preflight_module: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = []

    def capture_command(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(preflight_module.subprocess, "run", capture_command)
    preflight_module.create_inspection_container(
        image="test-image",
        name="inspection",
        network="inspection-net",
        task_dir=tmp_path,
        workdir="/workspace",
        environment={"gpus": 0},
        compose=tmp_path / "environment/docker-compose.yaml",
    )

    assert [command[:2] for command in commands] == [
        ["docker", "create"],
        ["docker", "start"],
        ["docker", "exec"],
    ]
    assert f"type=bind,src={tmp_path / 'tests'},dst=/tests,readonly" in commands[0]
    assert not {"--gpus", "--runtime", "--device", "nvidia-smi"}.intersection(
        argument for command in commands for argument in command
    )


def test_task_config_defers_supported_gpu_and_wildcard_fields_to_harness(
    tmp_path: Path, validator_module: ModuleType
) -> None:
    task = tmp_path / "search-r1-rollout-reward"
    task.mkdir()
    validator = validator_module.Validator(task)
    validator.config = {
        "schema_version": "1.4",
        "task": {
            "name": "rsi/search-r1-rollout-reward",
            "version": "1.0.0",
            "description": "Tune rollout reward.",
        },
        "metadata": {
            "author_name": "Rulin Shao",
            "author_email": "rulins@cs.washington.edu",
            "difficulty_explanation": "Requires GPU experimentation.",
            "verification_explanation": "Judge evaluates the candidate.",
            "category": "ML",
            "subcategory": "Training",
            "tags": ["gpu"],
            "expert_time_estimate_hours": 4,
            "rsi_harness": {"verifier": {"gpus": 1}},
        },
        "environment": {
            "gpus": 1,
            "gpu_types": ["NVIDIA-A100-80GB-PCIe"],
            "workdir": "/workspace",
            "network_mode": "allowlist",
            "allowed_hosts": ["*.huggingface.co"],
        },
        "agent": {"timeout_sec": 7200},
        "verifier": {"timeout_sec": 600},
    }

    validator._task_config()

    assert error_codes(validator).isdisjoint(
        {
            "SLUG_TOO_LONG",
            "GPU_TYPES_FORBIDDEN",
            "NETWORK_WILDCARD_UNSUPPORTED",
        }
    )


def test_text_assets_do_not_require_canaries_or_placeholder_word_scans(
    tmp_path: Path, validator_module: ModuleType
) -> None:
    (tmp_path / "notes.md").write_text("TODO is ordinary task content.\n")
    (tmp_path / "data.json").write_text('{"status": "TBD"}\n')
    validator = validator_module.Validator(tmp_path)

    validator._package_files()

    assert error_codes(validator).isdisjoint(
        {
            "CANARY_MISSING",
            "CANARY_NOT_COMMENT",
            "COMMENTLESS_TEXT_FORMAT",
            "UNRESOLVED_PLACEHOLDER",
        }
    )


def test_package_files_reject_files_over_github_git_limit(
    tmp_path: Path, validator_module: ModuleType
) -> None:
    large_asset = tmp_path / "tests" / "documents.parquet"
    large_asset.parent.mkdir()
    with large_asset.open("wb") as stream:
        stream.truncate(100 * 1024 * 1024 + 1)
    validator = validator_module.Validator(tmp_path)

    validator._package_files()

    finding = next(
        finding
        for finding in validator.findings
        if finding.code == "TASK_FILE_TOO_LARGE"
    )
    assert finding.severity == "ERROR"
    assert finding.path == "tests/documents.parquet"
    assert "104857601 bytes" in finding.message
    assert "104857600 bytes" in finding.message


def test_plain_budget_flag_is_a_valid_task_file(
    tmp_path: Path, validator_module: ModuleType
) -> None:
    (tmp_path / "OVER_BUDGET.flag").touch()
    validator = validator_module.Validator(tmp_path)

    validator._package_files()

    assert not error_codes(validator)
    assert (tmp_path / "OVER_BUDGET.flag").read_bytes() == b""


def test_instruction_style_and_prose_paths_are_advisory(
    tmp_path: Path, validator_module: ModuleType
) -> None:
    (tmp_path / "instruction.md").write_text(
        "# Improve retrieval\n\n"
        "Use the corpus/index/E5 representation described at "
        "https://github.com/example/project.\n"
    )
    validator = validator_module.Validator(tmp_path)

    validator._instruction()

    assert error_codes(validator).isdisjoint(
        {
            "INSTRUCTION_WORKSPACE_MISSING",
            "INSTRUCTION_BASELINE_MISSING",
            "INSTRUCTION_RESEARCH_LOOP_MISSING",
            "INSTRUCTION_EDITABLE_SCOPE_MISSING",
            "INSTRUCTION_FIXED_SCOPE_MISSING",
            "INSTRUCTION_EVALUATION_MISSING",
            "INSTRUCTION_SUBMISSION_CHECKLIST_MISSING",
            "INSTRUCTION_PROVENANCE_DETAIL",
            "INSTRUCTION_RELATIVE_PATH",
        }
    )


def test_environment_build_reproducibility_heuristics_are_advisory(
    tmp_path: Path, validator_module: ModuleType
) -> None:
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "FROM --platform=linux/amd64 ubuntu:24.04\n"
        "RUN apt-get update && apt-get install -y git=1:2.43.0-1ubuntu7\n"
        "RUN git clone https://github.com/example/project.git /workspace/project\n"
        "RUN make -j\"$(nproc)\"\n"
    )
    validator = validator_module.Validator(tmp_path)

    validator._dockerfile(dockerfile)

    assert error_codes(validator).isdisjoint(
        {"DOCKERFILE_PLATFORM", "APT_VERSION_PIN", "GIT_REF_MUTABLE", "NPROC_BARE"}
    )


def test_verifier_implementation_heuristics_are_advisory(
    tmp_path: Path, validator_module: ModuleType
) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    script = tests / "test.sh"
    script.write_text(
        "#!/bin/sh\n"
        "curl https://evaluator.example/api > /tmp/result.json\n"
        "pytest -n \"$(nproc)\" /tests/test_score.py\n"
        "printf '{\"reward\": 1}' > /logs/verifier/reward.json\n"
    )
    script.chmod(0o755)
    environment = tmp_path / "environment"
    environment.mkdir()
    (environment / "Dockerfile").write_text(
        "FROM ubuntu:24.04\nRUN pip install pytest==8.3.5\n"
    )
    validator = validator_module.Validator(tmp_path)

    validator._verifier()

    assert error_codes(validator).isdisjoint(
        {
            "VERIFIER_NETWORK_FETCH",
            "NPROC_BARE",
            "VERIFIER_INTERMEDIATE_FILE",
            "REWARD_NOT_EXCLUSIVE",
            "PYTEST_PIN",
        }
    )


def test_readme_and_shared_path_wording_heuristics_are_advisory(
    tmp_path: Path, validator_module: ModuleType
) -> None:
    (tmp_path / "README.md").write_text(
        "Run with --primary-reward reward --score-direction maximize "
        "--max-submissions 3.\n"
    )
    (tmp_path / "instruction.md").write_text("# Task\n")
    tests = tmp_path / "tests"
    solution = tmp_path / "solution"
    tests.mkdir()
    solution.mkdir()
    (tests / "check.py").write_text("p = '/workspace/shared/candidate'\n")
    (solution / "solve.sh").write_text("cat /workspace/shared/candidate\n")
    validator = validator_module.Validator(tmp_path)

    validator._readme()
    validator._shared_references()

    assert error_codes(validator).isdisjoint(
        {"README_GPU_POOL", "SHARED_OUTPUT_UNDOCUMENTED"}
    )


def test_cluster_work_gpus_sandbox_grants_and_allowlist(
    tmp_path: Path, cluster_validator: ModuleType
) -> None:
    validator = cluster_validator.Validator(tmp_path)
    validator.config = task_config()
    validator.config["environment"]["gpus"] = 0
    validator.config["metadata"]["rsi_harness"]["sandbox"] = {"version": 2}
    validator.config["verifier"]["network_mode"] = "allowlist"
    validator.config["verifier"]["allowed_hosts"] = ["api.example.com"]

    validator._task_config()

    errors = finding_codes(validator, "ERROR")
    assert {"SANDBOX_NOT_CLUSTER", "NETWORK_ALLOWLIST_CLUSTER"} <= errors
    # CPU Work runs only on single-node Slurm; Blue Vela requires Work GPUs.
    bluevela = Path(cluster_validator.__file__).parents[1].name.startswith("bluevela-")
    assert ("WORK_GPU_INVALID" in errors) == bluevela
