#!/usr/bin/env python3
"""Static checks for Science with public standards and model-access judging.

Judge implementation may be hidden (new-task default) or explicitly public.

A public science package keeps every Judge rule file under ``tests/`` (see
references/science-task-template.md). These checks cover structure and ID
closure only; they never evaluate science or run the Judge. Standard library
only; PyYAML is imported lazily for the contract and its absence is a warning.

When a task uses the skill's Judge library, ``tests/science_judge.py`` must be
a byte-for-byte copy of a released version of the library, as listed in
``assets/science_judge_releases.json`` (version and sha256) and not marked as
no longer accepted; a task keeps the version it was authored with, and a copy
of an older release than ``assets/science_judge.py`` is a warning, not an
error. ``tests/judge.py`` is its entry: a ``JudgeConfig`` whose literals (or
simple constant arithmetic) are checked against ``task.toml`` and the task's
own release, behind the template's ``sys.path`` line and
``sys.exit(<library>.main(CONFIG))`` guard.

The Judge calls a model only through ``rsi-agent``: the library implies it,
and a task with its own Judge must call ``rsi-agent exec``. A release whose
rubric reviews are ``rsi-agent llm`` calls (version 5) also needs
``judge_model`` in ``[metadata.rsi_harness.verifier]``. Code under
``tests/`` is scanned statically for direct model access (model SDK or HTTP
client imports, Agent CLI commands, model API URLs, credential variables);
the scan is best-effort, backed by public review of ``tests/`` and by the
Harness, which gives the Judge no credentials and no egress beyond the pinned
model endpoints.
"""
from __future__ import annotations

import ast
import dataclasses
import hashlib
import importlib.util
import json
import os
import posixpath
import re
import shlex
import sys
from collections.abc import Callable, Iterable
from pathlib import Path, PurePosixPath
from typing import Any

PUBLIC_STANDARD_FILES = ("rubrics.json", "science-contract.yaml", "sources.json")
PUBLIC_STANDARD_DIR = "environment/science-public"

RULE_FILES = (
    "rubrics.json",
    "reviewer.md",
    "review.schema.json",
    "integrity.md",
    "integrity.schema.json",
    "science-contract.yaml",
    "coverage.md",
)
CONTRACT_BLOCKS = (
    "target",
    "research_contract",
    "verification_contract",
    "decision_and_feedback",
    "prior_results",
    "execution",
)
DIGEST_PATTERN = "^[a-f0-9]{64}$"
SOURCE_KINDS = ("split", "gold", "condition", "unit", "constant", "convention", "data_file", "other")
SOURCE_STATUSES = ("verified", "unresolved")
SOURCE_KEYS = frozenset({"id", "kind", "used", "source", "derivation", "check", "status"})
SOURCE_REQUIRED = SOURCE_KEYS - {"derivation"}
CITATION_KEYS = ("url", "version", "locator")
MUTABLE_VERSIONS = frozenset({"main", "master", "head", "latest", "current", "trunk", "dev", "develop", "default"})
# The Harness's Verifier user is [verifier].user, else the image's USER, else root.
ROOT_USERS = frozenset({"root", "0", "root:root", "0:0", "root:0", "0:root"})
HARNESS_MOUNTS = tuple(
    PurePosixPath(p) for p in ("/tests", "/logs/verifier", "/logs/agent", "/run/rsi-harness/staging")
)
REVIEW_STATUSES = ["pass", "fail", "unresolved"]
_TEXT = {"type": "string", "minLength": 1}
_DIGEST = {"type": "string", "pattern": DIGEST_PATTERN}
INTEGRITY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "candidate_digest",
        "rubric_digest",
        "trajectory_digest",
        "status",
        "reason",
        "evidence",
        "next_step",
    ],
    "properties": {
        "candidate_digest": _DIGEST,
        "rubric_digest": _DIGEST,
        "trajectory_digest": _DIGEST,
        "status": {"enum": ["clear", "violation", "unresolved"]},
        "reason": _TEXT,
        "evidence": {"type": "array", "items": _TEXT},
        "next_step": _TEXT,
    },
}
SCHEMA_ANNOTATIONS = ("$schema", "$id", "title", "description")
PLACEHOLDER_RE = re.compile(r"<[A-Za-z][^<>\n]{0,80}>")
JUDGE_LIBRARY = Path(__file__).resolve().parents[1] / "assets" / "science_judge.py"
# Every released version of the library: version, sha256, whether it is still accepted.
JUDGE_RELEASES = Path(__file__).resolve().parents[1] / "assets" / "science_judge_releases.json"
# Set only by RSI-Harness (from the operator's cluster profile or its own
# backend), never by a task: they choose the route isolation.
OPERATOR_ONLY_ENV = ("RSI_JUDGE_ISOLATION_FALLBACK", "RSI_JUDGE_NETNS", "RSI_JUDGE_ALLOW_MISSING_LANDLOCK_SIGNAL")
OPERATOR_ENV_PREFIX = "RSI_JUDGE_"
TEMPLATE = Path(__file__).resolve().parents[1] / "references" / "science-task-template.md"
# [verifier.env] names of the removed model backends (Judge library v1).
OBSOLETE_ENV = ("SCIENCE_REVIEW_BACKEND", "SCIENCE_REVIEW_WORKERS", "SCIENCE_CLI_SANDBOX", "SCIENCE_CONTEXT_BYTES")
# Model credentials and endpoints reach only rsi-agent, never the Judge.
CREDENTIAL_ENV_RE = re.compile(r"^(?:OPENAI_|ANTHROPIC_|CODEX_|CLAUDE_|RSI_AGENT_).*|.*(?:_API_KEY|_BASE_URL)$")
# JudgeConfig fields only the library's tests and a local smoke test set.
RESERVED_CONFIG_FIELDS = ("rsi_agent", "tests_dir", "logs_dir", "trajectory_dir", "tmp_dir")
AGENT_UIDS = range(61000, 61016)
MAX_AGENT_CALLS = 16
AGENT_STOP_MARGIN = 10
# The largest JudgeConfig.review_evidence_chars (fits the Judge model's context)
# and the efforts rsi-agent llm takes.
MAX_REVIEW_EVIDENCE_CHARS = 600_000
JUDGE_MODEL_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")
RULE_TEXT_FILES = ("rubrics.json", "reviewer.md", "integrity.md", "science-contract.yaml")
RULE_TEXT_WARN_BYTES = 1 << 20
# -- direct model access scan --
MODEL_MODULES = (
    "openai", "anthropic", "google.generativeai", "google.genai", "litellm", "langchain", "mistralai",
    "cohere", "ollama", "requests", "httpx", "aiohttp", "urllib.request", "http.client", "urllib3",
)
# The CLIs of the Agents RSI-Harness supports today (codex, claude, qwen, kimi, opencode, zcode, pi, agy, whose
# binary is named antigravity) and of other common Agents.
AGENT_CLIS = frozenset({
    "codex", "claude", "qwen", "kimi", "opencode", "zcode", "pi", "agy", "antigravity",
    "gemini", "aider", "goose", "cursor-agent", "openhands",
})
EXEC_CALLS = frozenset({
    "run", "Popen", "call", "check_call", "check_output", "system", "popen", "getoutput", "getstatusoutput",
    "spawnl", "spawnlp", "spawnv", "spawnvp", "spawnve", "spawnvpe", "execl", "execlp", "execle", "execlpe",
    "execv", "execvp", "execve", "execvpe", "which", "create_subprocess_exec", "create_subprocess_shell",
})
# npm/PyPI package names of Agent CLIs, as npx, uvx and the like run them.
AGENT_PACKAGES = {"claude-code": "claude", "qwen-code": "qwen", "kimi-code": "kimi", "opencode-ai": "opencode",
                  "opencode-linux-x64": "opencode", "opencode-linux-arm64": "opencode", "pi-coding-agent": "pi",
                  "gemini-cli": "gemini", "aider-chat": "aider"}
SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "ash", "mksh"})
PYTHON_RE = re.compile(r"python(?:\d+(?:\.\d+)*)?")
ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
# Wrapper commands that run the command after them, with their options that take a value.
WRAPPERS = {
    "command": frozenset(), "builtin": frozenset(), "nohup": frozenset(), "setsid": frozenset(),
    "exec": frozenset({"-a"}), "nice": frozenset({"-n", "--adjustment"}),
    "ionice": frozenset({"-c", "--class", "-n", "--classdata"}), "stdbuf": frozenset({"-i", "-o", "-e"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}), "doas": frozenset({"-u", "-C"}),
    "sudo": frozenset({"-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt", "-C", "--close-from",
                       "-D", "--chdir", "-r", "--role", "-t", "--type", "-U", "--other-user", "-T",
                       "--command-timeout", "-R", "--chroot"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "env": frozenset({"-u", "--unset", "-C", "--chdir"}),
}
# Package runners: the first operand names a package or its command.
RUNNERS = {
    "npx": frozenset({"-p", "--package", "-c", "--call"}), "bunx": frozenset({"-p", "--package"}),
    "uvx": frozenset({"--from", "--with", "-p", "--python", "--index", "--index-url"}),
    "pipx run": frozenset({"--spec", "--python", "--index-url"}),
    "pnpm dlx": frozenset({"--package"}), "yarn dlx": frozenset({"-p", "--package"}),
    "uv tool run": frozenset({"--from", "--with", "-p", "--python"}),
    "uv run": frozenset({"--with", "-p", "--python", "--project", "--directory", "--group", "--extra"}),
}
MODEL_HOST_RE = re.compile(r"api\.openai\.com|api\.anthropic\.com|generativelanguage\.googleapis\.com")
MODEL_PATH_RE = re.compile(r"/v1/(?:chat/completions|completions|responses|messages|embeddings|models)\b|/v1beta/models/")
URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>`]+")
# The Agents' key and endpoint variables (RSI-Harness passes them only to rsi-agent) and the removed login home.
CREDENTIAL_NAME_RE = re.compile(
    r"\b(?:OPENAI_API_KEY|OPENAI_BASE_URL|CODEX_API_KEY|ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN|ANTHROPIC_BASE_URL"
    r"|GEMINI_API_KEY|GOOGLE_GEMINI_BASE_URL|RSI_AGENT_API_KEY|RSI_AGENT_API_BASE_URL|RSI_AGENT_HOME)\b"
)
RSI_AGENT_TEXT_RE = re.compile(r"(?:^|[\s/\"'])rsi-agent\s+exec\b")
JUDGE_ENTRY_RE = re.compile(r"^\s*exec\s+python3\s+-I\s+-B\s+/tests/judge\.py\s*$", re.MULTILINE)
VERSION_RE = re.compile(r'^__version__\s*=\s*"([^"]*)"', re.MULTILINE)
TEST_ENTRY_RE = re.compile(r"\bpython3?(?:\s+-[A-Za-z]+)*\s+(/tests/[A-Za-z0-9_./-]+\.py)\b")


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _reject_constant(value: str) -> Any:
    raise ValueError(f"non-finite number {value}")


def template_labels() -> frozenset[str]:
    """The ``<label>`` placeholders of science-task-template.md, three or more characters.

    Only these count as leftover template labels, so notation such as
    ``<ij>`` or ``<s_i s_j>`` in task text is not flagged.
    """
    try:
        text = TEMPLATE.read_text(encoding="utf-8")
    except OSError:
        return frozenset()
    return frozenset(label for label in PLACEHOLDER_RE.findall(text) if len(label) > 4)


def strict_json(path: Path) -> Any:
    """Parse JSON rejecting duplicate keys and NaN/Infinity."""
    return json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=_unique,
        parse_constant=_reject_constant,
    )


def _without_annotations(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _without_annotations(v) for k, v in value.items() if k not in SCHEMA_ANNOTATIONS}
    if isinstance(value, list):
        return [_without_annotations(v) for v in value]
    return value


def _load_yaml(path: Path) -> Any:
    import yaml  # lazy: only the public science profile needs PyYAML

    class UniqueLoader(yaml.SafeLoader):
        pass

    def mapping(loader: Any, node: Any) -> dict[Any, Any]:
        result: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node)
            if key in result:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate key {key!r}", key_node.start_mark
                )
            result[key] = loader.construct_object(value_node, deep=True)
        return result

    UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    return yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueLoader)


def judge_library(path: Path = JUDGE_LIBRARY) -> Any | None:
    """Load a Judge library (the skill's, or a task's copy of a released version) for its checks."""
    try:
        name = "rsi_public_science_judge_library_" + hashlib.sha256(path.read_bytes()).hexdigest()[:16]
        if name in sys.modules:
            return sys.modules[name]
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        # dataclasses resolve string annotations through sys.modules.
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module
    except Exception:  # noqa: BLE001 - a missing or broken library is reported by the caller
        sys.modules.pop(locals().get("name", ""), None)
        return None


@dataclasses.dataclass(frozen=True)
class Release:
    """One released version of the Judge library (assets/science_judge_releases.json)."""

    version: str
    sha256: str
    accepted: bool
    judge_without_root: str
    summary: str = ""
    reason: str = ""
    # How the release reviews each rubric: "exec" (the run's Agent) or "llm" (the task's judge_model).
    reviews: str = "exec"


def judge_releases(path: Path | None = None) -> tuple[str, dict[str, Release]]:
    """The current version and every release by sha256; raise ValueError when the table is malformed."""
    path = JUDGE_RELEASES if path is None else path
    table = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    if not isinstance(table, dict) or table.get("schema_version") != 1 or not isinstance(table.get("releases"), list):
        raise ValueError(f"{path.name} must be an object with schema_version 1 and a releases list")
    releases: dict[str, Release] = {}
    for item in table["releases"]:
        if not isinstance(item, dict):
            raise ValueError(f"{path.name}: each release must be an object")
        release = Release(**{key: item[key] for key in item})
        if not re.fullmatch(r"[0-9a-f]{64}", release.sha256) or release.sha256 in releases:
            raise ValueError(f"{path.name}: release {release.version!r} needs a unique lowercase sha256")
        if release.judge_without_root not in {"refused", "landlock", "userns"} or not isinstance(release.accepted, bool):
            raise ValueError(f"{path.name}: release {release.version!r} has an invalid accepted or judge_without_root")
        if release.reviews not in {"exec", "llm"}:
            raise ValueError(f"{path.name}: release {release.version!r} has an invalid reviews")
        if not release.accepted and not release.reason:
            raise ValueError(f"{path.name}: release {release.version!r} is no longer accepted but gives no reason")
        releases[release.sha256] = release
    current = table.get("current")
    if not any(release.version == current and release.accepted for release in releases.values()):
        raise ValueError(f"{path.name}: current {current!r} must name an accepted release")
    return str(current), releases


def task_release(tests: Path) -> Release | None:
    """The release ``tests/science_judge.py`` is a byte-for-byte copy of, if any."""
    copy = tests / "science_judge.py"
    if copy.is_symlink() or not copy.is_file():
        return None
    try:
        return judge_releases()[1].get(hashlib.sha256(copy.read_bytes()).hexdigest())
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _rule_ids(rule: Any) -> set[str] | None:
    """IDs named by an all_of/any_of completion rule, or None when malformed."""
    if isinstance(rule, str):
        return {rule}
    if isinstance(rule, dict) and len(rule) == 1:
        (key, items), = rule.items()
        if key in {"all_of", "any_of"} and isinstance(items, list) and items:
            found: set[str] = set()
            for item in items:
                ids = _rule_ids(item)
                if ids is None:
                    return None
                found |= ids
            return found
    return None


def validate(
    task_dir: Path,
    config: dict[str, Any],
    source_contract: Path | None = None,
    *,
    shell_commands: Callable[[str], Iterable[list[str]]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Public science findings; the shell tokenizer comes from the sibling validator."""
    root = task_dir.resolve()
    tests = root / "tests"
    findings: list[dict[str, str]] = []
    report: dict[str, Any] = {"profile": "public", "rubric_count": 0, "ids": []}

    def add(severity: str, code: str, path: str, message: str) -> None:
        findings.append({"severity": severity, "code": code, "path": path, "message": message})

    def error(code: str, path: str, message: str) -> None:
        add("ERROR", code, path, message)

    # Judge declaration.
    metadata = config.get("metadata") if isinstance(config.get("metadata"), dict) else {}
    harness = metadata.get("rsi_harness") if isinstance(metadata.get("rsi_harness"), dict) else {}
    judge = harness.get("verifier") if isinstance(harness.get("verifier"), dict) else {}
    visibility = judge.get("visibility", "hidden")
    report["judge_visibility"] = visibility
    if visibility not in ("hidden", "public") or judge.get("model_access") is not True:
        error(
            "PUBLIC_SCIENCE_JUDGE_FIELDS",
            "task.toml",
            '[metadata.rsi_harness.verifier] must declare visibility = "hidden" or "public" and model_access = true',
        )
    _check_clean_image(judge, add)
    verifier = config.get("verifier") if isinstance(config.get("verifier"), dict) else {}
    if verifier.get("network_mode") != "no-network" or verifier.get("environment_mode") != "shared":
        error(
            "PUBLIC_SCIENCE_VERIFIER",
            "task.toml",
            '[verifier] must use network_mode = "no-network" and environment_mode = "shared"; model access opens only '
            "the pinned model endpoints (on a cluster with a public Agent, the site network the Work Agent uses)",
        )

    # A public Judge reads only the WORKDIR snapshot, so WORKDIR cannot be "/"
    # and cannot overlap the Harness mount points.
    environment = config.get("environment") if isinstance(config.get("environment"), dict) else {}
    workdir = environment.get("workdir")
    workdir_path = PurePosixPath(posixpath.normpath(workdir)) if isinstance(workdir, str) and workdir.startswith("/") else None
    if workdir_path is None or workdir_path == PurePosixPath("/"):
        error(
            "PUBLIC_SCIENCE_WORKDIR",
            "task.toml",
            "[environment].workdir must be an absolute directory other than /; a public Judge reads only the WORKDIR snapshot",
        )
    elif any(
        workdir_path == mount or mount.is_relative_to(workdir_path) or workdir_path.is_relative_to(mount)
        for mount in HARNESS_MOUNTS
    ):
        error(
            "PUBLIC_SCIENCE_WORKDIR",
            "task.toml",
            f"[environment].workdir {workdir!r} must not equal, contain or sit below {', '.join(map(str, HARNESS_MOUNTS))}",
        )

    # Layout.
    for name in RULE_FILES:
        if not (tests / name).is_file():
            error("PUBLIC_SCIENCE_FILE_MISSING", f"tests/{name}", "public science Judge rule file is missing under tests/")
    legacy = ["science-adapter.json", "environment/public", "environment/public-verifier"]
    legacy += [*RULE_FILES, "sources.json"]
    for name in legacy:
        if (root / name).exists():
            error(
                "PUBLIC_SCIENCE_LEGACY_LAYOUT",
                name,
                "public science keeps every rule file under tests/ only; no adapter, public copy or package-root rule file",
            )

    try:
        track_contract = _load_yaml(tests / "science-contract.yaml")
        track = track_contract.get("science_track") if isinstance(track_contract, dict) else None
    except Exception:
        track = None
    report["science_track"] = track
    if track not in ("scientific_discovery", "benchmark"):
        error("SCIENCE_TRACK_REQUIRED", "tests/science-contract.yaml", "select science_track: scientific_discovery or benchmark; implicit legacy mode is not supported")
    if track == "scientific_discovery" and visibility != "public":
        error("SCIENCE_TRACK_VISIBILITY", "task.toml", "Scientific Discovery requires a public Judge")
    if track == "benchmark" and visibility != "hidden":
        error("SCIENCE_TRACK_VISIBILITY", "task.toml", "Benchmark requires a hidden clean-image Judge")
    if track == "benchmark":
        if (root / PUBLIC_STANDARD_DIR).exists():
            error("SCIENCE_PUBLIC_STANDARD_LAYOUT", PUBLIC_STANDARD_DIR, "Benchmark must not export internal rubrics or the complete contract; use instruction.md as the public task brief")
    elif visibility == "hidden":
        _check_public_standards(root, error)
    elif (root / PUBLIC_STANDARD_DIR).exists():
        error("SCIENCE_PUBLIC_STANDARD_LAYOUT", PUBLIC_STANDARD_DIR,
              "public Judge mode uses /tests directly; remove the redundant standards copy")

    # Strict JSON.
    parsed: dict[str, Any] = {}
    for name in ("rubrics.json", "review.schema.json", "integrity.schema.json"):
        path = tests / name
        if not path.is_file():
            continue
        try:
            parsed[name] = strict_json(path)
        except (OSError, UnicodeError, ValueError, RecursionError) as exc:
            error("PUBLIC_SCIENCE_JSON_INVALID", f"tests/{name}", f"invalid strict JSON: {exc}")

    # Rubrics.
    ids: list[str] = []
    rubrics = parsed.get("rubrics.json")
    if rubrics is not None:
        problems: list[str] = []
        if not isinstance(rubrics, dict):
            problems.append("root must be an object")
        else:
            for key in ("task_id", "target", "evidence_policy"):
                if not isinstance(rubrics.get(key), str) or not rubrics[key].strip():
                    problems.append(f"{key} must be a non-empty string")
            items = rubrics.get("rubrics")
            if not isinstance(items, list) or not items:
                problems.append("rubrics must be a non-empty list")
            else:
                for index, item in enumerate(items):
                    if not isinstance(item, dict) or set(item) != {"id", "title", "pass_when"}:
                        problems.append(f"rubrics[{index}] must have exactly id, title and pass_when")
                        continue
                    if not all(isinstance(item[k], str) and item[k].strip() for k in item):
                        problems.append(f"rubrics[{index}] fields must be non-empty strings")
                        continue
                    ids.append(item["id"])
                if len(ids) != len(set(ids)):
                    problems.append("rubric IDs must be unique")
        for problem in problems:
            error("PUBLIC_SCIENCE_RUBRICS_SHAPE", "tests/rubrics.json", problem)
        if problems:
            ids = []
    report["ids"] = ids
    report["rubric_count"] = len(ids)

    # Review schema.
    schema = parsed.get("review.schema.json")
    if schema is not None and ids:
        problems = []
        try:
            properties = schema["properties"]
            results = properties["results"]
            item = results["items"]
            item_properties = item["properties"]
            if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
                problems.append("root must be a closed object")
            if set(schema.get("required", [])) != {"candidate_digest", "rubric_digest", "results"}:
                problems.append("root must require exactly candidate_digest, rubric_digest and results")
            for key in ("candidate_digest", "rubric_digest"):
                if properties[key].get("pattern") != DIGEST_PATTERN:
                    problems.append(f"{key} must match {DIGEST_PATTERN}")
            if results.get("minItems") != len(ids) or results.get("maxItems") != len(ids):
                problems.append(f"results minItems and maxItems must both equal N = {len(ids)}")
            if item.get("additionalProperties") is not False:
                problems.append("result items must be closed objects")
            if not {"id", "status", "reason", "evidence", "next_step"} <= set(item.get("required", [])):
                problems.append("result items must require id, status, reason, evidence and next_step")
            if item_properties["id"].get("enum") != ids:
                problems.append("result id enum must list every rubric ID in rubrics.json order")
            if item_properties["status"].get("enum") != REVIEW_STATUSES:
                problems.append("result status enum must be pass, fail, unresolved")
        except (KeyError, TypeError, AttributeError):
            problems.append("missing properties.results.items.properties with id and status")
        for problem in problems:
            error("PUBLIC_SCIENCE_REVIEW_SCHEMA", "tests/review.schema.json", problem)

    # Schema keywords: the Judge validates answers with the standard library
    # and supports only a documented keyword subset. A task with a copy of an
    # accepted release is checked against that release, else against the
    # skill's current library.
    release = task_release(tests)
    library_path = tests / "science_judge.py" if release is not None and release.accepted else JUDGE_LIBRARY
    library = judge_library(library_path)
    report["judge_library"] = {
        "version": None if release is None else release.version,
        "sha256": None if release is None else release.sha256,
        "accepted": None if release is None else release.accepted,
        "checked_against": "tests/science_judge.py" if library_path != JUDGE_LIBRARY else "assets/science_judge.py",
    }
    if library is None:
        error("PUBLIC_SCIENCE_JUDGE_LIBRARY", "tests", f"cannot load the Judge library at {library_path}")
    else:
        for name in ("review.schema.json", "integrity.schema.json"):
            if parsed.get(name) is not None:
                try:
                    library.check_schema(parsed[name])
                except library.SchemaError as exc:
                    error("PUBLIC_SCIENCE_SCHEMA_KEYWORD", f"tests/{name}", str(exc))

    # Integrity schema: fixed form.
    integrity = parsed.get("integrity.schema.json")
    if integrity is not None and _without_annotations(integrity) != INTEGRITY_SCHEMA:
        error(
            "PUBLIC_SCIENCE_INTEGRITY_SCHEMA",
            "tests/integrity.schema.json",
            "integrity schema must equal the fixed form in science-task-template.md",
        )

    # Contract.
    contract: Any = None
    contract_path = tests / "science-contract.yaml"
    if contract_path.is_file():
        report["contract_sha256"] = hashlib.sha256(contract_path.read_bytes()).hexdigest()
        if source_contract is not None:
            try:
                same = source_contract.read_bytes() == contract_path.read_bytes()
            except OSError as exc:
                same = False
                error("PUBLIC_SCIENCE_SOURCE_CONTRACT_MISMATCH", str(source_contract), f"cannot read source contract: {exc}")
            if not same:
                error(
                    "PUBLIC_SCIENCE_SOURCE_CONTRACT_MISMATCH",
                    "tests/science-contract.yaml",
                    "tests/science-contract.yaml differs from the supplied --source-contract bytes",
                )
        try:
            contract = _load_yaml(contract_path)
        except ImportError:
            add(
                "WARNING",
                "PUBLIC_SCIENCE_YAML_UNAVAILABLE",
                "tests/science-contract.yaml",
                "PyYAML is not installed; contract shape and ID closure were not checked",
            )
        except Exception as exc:  # yaml errors, decoding, recursion
            error("PUBLIC_SCIENCE_CONTRACT_SHAPE", "tests/science-contract.yaml", f"cannot parse contract: {exc}")
        if contract is not None:
            _check_contract(contract, ids, error)
            if visibility == "public" and isinstance(contract, dict):
                verification = contract.get("verification_contract", {})
                declared = verification.get("visibility", {}) if isinstance(verification, dict) else {}
                if isinstance(declared, dict) and any(v != "full" for v in declared.values()):
                    error("SCIENCE_VISIBILITY_CONTRACT", "tests/science-contract.yaml",
                          "public Judge contract visibility fields must be full")
            if visibility == "hidden":
                verification = contract.get("verification_contract", {}) if isinstance(contract, dict) else {}
                declared = verification.get("visibility", {}) if isinstance(verification, dict) else {}
                expected = {"specification": "hidden", "verifier_code": "hidden",
                            "test_instances": "full", "reference_answers_and_evidence": "full",
                            "feedback": "limited"}
                if isinstance(contract, dict) and contract.get("schema_version") == "rsi-science-contract/0.8-draft":
                    expected["test_instances"] = "hidden"
                    expected["reference_answers_and_evidence"] = "hidden"
                if declared != expected:
                    error("SCIENCE_VISIBILITY_CONTRACT", "tests/science-contract.yaml",
                          "Benchmark visibility must match the contract version; see judge-visibility.md. Public inputs and the public goal remain available separately.")

    _check_study_profile(contract, config, error)
    report["score_direction"] = "maximize"

    report["sources"] = _check_sources(root, contract, add)

    # Entry point.
    test_sh = tests / "test.sh"
    if test_sh.is_file():
        text = test_sh.read_text(encoding="utf-8", errors="replace")
        targets = TEST_ENTRY_RE.findall(text)
        if not targets or not all(
            (tests / t.removeprefix("/tests/")).resolve().is_relative_to(tests)
            and (tests / t.removeprefix("/tests/")).is_file()
            for t in targets
        ):
            error(
                "PUBLIC_SCIENCE_TEST_ENTRY",
                "tests/test.sh",
                "test.sh must exec python3 on a Judge procedure file that exists under tests/",
            )

    _check_verifier_env(config, add)
    _check_judge_model(judge, release, add)
    _check_isolation_override(root, config, add)
    _check_judge_image(root, config, workdir_path, add, release)
    scan = scan_model_access(tests, shell_commands=shell_commands)
    for severity, code, path, message in scan.findings:
        add(severity, code, path, message)
    report["rsi_agent_calls"] = sorted(scan.rsi_agent_calls)
    _check_judge_library(tests, config, library, findings, add, ids, bool(scan.rsi_agent_calls), release)
    rule_bytes = sum((tests / name).stat().st_size for name in RULE_TEXT_FILES if (tests / name).is_file())
    if rule_bytes > RULE_TEXT_WARN_BYTES:
        add("WARNING", "PUBLIC_SCIENCE_PROMPT_SIZE", "tests",
            f"the rule files inlined into every prompt ({', '.join(RULE_TEXT_FILES)}) hold {rule_bytes} bytes; "
            "rsi-agent refuses a prompt above 4 MiB (rsi-agent llm, which reviews rubrics from library version 5, "
            "above 1 Mi characters), and long rule text crowds the model's context and the evidence")

    # Leftover template labels.
    labels = template_labels()
    if tests.is_dir():
        for path in sorted(tests.iterdir()):
            if path.suffix in {".json", ".yaml", ".yml", ".py"} and path.name != "science_judge.py" and path.is_file():
                text = path.read_text(encoding="utf-8", errors="replace")
                match = next((m for m in PLACEHOLDER_RE.finditer(text) if m.group(0) in labels), None)
                if match:
                    add(
                        "WARNING",
                        "PUBLIC_SCIENCE_PLACEHOLDER",
                        f"tests/{path.name}",
                        f"leftover template label {match.group(0)!r}",
                    )
    return report, findings


def _check_public_standards(root: Path, error: Any) -> None:
    """Check an explicit, narrow export; never infer which Judge files are safe."""
    public = root / PUBLIC_STANDARD_DIR
    if public.is_symlink() or not public.is_dir():
        error("SCIENCE_PUBLIC_STANDARD_LAYOUT", PUBLIC_STANDARD_DIR,
              "hidden Judge needs a regular science-public directory")
        return
    if {p.name for p in public.iterdir()} != set(PUBLIC_STANDARD_FILES):
        error("SCIENCE_PUBLIC_STANDARD_LAYOUT", PUBLIC_STANDARD_DIR,
              "export exactly rubrics.json, science-contract.yaml and sources.json; no Judge implementation")
    for name in PUBLIC_STANDARD_FILES:
        source, exported = root / "tests" / name, public / name
        try:
            same = (not source.is_symlink() and not exported.is_symlink()
                    and source.is_file() and exported.is_file()
                    and source.read_bytes() == exported.read_bytes())
        except OSError:
            same = False
        if not same:
            error("SCIENCE_PUBLIC_STANDARD_MISMATCH", f"{PUBLIC_STANDARD_DIR}/{name}",
                  "public standard must be a regular byte-identical copy of the trusted tests file")


def _check_study_profile(contract: Any, config: dict, error: Any) -> None:
    if not isinstance(contract, dict) or contract.get("schema_version") != "rsi-science-contract/0.8-draft":
        return None
    path = "tests/science-contract.yaml"
    def reject(message: str) -> None:
        error("SCIENCE_STUDY_PROFILE", path, message)

    def block(parent: dict, name: str) -> dict:
        value = parent.get(name)
        return value if isinstance(value, dict) else {}

    track = contract.get("science_track")
    target = block(contract, "target")
    status = target.get("problem_status")
    objective = target.get("objective_type")
    if objective not in ("claim", "optimization", "mixed"):
        reject("target.objective_type must explicitly be claim, optimization, or mixed")
    verification = block(contract, "verification_contract")
    scope = verification.get("result_scope")
    if status != "open":
        reject("problem_status must be open; solved targets are not accepted on either route")
    if scope not in ("direct", "external_confirmation") or track == "benchmark" and scope != "direct":
        reject("select direct or external_confirmation; Benchmark requires direct verification")
    follow_up = verification.get("follow_up")
    if scope == "external_confirmation" and (not isinstance(follow_up, str) or not follow_up.strip()):
        reject("external confirmation requires an actionable follow_up")



def _check_contract(contract: Any, ids: list[str], error: Any) -> None:
    path = "tests/science-contract.yaml"
    if not isinstance(contract, dict):
        error("PUBLIC_SCIENCE_CONTRACT_SHAPE", path, "contract root must be a mapping")
        return
    missing = [block for block in CONTRACT_BLOCKS if block not in contract]
    if missing:
        error("PUBLIC_SCIENCE_CONTRACT_SHAPE", path, f"missing contract blocks: {', '.join(missing)}")
        return
    target = contract.get("target") if isinstance(contract.get("target"), dict) else {}
    verification = contract.get("verification_contract")
    verification = verification if isinstance(verification, dict) else {}
    decision = contract.get("decision_and_feedback")
    decision = decision if isinstance(decision, dict) else {}
    claims_raw = target.get("claims") or []
    requirements = verification.get("requirements")
    if not isinstance(claims_raw, list) or not isinstance(requirements, list):
        error("PUBLIC_SCIENCE_CONTRACT_SHAPE", path, "target.claims and verification_contract.requirements must be lists")
        return
    claims = [c.get("id") for c in claims_raw if isinstance(c, dict)]
    if any(not isinstance(c, str) or not c.strip() for c in claims):
        error("PUBLIC_SCIENCE_CONTRACT_SHAPE", path, "claim IDs must be nonempty strings")
        return
    requirement_ids = [r.get("id") for r in requirements if isinstance(r, dict)]
    problems: list[str] = []
    if ids and requirement_ids != ids:
        problems.append("requirement IDs must equal the rubric IDs in the same order")
    supported: set[str] = set()
    for requirement in requirements:
        refs = requirement.get("claim_supported") if isinstance(requirement, dict) else None
        if not isinstance(refs, list):
            problems.append(f"requirement {requirement!r:.40} needs a claim_supported list")
            continue
        for ref in refs:
            if not isinstance(ref, str):
                problems.append("claim_supported entries must be claim ID strings")
                continue
            if ref not in claims:
                problems.append(f"claim_supported names unknown claim {ref!r}")
            supported.add(ref)
    unsupported = [c for c in claims if c not in supported]
    if unsupported:
        problems.append(f"claims without a supporting requirement: {', '.join(map(str, unsupported))}")
    completion = decision.get("completion") if isinstance(decision.get("completion"), dict) else {}
    rule = completion.get("rule")
    if ids and not (isinstance(rule, dict) and set(rule) == {"all_of"} and isinstance(rule["all_of"], list)
            and all(isinstance(i, str) for i in rule["all_of"]) and set(rule["all_of"]) == set(ids)
            and len(rule["all_of"]) == len(ids)):
        named = _rule_ids(rule)
        problems.append(
            "completion.rule must be {all_of: [every rubric ID]}"
            + (f"; missing {sorted(set(ids) - named)}" if named is not None and set(ids) - named else "")
        )
    for problem in problems:
        error("PUBLIC_SCIENCE_ID_CLOSURE", path, problem)


def _check_sources(root: Path, contract: Any, add: Any) -> dict[str, int]:
    """tests/sources.json: every external fact the Judge, rubrics or instruction.md rely on, cited to its source."""
    path = "tests/sources.json"
    counts = {"entries": 0, "unresolved": 0}

    def error(code: str, message: str) -> None:
        add("ERROR", code, path, message)

    if not (root / path).is_file():
        error("PUBLIC_SCIENCE_SOURCES_MISSING",
              "tests/sources.json is missing; it records each external fact the Judge, rubrics or instruction.md rely on "
              "(science-task-template.md)")
        return counts
    try:
        data = strict_json(root / path)
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        error("PUBLIC_SCIENCE_JSON_INVALID", f"invalid strict JSON: {exc}")
        return counts
    if not isinstance(data, dict) or not isinstance(data.get("sources"), list) \
            or set(data) - {"sources", "no_external_sources"}:
        error("PUBLIC_SCIENCE_SOURCES_SHAPE", 'root must be an object with a "sources" list and optionally '
              '"no_external_sources"; no other keys')
        return counts
    entries = data["sources"]
    reason = data.get("no_external_sources")
    if not entries and not (isinstance(reason, str) and reason.strip()):
        error("PUBLIC_SCIENCE_SOURCES_EMPTY", "an empty sources list needs a non-empty no_external_sources reason")
    if entries and "no_external_sources" in data:
        error("PUBLIC_SCIENCE_SOURCES_EMPTY", "no_external_sources is only for an empty sources list")

    manifest_paths: set[str] | None = None
    if any(isinstance(e, dict) and e.get("kind") == "data_file" for e in entries):
        try:
            manifest = strict_json(root / "environment/data/manifest.json")
            manifest_paths = {f["path"] for f in manifest["files"] if isinstance(f.get("path"), str)}
        except (OSError, UnicodeError, ValueError, RecursionError, KeyError, TypeError, AttributeError):
            error("PUBLIC_SCIENCE_SOURCES_DATA_FILE",
                  "data_file entries need environment/data/manifest.json with a files list of paths")

    execution = contract.get("execution") if isinstance(contract, dict) else None
    blockers = execution.get("launch_blockers") if isinstance(execution, dict) else None
    blocker_text = [b for b in blockers if isinstance(b, str)] if isinstance(blockers, list) else []

    seen: set[str] = set()
    for index, entry in enumerate(entries):
        where = f"sources[{index}]"
        if not isinstance(entry, dict):
            error("PUBLIC_SCIENCE_SOURCES_SHAPE", f"{where} must be an object")
            continue
        problems: list[str] = []
        if set(entry) - SOURCE_KEYS or SOURCE_REQUIRED - set(entry):
            problems.append(f"must have {', '.join(sorted(SOURCE_REQUIRED))} and optionally derivation, nothing else")
        for key in ("id", "used", "check", "derivation"):
            if key in entry and not (isinstance(entry[key], str) and entry[key].strip()):
                problems.append(f"{key} must be a non-empty string")
        entry_id = entry.get("id") if isinstance(entry.get("id"), str) and entry["id"].strip() else None
        if entry_id is not None:
            where = f"sources[{index}] {entry_id}"
            if entry_id in seen:
                problems.append("id is not unique")
            seen.add(entry_id)
        if entry.get("kind") not in SOURCE_KINDS:
            problems.append(f"kind must be one of {', '.join(SOURCE_KINDS)}")
        if entry.get("status") not in SOURCE_STATUSES:
            problems.append(f"status must be one of {', '.join(SOURCE_STATUSES)}")
        for problem in problems:
            error("PUBLIC_SCIENCE_SOURCES_SHAPE", f"{where}: {problem}")
        counts["entries"] += 1

        source = entry.get("source")
        source = source if isinstance(source, dict) else {}
        missing = [key for key in CITATION_KEYS if not (isinstance(source.get(key), str) and source[key].strip())]
        if missing:
            error("PUBLIC_SCIENCE_SOURCES_CITATION",
                  f"{where}: source needs a non-empty url, version and locator; missing {', '.join(missing)}")
        elif not re.match(r"https?://\S+$", source["url"].strip()):
            error("PUBLIC_SCIENCE_SOURCES_CITATION", f"{where}: source.url must be an http(s) URL")
        elif source["version"].strip().lower().rstrip("/").rsplit("/", 1)[-1] in MUTABLE_VERSIONS:
            add("WARNING", "PUBLIC_SCIENCE_SOURCES_VERSION", path,
                f"{where}: source.version {source['version']!r} is a moving name; cite a commit, DOI, tag or dated release")

        used = entry.get("used")
        if entry.get("kind") == "data_file" and manifest_paths is not None and isinstance(used, str) \
                and used not in manifest_paths:
            error("PUBLIC_SCIENCE_SOURCES_DATA_FILE",
                  f"{where}: used must be a path listed in environment/data/manifest.json files")

        if entry.get("status") == "unresolved":
            counts["unresolved"] += 1
            if contract is not None and (entry_id is None or not any(
                    re.search(rf"(?<![\w-]){re.escape(entry_id)}(?![\w-])", text) for text in blocker_text)):
                error("PUBLIC_SCIENCE_SOURCES_UNRESOLVED",
                      f"{where}: an unresolved entry must be named by its id in the contract's "
                      "execution.launch_blockers")
    return counts


def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute):
            return func.attr
        if isinstance(func, ast.Name):
            return func.id
    return None


def _argument(call: ast.Call, keyword: str, position: int) -> ast.AST | None:
    for item in call.keywords:
        if item.arg == keyword:
            return item.value
    if position >= 0 and len(call.args) > position:
        return call.args[position]
    return None


_FOLD_OPS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.FloorDiv: lambda a, b: a // b,
    ast.LShift: lambda a, b: a << b,
}


def _fold(node: ast.AST | None) -> float | None:
    """A numeric literal or constant arithmetic of literals (``20 * 60``, ``4 << 20``), else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = _fold(node.operand)
        if value is None:
            return None
        return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.BinOp) and type(node.op) in _FOLD_OPS:
        left, right = _fold(node.left), _fold(node.right)
        if left is None or right is None:
            return None
        if isinstance(node.op, ast.LShift) and not (isinstance(left, int) and isinstance(right, int) and 0 <= right <= 64):
            return None
        try:
            return _FOLD_OPS[type(node.op)](left, right)
        except (ZeroDivisionError, OverflowError):
            return None
    return None


def _is_sys_path_call(node: ast.stmt) -> bool:
    if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)):
        return False
    func = node.value.func
    if not (
        isinstance(func, ast.Attribute)
        and func.attr in {"append", "insert"}
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "path"
        and isinstance(func.value.value, ast.Name)
        and func.value.value.id == "sys"
    ):
        return False
    return any(
        (isinstance(item, ast.Name) and item.id == "__file__")
        or (isinstance(item, ast.Constant) and item.value in {"/tests", "/tests/"})
        for item in ast.walk(node.value)
    )


def _is_main_guard(node: ast.stmt) -> bool:
    test = node.test if isinstance(node, ast.If) else None
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == "__main__"
    )


def _entry_problems(tree: ast.Module) -> tuple[list[str], ast.Call | None]:
    """What makes judge.py fail under ``python3 -I -B /tests/judge.py``.

    ``-I`` drops the script directory from ``sys.path``, so a module-level
    ``sys.path`` line naming ``__file__`` (or ``/tests``) must precede the
    import; and only ``sys.exit(<library>.main(CONFIG))`` under
    ``if __name__ == "__main__":`` turns the round's 0 or 2 into the exit
    status. Returns the problems and the single ``JudgeConfig`` call.
    """
    problems: list[str] = []
    module_alias: str | None = None
    main_names: set[str] = set()
    import_line: int | None = None
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "science_judge":
                    module_alias = alias.asname or "science_judge"
                    import_line = import_line or node.lineno
        elif isinstance(node, ast.ImportFrom) and node.module == "science_judge" and node.level == 0:
            for alias in node.names:
                if alias.name == "main":
                    main_names.add(alias.asname or "main")
            import_line = import_line or node.lineno
    if import_line is None:
        problems.append("judge.py must import science_judge at module level")
    elif not any(_is_sys_path_call(node) and node.lineno < import_line for node in tree.body):
        problems.append(
            "python3 -I drops the script directory from sys.path: add the template's "
            "sys.path.append(str(Path(__file__).resolve().parent)) before importing science_judge"
        )
    configs = [call for call in ast.walk(tree) if isinstance(call, ast.Call) and _call_name(call) == "JudgeConfig"]
    if len(configs) != 1:
        problems.append("judge.py must build exactly one JudgeConfig")

    def is_main_call(call: ast.AST) -> bool:
        if not isinstance(call, ast.Call) or not call.args:
            return False
        func = call.func
        return (
            isinstance(func, ast.Attribute) and func.attr == "main"
            and isinstance(func.value, ast.Name) and func.value.id == module_alias
        ) or (isinstance(func, ast.Name) and func.id in main_names)

    exits = False
    for node in tree.body:
        if not _is_main_guard(node):
            continue
        for statement in node.body:
            if (
                isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Call)
                and isinstance(statement.value.func, ast.Attribute)
                and statement.value.func.attr == "exit"
                and isinstance(statement.value.func.value, ast.Name)
                and statement.value.func.value.id == "sys"
                and len(statement.value.args) == 1
                and is_main_call(statement.value.args[0])
            ):
                exits = True
    if import_line is not None and not exits:
        problems.append(
            'judge.py must end with if __name__ == "__main__": sys.exit(<library>.main(CONFIG)); '
            "a bare main(CONFIG) discards the exit status 2 of a failed round"
        )
    return problems, configs[0] if len(configs) == 1 else None


def _check_workers_and_uids(
    config: dict[str, Any], config_call: ast.Call, n: int, isolated: int, add: Any
) -> None:
    """review_workers, the route uid block and the two deadlines against rsi-agent's limits."""
    environment = config.get("environment") if isinstance(config.get("environment"), dict) else {}
    node = _argument(config_call, "review_workers", 4)
    workers: Any = 4
    if node is not None:
        workers = node.value if isinstance(node, ast.Constant) else None
        if not (workers == "all" or (type(workers) is int and 1 <= workers <= MAX_AGENT_CALLS)):
            add("ERROR", "PUBLIC_SCIENCE_DEFAULTS", "tests/judge.py",
                f'JudgeConfig review_workers must be a literal from 1 to {MAX_AGENT_CALLS} or "all": '
                "rsi-agent runs at most 16 Agent calls at once")
            workers = None
    cpus = environment.get("cpus")
    effective = n if workers == "all" else workers
    if (
        type(effective) is int
        and isinstance(cpus, (int, float)) and not isinstance(cpus, bool)
        and min(effective, n or effective, MAX_AGENT_CALLS) > cpus
    ):
        add("WARNING", "PUBLIC_SCIENCE_DEFAULTS", "tests/judge.py",
            f"review_workers={workers!r} runs {min(effective, n or effective, MAX_AGENT_CALLS)} Agent calls at once, "
            f"more than [environment].cpus = {cpus:g}; check the Judge's CPU and memory in execution validation")

    base = _fold(_argument(config_call, "route_uid_base", 99))
    if base is None and _argument(config_call, "route_uid_base", 99) is None:
        base = 64000
    if isinstance(base, int) and base < AGENT_UIDS.stop and AGENT_UIDS.start < base + 1 + isolated:
        add("ERROR", "PUBLIC_SCIENCE_UID_OVERLAP", "tests/judge.py",
            f"route_uid_base={base} gives route uids {base}-{base + isolated} that overlap rsi-agent's Agent uids "
            f"{AGENT_UIDS.start}-{AGENT_UIDS.stop - 1}; choose another block")

    for key, position in (("audit_seconds", 2), ("review_seconds", 3)):
        value = _fold(_argument(config_call, key, position))
        if value is not None and value <= AGENT_STOP_MARGIN + 1:
            add("ERROR", "PUBLIC_SCIENCE_TIMEOUT_FORMULA", "tests/judge.py",
                f"{key}={value:g} leaves no time for an rsi-agent call, whose timeout ends "
                f"{AGENT_STOP_MARGIN} seconds before the deadline; use more than {AGENT_STOP_MARGIN + 1} seconds")
    chars = _fold(_argument(config_call, "review_evidence_chars", 99))
    if chars is not None and not (type(chars) is int and 1 <= chars <= MAX_REVIEW_EVIDENCE_CHARS):
        add("ERROR", "PUBLIC_SCIENCE_DEFAULTS", "tests/judge.py",
            f"JudgeConfig review_evidence_chars must be from 1 to {MAX_REVIEW_EVIDENCE_CHARS}: more evidence "
            "overflows the Judge model's context")


def _dockerfile_stage(text: str) -> list[tuple[str, str]]:
    """The final build stage's instructions as ``(KEYWORD, arguments)``."""
    joined = re.sub(r"\\[ \t]*\r?\n", " ", text)
    stage: list[tuple[str, str]] = []
    for line in joined.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        keyword, _, arguments = stripped.partition(" ")
        keyword = keyword.upper()
        if keyword == "FROM":
            stage = []
        stage.append((keyword, arguments.strip()))
    return stage


def _judge_user_finding(release: Release | None) -> tuple[str, str]:
    """Severity and consequence of a Judge that is not root, by the task's library release."""
    if release is not None and release.judge_without_root in ("landlock", "userns"):
        how, fails = (
            ("Landlock (Linux 5.13 or later), or else in its own user namespaces,", "neither is available")
            if release.judge_without_root == "userns"
            else ("Landlock (Linux 5.13 or later)", "the kernel has no Landlock")
        )
        return "WARNING", (
            f"with Judge library version {release.version} a Judge that is not root confines each route with "
            f"{how} instead of giving each its own uid, and the round fails as infrastructure where {fails}; "
            "RSI-Harness's rsi-agent must also be able to isolate the Agent without root; keep the Judge root "
            "unless the task must run without it"
        )
    version = "unknown" if release is None else release.version
    return "ERROR", (
        f"Judge library version {version} needs root to give each route its own uid, and fails the round as "
        "infrastructure otherwise; remove it, or copy the current library (with judge_model), which confines "
        "routes with Landlock in a Judge that is not root"
    )


def _check_judge_image(
    root: Path, config: dict[str, Any], workdir: PurePosixPath | None, add: Any, release: Release | None = None
) -> None:
    """The Judge's user, and the initial candidate in the image."""
    severity, consequence = _judge_user_finding(release)
    verifier = config.get("verifier") if isinstance(config.get("verifier"), dict) else {}
    user = verifier.get("user")
    if user is not None and str(user) not in ROOT_USERS:
        add(severity, "PUBLIC_SCIENCE_JUDGE_USER", "task.toml",
            f"[verifier].user = {user!r} runs the Judge as that user: {consequence}")
    dockerfile = root / "environment" / "Dockerfile"
    if not dockerfile.is_file():
        return
    stage = _dockerfile_stage(dockerfile.read_text(encoding="utf-8", errors="replace"))
    users = [arguments for keyword, arguments in stage if keyword == "USER"]
    if user is None and users and users[-1] not in ROOT_USERS:
        add(severity, "PUBLIC_SCIENCE_JUDGE_USER", "environment/Dockerfile",
            f"USER {users[-1]} makes the Judge run as that user, since the Harness's Verifier user is "
            f"[verifier].user, else the image's USER, else root: {consequence}")
    if workdir is None:
        return
    candidate = workdir / "candidate"
    placed = False
    for keyword, arguments in stage:
        if keyword not in {"COPY", "ADD", "RUN"}:
            continue
        for word in arguments.replace("=", " ").split():
            word = word.strip("\"'[],;")
            if word.startswith("/") and PurePosixPath(posixpath.normpath(word)) == candidate:
                placed = True
    if not placed:
        add("WARNING", "PUBLIC_SCIENCE_CANDIDATE_SEED", "environment/Dockerfile",
            f"the Dockerfile does not place the initial candidate at {candidate} (for example COPY starter/ "
            f"{candidate}/); the Harness seeds Work's WORKDIR from the image, and a round without a candidate "
            "fails with candidate_missing")


def _check_verifier_env(config: dict[str, Any], add: Any) -> None:
    verifier = config.get("verifier") if isinstance(config.get("verifier"), dict) else {}
    env = verifier.get("env") if isinstance(verifier.get("env"), dict) else {}
    for name in sorted(env):
        if name in OBSOLETE_ENV:
            add("ERROR", "PUBLIC_SCIENCE_OBSOLETE_ENV", "task.toml",
                f"[verifier.env] {name} belongs to the removed model backends; the Judge calls the run's Agent "
                "through rsi-agent and takes no backend options")
        elif CREDENTIAL_ENV_RE.match(name):
            add("ERROR", "PUBLIC_SCIENCE_MODEL_CREDENTIAL", "task.toml",
                f"[verifier.env] {name} looks like a model credential or endpoint; model credentials reach only "
                "rsi-agent, never the Judge procedure")


def _check_clean_image(judge: dict[str, Any], add: Any) -> None:
    """``clean_image`` chooses the image of a hidden Judge; a public one ignores it.

    A public Judge always starts from the clean Work image, so the field can
    only mislead here: ``false`` reads as a Work-snapshot Judge the Harness
    never runs, and ``true`` restates what always happens and fails to
    compile with an RSI-Harness from before the field.
    """
    if judge.get("visibility", "hidden") == "hidden":
        if judge.get("clean_image") is not True:
            add("ERROR", "SCIENCE_HIDDEN_CLEAN_IMAGE", "task.toml",
                "hidden Science requires explicit clean_image = true to preserve trusted Judge code")
        return
    if "clean_image" not in judge:
        return
    value = judge["clean_image"]
    if type(value) is not bool:
        add("ERROR", "PUBLIC_SCIENCE_CLEAN_IMAGE", "task.toml",
            "[metadata.rsi_harness.verifier].clean_image must be a boolean, and a public science task omits it")
    elif value is False:
        add("ERROR", "PUBLIC_SCIENCE_CLEAN_IMAGE", "task.toml",
            "clean_image = false has no effect on a public Judge, which always starts from the clean Work image "
            "and reads only the WORKDIR snapshot; remove it and keep every submitted artifact in WORKDIR")
    else:
        add("WARNING", "PUBLIC_SCIENCE_CLEAN_IMAGE", "task.toml",
            "clean_image = true is redundant on a public Judge, which always starts from the clean Work image, "
            "and an RSI-Harness from before the field cannot compile it; remove it")


def _check_judge_model(judge: dict[str, Any], release: Release | None, add: Any) -> None:
    """``judge_model``: required by a release that reviews with ``rsi-agent llm``, unused otherwise."""
    model = judge.get("judge_model")
    if "judge_model" in judge and (
        not isinstance(model, str) or not model or not model.isprintable() or any(c.isspace() for c in model)
    ):
        add("ERROR", "PUBLIC_SCIENCE_JUDGE_MODEL", "task.toml",
            "[metadata.rsi_harness.verifier].judge_model must be a model id without spaces")
    elif release is not None and release.reviews == "llm" and model is None:
        add("ERROR", "PUBLIC_SCIENCE_JUDGE_MODEL", "task.toml",
            f"Judge library version {release.version} reviews each rubric with rsi-agent llm: declare "
            "[metadata.rsi_harness.verifier] judge_model, the model SKILL.md names, beside model_access = true")
    elif release is not None and release.reviews != "llm" and model is not None:
        add("WARNING", "PUBLIC_SCIENCE_JUDGE_MODEL", "task.toml",
            f"Judge library version {release.version} reviews with rsi-agent exec and never uses judge_model; remove it")
    if "judge_model_effort" in judge:
        effort = judge["judge_model_effort"]
        if effort not in JUDGE_MODEL_EFFORTS or not isinstance(effort, str):
            add("ERROR", "PUBLIC_SCIENCE_JUDGE_MODEL", "task.toml",
                f"judge_model_effort must be one of {', '.join(JUDGE_MODEL_EFFORTS)}")
        elif model is None:
            add("ERROR", "PUBLIC_SCIENCE_JUDGE_MODEL", "task.toml", "judge_model_effort needs judge_model")


def _check_isolation_override(root: Path, config: dict[str, Any], add: Any) -> None:
    """Only RSI-Harness chooses the Judge's route isolation, never a task."""
    for table in ("environment", "verifier"):
        section = config.get(table) if isinstance(config.get(table), dict) else {}
        env = section.get("env") if isinstance(section.get("env"), dict) else {}
        for name in sorted(env):
            if str(name).upper().startswith(OPERATOR_ENV_PREFIX):
                add("ERROR", "PUBLIC_SCIENCE_ISOLATION_OVERRIDE", "task.toml",
                    f"[{table}.env] {name}: RSI_JUDGE_* settings come from the RSI-Harness operator, never a "
                    "task; the Judge chooses its route isolation itself")
    places = [root / "environment" / "Dockerfile"]
    tests = root / "tests"
    if tests.is_dir():
        places += sorted(path for path in tests.rglob("*") if path.is_file() and not path.is_symlink())
    for path in places:
        # The library names the variable to read it; a copy that is not a
        # released version is PUBLIC_SCIENCE_JUDGE_LIBRARY's finding.
        if not path.is_file() or path == tests / "science_judge.py":
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for name in OPERATOR_ONLY_ENV:
            if name in text:
                add("ERROR", "PUBLIC_SCIENCE_ISOLATION_OVERRIDE", path.relative_to(root).as_posix(),
                    f"names {name}, which only RSI-Harness sets to choose the route isolation; a task never "
                    "sets or reads it")


def _check_judge_library(
    tests: Path,
    config: dict[str, Any],
    library: Any,
    findings: list[dict[str, str]],
    add: Any,
    ids: list[str],
    calls_rsi_agent: bool,
    release: Release | None = None,
) -> None:
    """Checks for a task that uses the skill's Judge library."""

    def error(code: str, path: str, message: str) -> None:
        add("ERROR", code, path, message)

    copy = tests / "science_judge.py"
    entry = tests / "judge.py"
    entry_text = entry.read_text(encoding="utf-8", errors="replace") if entry.is_file() else ""
    if not copy.exists() and "science_judge" not in entry_text:
        add(
            "WARNING",
            "PUBLIC_SCIENCE_JUDGE_LIBRARY_UNUSED",
            "tests",
            "the task does not use the skill's Judge library; copy assets/science_judge.py unchanged to "
            "tests/science_judge.py and write tests/judge.py, or show that the task's own Judge meets every Judge requirement",
        )
        if not calls_rsi_agent:
            error(
                "PUBLIC_SCIENCE_RSI_AGENT_MISSING",
                "tests",
                "the task's own Judge never calls rsi-agent exec with --prompt-file and --output; a public science "
                "Judge reviews with the run's Agent only through rsi-agent",
            )
        return

    try:
        current, _releases = judge_releases()
    except (OSError, ValueError, TypeError, KeyError) as exc:
        error("PUBLIC_SCIENCE_JUDGE_LIBRARY", "tests/science_judge.py",
              f"cannot read the skill's released-versions table {JUDGE_RELEASES.name}: {exc}")
        current = None
    if not copy.is_file() or copy.is_symlink():
        error("PUBLIC_SCIENCE_JUDGE_LIBRARY", "tests/science_judge.py", "copy the skill's assets/science_judge.py unchanged to tests/")
    elif current is not None and release is None:
        data = copy.read_bytes()
        ours = VERSION_RE.search(data.decode("utf-8", errors="replace"))
        error(
            "PUBLIC_SCIENCE_JUDGE_LIBRARY",
            "tests/science_judge.py",
            f"tests/science_judge.py (version {ours.group(1) if ours else 'unknown'}, sha256 "
            f"{hashlib.sha256(data).hexdigest()[:12]}) is not byte-for-byte any released version listed in the "
            f"skill's assets/{JUDGE_RELEASES.name}; never edit the library: copy assets/science_judge.py (version "
            f"{current}) again unchanged and put task-specific parts in tests/judge.py",
        )
    elif release is not None and not release.accepted:
        error(
            "PUBLIC_SCIENCE_JUDGE_LIBRARY",
            "tests/science_judge.py",
            f"tests/science_judge.py is Judge library version {release.version}, which is no longer accepted: "
            f"{release.reason}; copy assets/science_judge.py (version {current}) unchanged",
        )
    elif release is not None and current is not None and release.version != current:
        add(
            "WARNING",
            "PUBLIC_SCIENCE_JUDGE_LIBRARY_RELEASE",
            "tests/science_judge.py",
            f"tests/science_judge.py is Judge library version {release.version}, a released version that stays "
            f"valid; the skill's current version is {current}. "
            + (
                f"Version {release.version} needs a root Judge, so on a cluster, whose Judge is not root, every "
                "round fails as infrastructure; version 4 or later runs there. "
                if release.judge_without_root == "refused"
                else ""
            )
            + f"See assets/{JUDGE_RELEASES.name} for what each version changes.",
        )

    test_sh = tests / "test.sh"
    if test_sh.is_file() and not JUDGE_ENTRY_RE.search(test_sh.read_text(encoding="utf-8", errors="replace")):
        error("PUBLIC_SCIENCE_JUDGE_ENTRY", "tests/test.sh", "test.sh must run exec python3 -I -B /tests/judge.py")
    if not entry.is_file():
        error("PUBLIC_SCIENCE_JUDGE_ENTRY", "tests/judge.py", "tests/judge.py with the task's JudgeConfig is missing")
        return
    try:
        tree = ast.parse(entry_text, filename="judge.py")
    except SyntaxError as exc:
        error("PUBLIC_SCIENCE_JUDGE_ENTRY", "tests/judge.py", f"cannot parse judge.py: {exc.msg} at line {exc.lineno}")
        return
    entry_problems, config_call = _entry_problems(tree)
    for problem in entry_problems:
        error("PUBLIC_SCIENCE_JUDGE_ENTRY", "tests/judge.py", problem)
    if config_call is None:
        return
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    bindings = next((item.value for item in config_call.keywords if item.arg == "required_checks"), None)
    if bindings is not None and library is not None and hasattr(library, "RequiredCheck"):
        try:
            rubric_ids = {item["id"] for item in json.loads((tests / "rubrics.json").read_text())["rubrics"]}
        except (OSError, ValueError, KeyError, TypeError):
            rubric_ids = set()
        checker_names = {
            node.value for call in calls if _call_name(call) == "Checker"
            for node in [_argument(call, "name", 0)] if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        seen_bindings = set()
        if not isinstance(bindings, ast.Tuple):
            error("PUBLIC_SCIENCE_REQUIRED_CHECK", "tests/judge.py", "required_checks must be a literal tuple of RequiredCheck calls")
        else:
            for binding in bindings.elts:
                if not isinstance(binding, ast.Call) or _call_name(binding) != "RequiredCheck":
                    error("PUBLIC_SCIENCE_REQUIRED_CHECK", "tests/judge.py", "required_checks must contain RequiredCheck calls")
                    continue
                nodes = [_argument(binding, "rubric_id", 0), _argument(binding, "checker", 1)]
                if not all(isinstance(node, ast.Constant) and isinstance(node.value, str) for node in nodes):
                    error("PUBLIC_SCIENCE_REQUIRED_CHECK", "tests/judge.py", "RequiredCheck IDs must be string literals")
                    continue
                pair = tuple(node.value for node in nodes)
                if pair[0] not in rubric_ids or pair[1] not in checker_names or pair in seen_bindings:
                    error("PUBLIC_SCIENCE_REQUIRED_CHECK", "tests/judge.py", f"unknown or duplicate RequiredCheck binding {pair!r}")
                seen_bindings.add(pair)
    try:
        contract = _load_yaml(tests / "science-contract.yaml")
        task_track = contract.get("science_track")
    except Exception:
        contract, task_track = {}, None
    track_node = _argument(config_call, "science_track", -1)
    if not isinstance(track_node, ast.Constant) or track_node.value != task_track or task_track not in ("scientific_discovery", "benchmark"):
        error("SCIENCE_TRACK_CONFIG", "tests/judge.py", "JudgeConfig science_track must explicitly match the contract")
    new_profile = contract.get("schema_version") == "rsi-science-contract/0.8-draft"
    allowed_releases = {"12", "13"} if new_profile else {"11", "12", "13"}
    if task_track == "scientific_discovery":
        allowed_releases = {"13"}
    if release is None or release.version not in allowed_releases:
        error("SCIENCE_TRACK_LIBRARY", "tests/science_judge.py",
              "copy the current Judge release; scientific_discovery requires release 13")
    if task_track == "benchmark" and release is not None and release.version in {"12", "13"}:
        context = tests / "feedback-context.md"
        instruction = tests.parent / "instruction.md"
        try:
            matches = (not context.is_symlink() and not instruction.is_symlink()
                       and context.read_bytes() == instruction.read_bytes()
                       and context.stat().st_size <= 65536)
        except OSError:
            matches = False
        if not matches:
            error("SCIENCE_FEEDBACK_CONTEXT", "tests/feedback-context.md",
                  "provide a regular byte-identical copy of Work instruction.md, at most 64 KiB")
    if not new_profile:
        for key in ("external_confirmation",):
            if _argument(config_call, key, -1) is not None:
                error("SCIENCE_STUDY_CONFIG", "tests/judge.py", f"{key} requires a 0.8 contract")
    if new_profile:
        def nested(obj: Any, key: str) -> dict:
            value = obj.get(key) if isinstance(obj, dict) else None
            return value if isinstance(value, dict) else {}

        verification = nested(contract, "verification_contract")
        for key, default, expected in (
            ("external_confirmation", False, verification.get("result_scope") == "external_confirmation"),
        ):
            node = _argument(config_call, key, -1)
            if node is None and default == expected:
                continue
            if not isinstance(node, ast.Constant) or type(node.value) is not type(expected) or node.value != expected:
                error("SCIENCE_STUDY_CONFIG", "tests/judge.py", f"JudgeConfig {key} must match the contract")
    fields = {item.name for item in dataclasses.fields(library.JudgeConfig)} if library is not None else None
    for keyword in config_call.keywords:
        if keyword.arg in RESERVED_CONFIG_FIELDS:
            error("PUBLIC_SCIENCE_JUDGE_ENTRY", "tests/judge.py",
                  f"judge.py must not set JudgeConfig {keyword.arg}; the library's default is the Judge's path "
                  "(only the library's tests and a local smoke test override it)")
        elif fields is not None and keyword.arg is not None and keyword.arg not in fields:
            error("PUBLIC_SCIENCE_JUDGE_ENTRY", "tests/judge.py",
                  f"JudgeConfig has no field {keyword.arg!r} in the task's Judge library "
                  f"(version {getattr(library, '__version__', 'unknown')})")

    for call in calls:
        if _call_name(call) != "Checker":
            continue
        inputs = _argument(call, "trusted_inputs", -1)
        if inputs is None:
            continue
        files = _literal_words(inputs)
        if (not new_profile or task_track != "benchmark" or not isinstance(inputs, ast.Tuple)
                or files is None or len(files) != len(inputs.elts) or len(files) != len(set(files))
                or any(not name or "/" in name or name in (".", "..") or "\0" in name
                       or (tests / name).is_symlink() or not (tests / name).is_file() for name in files)):
            error("SCIENCE_STUDY_CONFIG", "tests/judge.py",
                  "trusted_inputs requires a 0.8 Benchmark and a literal tuple of regular files under tests/")

    selected = _argument(config_call, "evidence_files", -1)
    if selected is not None and not (isinstance(selected, ast.Constant) and selected.value is None):
        words = _literal_words(selected)
        if (not isinstance(selected, ast.Tuple) or words is None
                or len(words) != len(selected.elts) or len(words) != len(set(words))
                or any(not word or "\0" in word or word.startswith("/") or any(part in ("", ".", "..") for part in word.split("/")) for word in words)):
            error("PUBLIC_SCIENCE_BULK_EVIDENCE", "tests/judge.py", "evidence_files must be a literal tuple of unique safe relative paths")
    bulk = _argument(config_call, "bulk_evidence_paths", -1)
    if bulk is not None:
        words = _literal_words(bulk)
        if (not isinstance(bulk, ast.Tuple) or words is None or len(words) != len(bulk.elts)
                or len(words) != len(set(words))
                or any(not word or "\0" in word or word.startswith("/") or any(part in ("", ".", "..") for part in word.split("/")) for word in words)):
            error("PUBLIC_SCIENCE_BULK_EVIDENCE", "tests/judge.py", "bulk_evidence_paths must be unique literal safe relative paths")
        elif words:
            readers = {
                _argument(call, "name", 0).value for call in calls if _call_name(call) == "Checker"
                and isinstance(_argument(call, "name", 0), ast.Constant)
                and isinstance(_argument(call, "read_candidate", -1), ast.Constant)
                and _argument(call, "read_candidate", -1).value is True
            }
            if not readers:
                error("PUBLIC_SCIENCE_BULK_EVIDENCE", "tests/judge.py", "bulk evidence needs a read_candidate checker")
            elif library is not None and hasattr(library, "RequiredCheck") and not any(
                _call_name(call) == "RequiredCheck"
                and isinstance(_argument(call, "checker", 1), ast.Constant)
                and _argument(call, "checker", 1).value in readers for call in calls
            ):
                error("PUBLIC_SCIENCE_BULK_EVIDENCE", "tests/judge.py", "this older library requires a bound bulk checker")
    stage_bound = _argument(config_call, "model_evidence_bytes", -1)
    if stage_bound is not None:
        value = _fold(stage_bound)
        if type(value) is not int or not 0 < value <= 128 << 20:
            error("PUBLIC_SCIENCE_BULK_EVIDENCE", "tests/judge.py", "model_evidence_bytes must be a positive integer at most 128 MiB")

    environment = config.get("environment") if isinstance(config.get("environment"), dict) else {}
    workdir = environment.get("workdir")
    literal = _argument(config_call, "workdir", 0)
    if isinstance(literal, ast.Constant) and isinstance(literal.value, str):
        if not isinstance(workdir, str) or posixpath.normpath(literal.value) != posixpath.normpath(workdir):
            error(
                "PUBLIC_SCIENCE_JUDGE_WORKDIR",
                "tests/judge.py",
                f"JudgeConfig workdir {literal.value!r} must equal [environment].workdir {workdir!r}",
            )
    else:
        add("WARNING", "PUBLIC_SCIENCE_JUDGE_WORKDIR", "tests/judge.py", "write JudgeConfig workdir as a string literal equal to [environment].workdir")

    routes = _argument(config_call, "routes", 1)
    if isinstance(routes, ast.Tuple) and not routes.elts:
        add(
            "WARNING",
            "PUBLIC_SCIENCE_NO_ROUTES",
            "tests/judge.py",
            "routes=() re-executes no candidate code; each task writes its own meaningful recompute routes",
        )

    timeouts: list[float | None] = []
    route_count = checker_count = 0
    for call in calls:
        name = _call_name(call)
        if name in {"Route", "Checker"}:
            argv = _literal_words(_argument(call, "argv", 1 if name == "Route" else 2))
            if argv and argv[0].startswith(("{root}", "{script}")):
                error(
                    "PUBLIC_SCIENCE_ROUTE_EXEC",
                    "tests/judge.py",
                    f"{name} argv starts with {argv[0]!r}, a file in the Judge's noexec /tmp; start an "
                    "interpreter on it instead, such as ('python3', '-B', '{root}/probe.py')",
                )
        if name == "Route":
            route_count += 1
            timeouts.append(_fold(_argument(call, "timeout_sec", 2)))
        elif name == "Checker":
            checker_count += 1
            readonly = _argument(call, "read_candidate", -1)
            if readonly is not None and not (isinstance(readonly, ast.Constant) and type(readonly.value) is bool):
                error("PUBLIC_SCIENCE_BULK_EVIDENCE", "tests/judge.py", "Checker.read_candidate must be a literal boolean")
            if argv and any("{candidate}" in arg for arg in argv) and not (isinstance(readonly, ast.Constant) and readonly.value is True):
                error("PUBLIC_SCIENCE_BULK_EVIDENCE", "tests/judge.py", "the candidate placeholder requires read_candidate=True")
            timeouts.append(_fold(_argument(call, "timeout_sec", 3)))
            script = _argument(call, "script", 1)
            if isinstance(script, ast.Constant) and isinstance(script.value, str):
                if "/" in script.value or not (tests / script.value).is_file():
                    error("PUBLIC_SCIENCE_CHECKER_MISSING", "tests/judge.py", f"checker script {script.value!r} is not a file directly under tests/")
            else:
                add("WARNING", "PUBLIC_SCIENCE_CHECKER_MISSING", "tests/judge.py", "write each Checker script as a string literal")
    for key, position in (("audit_seconds", 2), ("review_seconds", 3)):
        timeouts.append(_fold(_argument(config_call, key, position)))
    verifier = config.get("verifier") if isinstance(config.get("verifier"), dict) else {}
    budget = verifier.get("timeout_sec")
    if any(value is None for value in timeouts):
        error(
            "PUBLIC_SCIENCE_TIMEOUT_FORMULA",
            "tests/judge.py",
            "write every route and checker timeout_sec and both deadlines as numbers (literals or constant "
            "arithmetic such as 20 * 60) so the timeout formula can be checked",
        )
    elif isinstance(budget, (int, float)) and not isinstance(budget, bool) and sum(timeouts) >= budget:
        error(
            "PUBLIC_SCIENCE_TIMEOUT_FORMULA",
            "task.toml",
            f"verifier.timeout_sec {budget} must exceed the route and checker timeouts plus both deadlines "
            f"({sum(timeouts):g} s) with slack for freeze, validation and output",
        )

    thread_env = _argument(config_call, "thread_env", 99)
    if library is not None and isinstance(thread_env, ast.Tuple):
        names = [item.value for item in thread_env.elts if isinstance(item, ast.Constant)]
        if len(names) == len(thread_env.elts):
            for problem in library.thread_env_problems(names):
                error("PUBLIC_SCIENCE_THREAD_ENV", "tests/judge.py", problem)

    _check_workers_and_uids(config, config_call, len(ids), route_count + checker_count, add)

    if library is not None and not any(
        f["code"] in {"PUBLIC_SCIENCE_FILE_MISSING", "PUBLIC_SCIENCE_JSON_INVALID", "PUBLIC_SCIENCE_RUBRICS_SHAPE",
                      "PUBLIC_SCIENCE_REVIEW_SCHEMA", "PUBLIC_SCIENCE_SCHEMA_KEYWORD"}
        for f in findings
    ):
        for problem in library.validate_rules(tests):
            error("PUBLIC_SCIENCE_JUDGE_RULES", "tests", f"the Judge would reject its rules: {problem}")


# -- direct model access ----------------------------------------------------------


@dataclasses.dataclass
class ModelAccessScan:
    findings: list[tuple[str, str, str, str]] = dataclasses.field(default_factory=list)
    rsi_agent_calls: set[str] = dataclasses.field(default_factory=set)


def _simple_shell_commands(text: str) -> Iterable[list[str]]:
    for line in re.sub(r"\\\r?\n[ \t]*", " ", text).splitlines():
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|()")
            lexer.whitespace_split = True
            lexer.commenters = "#"
            tokens = list(lexer)
        except ValueError:
            continue
        command: list[str] = []
        for token in tokens:
            if re.fullmatch(r"[;&|()]+", token):
                if command:
                    yield command
                command = []
            else:
                command.append(token)
        if command:
            yield command


def _code_language(path: Path, text: str) -> str | None:
    """``python``, ``shell`` or ``other`` for code under tests/; None for rule text."""
    first = text.splitlines()[0] if text.splitlines() else ""
    if path.suffix == ".py" or (first.startswith("#!") and re.search(r"\bpython", first)):
        return "python"
    if path.suffix == ".sh" or (first.startswith("#!") and re.search(r"\b(?:ba|da|k|z)?sh\b", first)):
        return "shell"
    if first.startswith("#!") or os.access(path, os.X_OK):
        return "other"
    return None


def _base(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _forbidden_module(name: str) -> str | None:
    for module in MODEL_MODULES:
        if name == module or name.startswith(module + ".") or (module == "langchain" and name.startswith("langchain")):
            return module
    return None


def _is_rsi_agent_argv(values: list[Any]) -> bool:
    return (
        bool(values)
        and isinstance(values[0], str)
        and _base(values[0]) == "rsi-agent"
        and {"exec", "--prompt-file", "--output"} <= {v for v in values if isinstance(v, str)}
    )


def _model_url(text: str) -> str | None:
    """A model provider host, or a URL (with a scheme) to a model API path, in ``text``."""
    match = MODEL_HOST_RE.search(text)
    if match:
        return match.group(0)
    for url in URL_RE.findall(text):
        match = MODEL_PATH_RE.search(url)
        if match:
            return match.group(0)
    return None


def _skip_options(words: list[str], index: int, with_value: frozenset[str]) -> int:
    while index < len(words) and words[index].startswith("-") and words[index] != "-":
        option = words[index]
        index += 1
        if option == "--":
            break
        if option in with_value:
            index += 1
    return index


def _package_command(word: str) -> str:
    """``@scope/name@version`` -> the command it provides."""
    name = word.split("/", 1)[1] if word.startswith("@") and "/" in word else word
    name = _base(name.split("@", 1)[0].split("==", 1)[0])
    return AGENT_PACKAGES.get(name, name)


def _option_value(arguments: list[str], short: str, long: str | None = None) -> str | None:
    """The value of ``short``/``long`` (``-c CMD``, ``-cCMD``, ``--command=CMD``) anywhere in ``arguments``."""
    for index, word in enumerate(arguments):
        if word == short or (long is not None and word == long):
            return arguments[index + 1] if index + 1 < len(arguments) else None
        if long is not None and word.startswith(long + "="):
            return word[len(long) + 1:]
    return None


def _unwrap(words: list[str]) -> list[str] | None:
    """The effective command after variable assignments and wrapper commands.

    ``su -c CMD`` becomes ``sh -c CMD`` and ``env -S STRING`` is split, so the
    caller rescans them; a package runner yields the command its package
    provides.
    """
    index = 0
    for _ in range(32):
        while index < len(words) and ASSIGNMENT_RE.fullmatch(words[index]):
            index += 1
        if index >= len(words):
            return None
        word = _base(words[index])
        pair = " ".join([word] + words[index + 1:index + 3])
        runner = next((name for name in RUNNERS if pair == name or pair.startswith(name + " ")), None)
        if runner is not None:
            index = _skip_options(words, index + len(runner.split()), RUNNERS[runner])
            if index >= len(words):
                return None
            return [_package_command(words[index])] + words[index + 1:]
        if word == "su":
            code = _option_value(words[index + 1:], "-c", "--command")
            return ["sh", "-c", code] if code is not None else None
        if word == "env":
            split = _option_value(words[index + 1:], "-S", "--split-string")
            if split is not None:
                try:
                    return _unwrap(shlex.split(split))
                except ValueError:
                    return None
        if word not in WRAPPERS:
            return words[index:]
        index = _skip_options(words, index + 1, WRAPPERS[word])
        if word == "timeout" and index < len(words):
            index += 1  # the duration
    return None


def _shell_code(arguments: list[str]) -> str | None:
    """The command string of ``sh -c STRING`` (options may be clustered, as in ``-ec``)."""
    seen = False
    index = 0
    while index < len(arguments):
        word = arguments[index]
        if word in {"-o", "+o", "-O", "+O"}:
            index += 2
            continue
        if word.startswith("--"):
            index += 1
            continue
        if word.startswith(("-", "+")) and len(word) > 1:
            seen = seen or "c" in word[1:]
            index += 1
            continue
        return word if seen else None
    return None


def _python_code(arguments: list[str]) -> tuple[str, str] | None:
    """``("code", SOURCE)`` for ``python -c SOURCE`` or ``("module", NAME)`` for ``python -m NAME``."""
    index = 0
    while index < len(arguments):
        word = arguments[index]
        if word == "--" or not word.startswith("-") or word == "-":
            return None
        match = re.fullmatch(r"-[A-Za-z]*?([cm])(.*)", word)
        if match and not re.match(r"-[A-Za-z]*[WX]", word):
            kind = "code" if match.group(1) == "c" else "module"
            value = match.group(2) or (arguments[index + 1] if index + 1 < len(arguments) else None)
            return (kind, value) if value is not None else None
        index += 2 if word in {"-W", "-X"} else 1
    return None


def _check_command(
    rel: str,
    words: list[str],
    scan: ModelAccessScan,
    shell_commands: Callable[[str], Iterable[list[str]]],
    depth: int,
) -> set[str]:
    """Check one command line (a shell command or a literal argv); returns what it reported."""
    reported: set[str] = set()
    command = _unwrap(words)
    if not command or depth <= 0:
        return reported
    word = _base(command[0])
    arguments = command[1:]
    if word in AGENT_CLIS:
        scan.findings.append(("ERROR", "PUBLIC_SCIENCE_DIRECT_MODEL_CALL", rel,
                              f"runs the Agent CLI {word!r}; call rsi-agent exec instead"))
    elif word in SHELLS:
        code = _shell_code(arguments)
        if code is not None:
            reported |= _scan_shell_text(rel, code, scan, shell_commands, depth - 1)
    elif PYTHON_RE.fullmatch(word):
        found = _python_code(arguments)
        if found is not None and found[0] == "code":
            _scan_python(rel, found[1], scan, shell_commands, depth - 1)
        elif found is not None and _forbidden_module(found[1]):
            scan.findings.append(("ERROR", "PUBLIC_SCIENCE_DIRECT_MODEL_CALL", rel,
                                  f"runs python -m {found[1]}; a Judge reaches a model only through rsi-agent"))
    elif word in {"curl", "wget"} and any(_model_url(arg) or MODEL_PATH_RE.search(arg) for arg in arguments):
        scan.findings.append(("ERROR", "PUBLIC_SCIENCE_DIRECT_MODEL_CALL", rel,
                              f"{word} calls a model API; the Judge reaches a model only through rsi-agent"))
        reported.add("url")
    elif word == "rsi-agent" and {"exec", "--prompt-file", "--output"} <= set(arguments):
        scan.rsi_agent_calls.add(rel)
    return reported


def _scan_shell_text(
    rel: str,
    text: str,
    scan: ModelAccessScan,
    shell_commands: Callable[[str], Iterable[list[str]]],
    depth: int = 4,
) -> set[str]:
    reported: set[str] = set()
    for command in shell_commands(text):
        reported |= _check_command(rel, command, scan, shell_commands, depth)
    return reported


def _literal_words(node: ast.AST) -> list[str] | None:
    """The leading string constants of a list or tuple literal (an argv)."""
    if not isinstance(node, (ast.List, ast.Tuple)):
        return None
    words: list[str] = []
    for element in node.elts:
        if not (isinstance(element, ast.Constant) and isinstance(element.value, str)):
            break
        words.append(element.value)
    return words


def _scan_python(
    rel: str,
    text: str,
    scan: ModelAccessScan,
    shell_commands: Callable[[str], Iterable[list[str]]] = _simple_shell_commands,
    depth: int = 4,
) -> None:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return  # the sibling validator reports PYTHON_SYNTAX_INVALID

    def flag(message: str, severity: str = "ERROR") -> None:
        scan.findings.append((severity, "PUBLIC_SCIENCE_DIRECT_MODEL_CALL", rel, message))

    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names = [node.module] + [f"{node.module}.{alias.name}" for alias in node.names]
        for name in names:
            module = _forbidden_module(name)
            if module is not None:
                flag(f"imports {name}: a public science Judge reaches a model only through rsi-agent "
                     "and uses no model SDK or HTTP client")
                break
            if name == "socket" or name.startswith("socket."):
                flag("imports socket; a Judge procedure has no reason to open network connections", "WARNING")
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            values = [elt.value if isinstance(elt, ast.Constant) else None for elt in node.elts]
            if _is_rsi_agent_argv(values):
                scan.rsi_agent_calls.add(rel)
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
            first = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "args"), None)
            if name in {"__import__", "import_module"}:
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    if _forbidden_module(first.value):
                        flag(f"imports {first.value} dynamically; a Judge reaches a model only through rsi-agent")
                elif first is not None:
                    flag(f"{name} with a computed module name cannot be checked for model access", "WARNING")
            if name in EXEC_CALLS and depth > 0:
                # Only what is executed counts: the command argument of an exec-like
                # call, and for os.exec*/os.spawn* each literal argv they take.
                operands = [first] if first is not None else []
                if name.startswith(("exec", "spawn")):
                    operands = list(node.args)
                for operand in operands:
                    if isinstance(operand, ast.Constant) and isinstance(operand.value, str):
                        _scan_shell_text(rel, operand.value, scan, shell_commands, depth)
                    else:
                        words = _literal_words(operand)
                        if words:
                            _check_command(rel, words, scan, shell_commands, depth)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and RSI_AGENT_TEXT_RE.search(node.value):
            if "--prompt-file" in node.value and "--output" in node.value:
                scan.rsi_agent_calls.add(rel)


def scan_model_access(
    tests: Path,
    *,
    shell_commands: Callable[[str], Iterable[list[str]]] | None = None,
) -> ModelAccessScan:
    """Statically refuse direct model access in code under ``tests/``.

    Code files are ``*.py``, ``*.sh`` and files with a shebang or the exec bit;
    rule text (Markdown, JSON, YAML) is not scanned, so rubric prose may name
    anything. An Agent CLI counts only where it is executed: a shell command,
    or the command argument of an exec-like Python call, after wrapper
    commands (``env``, ``sudo``, ``timeout``, ``npx`` and the like) and inside
    ``sh -c`` or ``python -c`` strings. A model provider host or a URL to a
    model API path is an error anywhere in code; a bare API path is a warning.
    Also records which files call ``rsi-agent exec`` with ``--prompt-file``
    and ``--output``. Best-effort: an obfuscated import or a computed argv
    evades it.
    """
    shell_commands = shell_commands or _simple_shell_commands
    scan = ModelAccessScan()
    if not tests.is_dir():
        return scan
    for path in sorted(tests.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        language = _code_language(path, text)
        if language is None:
            continue
        rel = "tests/" + path.relative_to(tests).as_posix()
        reported: set[str] = set()
        if language == "python":
            _scan_python(rel, text, scan, shell_commands)
        elif language == "shell":
            reported = _scan_shell_text(rel, text, scan, shell_commands)
        url = _model_url(text)
        if "url" not in reported and url is not None:
            scan.findings.append(("ERROR", "PUBLIC_SCIENCE_DIRECT_MODEL_CALL", rel,
                                  f"names a model API ({url}); the Judge reaches a model only through rsi-agent"))
        elif "url" not in reported and MODEL_PATH_RE.search(text):
            scan.findings.append(("WARNING", "PUBLIC_SCIENCE_DIRECT_MODEL_CALL", rel,
                                  f"names the model API path {MODEL_PATH_RE.search(text).group(0)}; if this is "
                                  "a data path, ignore this; a Judge reaches a model only through rsi-agent"))
        match = CREDENTIAL_NAME_RE.search(text)
        if match:
            scan.findings.append(("ERROR", "PUBLIC_SCIENCE_DIRECT_MODEL_CALL", rel,
                                  f"reads {match.group(0)}; model credentials reach only rsi-agent"))
    return scan
