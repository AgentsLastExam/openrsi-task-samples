"""NeMo Evaluator hooks H1 to H4 (interface I5, DESIGN_v3 2.5, 4.2, 4.3, 8.2).

``install(pins_path)`` first hashes every file of the installed
``nemo_evaluator`` and ``harbor`` packages and of the Gym recipe copies
against ``nel-pins.json`` and refuses to start on any missing, extra or
changed file (pin drift). Only then does it import NeMo Evaluator and
install four small wrappers, each around one named function:

H1  ``nemo_evaluator.orchestration.orchestrator._make_sandbox_manager`` is
    replaced (the orchestrator looks the name up at call time). The
    replacement returns the d153 ``RsiSandboxManager`` for a ``docker`` type
    sandbox config when ``D153_SANDBOX_CONFIG`` names the backend config, and
    refuses every other config. The docker block must show the real shape:
    its cpus and memory equal the backend config's, and ``stateful`` matches
    the benchmark (TB2.1 stateful, SWE-bench Verified stateless).
H2  ``InterceptorRegistry.register("d153_ledger_tag", "d153nel.ledger_tag")``.
H3  ``HarborSolver.solve`` is wrapped: the attempt's session id is stamped
    into ``scoring_details["d153"] = {"session": sid}`` of the returned
    result and one line ``{task, session, outcome, t0, t1}`` is appended to
    ``$D153_RECORDS_DIR/attempts.jsonl`` for every attempt, also when the
    solver raises.
H4  ``HarborEnvironment.verify`` is wrapped: before the original verify, the
    stale reward files ``/logs/verifier/reward.txt``,
    ``/logs/verifier/reward.json`` and ``/reward.txt`` are removed in the
    verify sandbox; if they cannot be removed the attempt fails as
    infrastructure instead of being verified.

Every hook fails closed: a missing setting, an unexpected config or an
unexpected result raises instead of falling back to NeMo Evaluator's own
behavior.
"""

from __future__ import annotations

import functools
import hashlib
import importlib
import importlib.util
import json
import os
import re
import shlex
import threading
import time
from pathlib import Path
from typing import Any

PINS_FORMAT = 1
PACKAGE = __name__.rpartition(".")[0]
HERE = Path(__file__).resolve().parent
LEDGER_TAG_NAME = "d153_ledger_tag"
SANDBOX_CONFIG_ENV = "D153_SANDBOX_CONFIG"
RECORDS_DIR_ENV = "D153_RECORDS_DIR"
ATTEMPTS_FILE = "attempts.jsonl"
REWARD_FILES = ("/logs/verifier/reward.txt", "/logs/verifier/reward.json", "/reward.txt")


def reward_remove_command(paths: tuple[str, ...]) -> str:
    """Remove the paths (files, directories or links), then fail with rc 3
    if any of them still exists; only shell builtins check the result."""
    quoted = " ".join(shlex.quote(p) for p in paths)
    return (f"rm -rf -- {quoted}; for f in {quoted}; do "
            'if [ -e "$f" ] || [ -L "$f" ]; then echo "d153: $f still present" >&2; exit 3; fi; done')


REWARD_REMOVE_CMD = reward_remove_command(REWARD_FILES)
REWARD_REMOVE_TIMEOUT = 60.0
SESSION_RE = re.compile(r"/s/([0-9a-f]+)(?:/|$)")
MARK = "_d153_hook"

_install_lock = threading.Lock()
_append_lock = threading.Lock()
_state: dict[str, Any] = {"installed": None}


class PinError(RuntimeError):
    """The installed NeMo Evaluator, Harbor or recipe files differ from the pins."""


class HookError(RuntimeError):
    """A hook refused its input (fail closed)."""


# Pins.


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def package_dir(name: str) -> Path:
    """Directory of a top level package, found without importing it."""
    spec = importlib.util.find_spec(name)
    if spec is None or not spec.submodule_search_locations:
        raise PinError(f"package {name!r} is not installed as a regular package")
    locations = list(spec.submodule_search_locations)
    if len(locations) != 1:
        raise PinError(f"package {name!r} resolves to {len(locations)} locations: {locations}")
    root = Path(locations[0])
    if not (root / "__init__.py").is_file():
        raise PinError(f"package {name!r} at {root} has no __init__.py")
    return root.resolve()


def _scan(root: Path) -> dict[str, Path]:
    """Every regular file below root except the ``__pycache__`` bytecode
    caches; symlinks refused. A ``.pyc`` file outside ``__pycache__`` is not
    a cache (Python imports it as a module when no source of that name
    exists), so it counts like any other file and is refused as extra."""
    found: dict[str, Path] = {}
    for current, dirs, files in os.walk(root, followlinks=False):
        here = Path(current)
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in dirs:
            if (here / name).is_symlink():
                raise PinError(f"symlinked directory in a pinned tree: {here / name}")
        for name in files:
            path = here / name
            if path.is_symlink() or not path.is_file():
                raise PinError(f"not a regular file in a pinned tree: {path}")
            found[path.relative_to(root).as_posix()] = path
    return found


def _compare(label: str, root: Path, expected: dict[str, str]) -> int:
    actual = _scan(root)
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    changed = sorted(rel for rel in expected if rel in actual and _sha256(actual[rel]) != expected[rel])
    if missing or extra or changed:
        raise PinError(
            f"{label} at {root} differs from the pins: missing={missing[:10]} extra={extra[:10]} "
            f"changed={changed[:10]} (counts {len(missing)}, {len(extra)}, {len(changed)})"
        )
    return len(expected)


def load_pins(pins_path: str | os.PathLike) -> dict:
    pins = json.loads(Path(pins_path).read_bytes())
    if pins.get("format") != PINS_FORMAT:
        raise PinError(f"unsupported pins format {pins.get('format')!r}")
    for section in ("nel", "harbor", "gym"):
        files = (pins.get(section) or {}).get("files")
        if not isinstance(files, dict) or not files:
            raise PinError(f"pins section {section!r} has no files")
        for rel, digest in files.items():
            if not re.fullmatch(r"[0-9a-f]{64}", str(digest)) or rel.startswith("/") or ".." in rel.split("/"):
                raise PinError(f"bad pin entry {section}:{rel!r}")
    return pins


def verify_pins(pins_path: str | os.PathLike, gym_root: str | os.PathLike | None = None) -> dict:
    """Hash every pinned file; raise PinError on any drift. No NEL import."""
    pins = load_pins(pins_path)
    report = {"pins_sha256": _sha256(Path(pins_path))}
    for section in ("nel", "harbor"):
        root = package_dir(pins[section]["package"])
        report[section] = {"root": str(root), "files": _compare(section, root, pins[section]["files"])}
    gym = Path(gym_root) if gym_root is not None else HERE / "gym"
    report["gym"] = {"root": str(gym.resolve()), "files": _compare("gym", gym.resolve(), pins["gym"]["files"])}
    return report


def _check_origin(module: Any, root: str) -> None:
    origin = Path(getattr(module, "__file__", "") or "").resolve()
    if Path(root) not in origin.parents:
        raise PinError(f"{module.__name__} was imported from {origin}, outside the verified tree {root}")


# H1: sandbox manager factory.


def _memory_mb(text: str) -> int:
    value = str(text).strip().lower()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([gm])", value)
    if not match:
        raise HookError(f"d153 H1: unsupported docker memory value {text!r}")
    number = float(match.group(1))
    return int(number * 1024) if match.group(2) == "g" else int(number)


def check_docker_block(sb: Any, data: dict) -> None:
    """The docker block must state the shape the backend really uses."""
    problems = []
    benchmark = data.get("benchmark")
    if benchmark not in ("swe", "tb"):
        problems.append(f"backend config benchmark {benchmark!r}")
    if not isinstance(data.get("cpus"), (int, float)) or float(sb.cpus) != float(data["cpus"]):
        problems.append(f"cpus {sb.cpus} != backend {data.get('cpus')}")
    if not isinstance(data.get("memory_mb"), int) or _memory_mb(sb.memory) != data["memory_mb"]:
        problems.append(f"memory {sb.memory} != backend {data.get('memory_mb')} MiB")
    if bool(sb.stateful) != (benchmark == "tb"):
        problems.append(f"stateful {sb.stateful} for benchmark {benchmark!r}")
    if sb.image is not None or sb.image_template is not None:
        problems.append("a default image or image template is set")
    if sb.container_env:
        problems.append("container_env is set (the backend does not apply it)")
    if sb.concurrency < 1:
        problems.append(f"concurrency {sb.concurrency}")
    if problems:
        raise HookError("d153 H1: refusing the docker sandbox block: " + "; ".join(problems))


def load_backend_config(backend: Any, path: str) -> Any:
    """The backend's own loader when it has one (it validates), else kwargs."""
    loader = getattr(backend.BackendConfig, "from_json", None)
    if callable(loader):
        return loader(path)
    data = json.loads(Path(path).read_text())
    if not isinstance(data, dict):
        raise HookError(f"d153 H1: {path} is not a JSON object")
    return backend.BackendConfig(**data)


def _make_h1(original: Any) -> Any:
    from nemo_evaluator.config.sandboxes import DockerSandbox

    def d153_make_sandbox_manager(sb: Any) -> Any:
        path = os.environ.get(SANDBOX_CONFIG_ENV)
        if not path:
            raise HookError(f"d153 H1: {SANDBOX_CONFIG_ENV} is not set; refusing to build a sandbox manager")
        if type(sb) is not DockerSandbox:
            raise HookError(f"d153 H1: refusing sandbox config of type {getattr(sb, 'type', type(sb).__name__)!r}")
        backend = importlib.import_module(f"{PACKAGE}.backend")
        cfg = load_backend_config(backend, path)
        check_docker_block(sb, {"benchmark": getattr(cfg, "benchmark", None), "cpus": getattr(cfg, "cpus", None),
                                "memory_mb": getattr(cfg, "memory_mb", None)})
        return backend.RsiSandboxManager(sb.concurrency, cfg)

    d153_make_sandbox_manager.__wrapped__ = original  # type: ignore[attr-defined]
    setattr(d153_make_sandbox_manager, MARK, "H1")
    return d153_make_sandbox_manager


# H3: session stamp on HarborSolver.solve.


def _append_line(path: Path, record: dict) -> None:
    data = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
    with _append_lock:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            written = 0
            while written < len(data):
                written += os.write(fd, data[written:])
        finally:
            os.close(fd)


def records_dir() -> Path:
    value = os.environ.get(RECORDS_DIR_ENV)
    if not value:
        raise HookError(f"d153 H3: {RECORDS_DIR_ENV} is not set")
    path = Path(value)
    if not path.is_dir():
        raise HookError(f"d153 H3: {RECORDS_DIR_ENV} {path} is not a directory")
    return path


def session_id(sandbox: Any) -> str:
    """The attempt's adapter session id, from NEL's attempt context and the
    sandbox's model endpoint; both must agree when both are present."""
    from nemo_evaluator.engine.model_call_context import url_for_current_adapter_session

    found = []
    probe = url_for_current_adapter_session("http://d153.invalid/")
    match = SESSION_RE.search(probe)
    if match:
        found.append(match.group(1))
    url = None
    resolver = getattr(sandbox, "resolved_endpoint_url", None)
    if callable(resolver):
        url = resolver("MODEL_BASE_URL")
    match = SESSION_RE.search(url or "")
    if match:
        found.append(match.group(1))
    if not found:
        raise HookError("d153 H3: no adapter session id for this attempt")
    if len(set(found)) != 1:
        raise HookError(f"d153 H3: session ids disagree: {found}")
    return found[0]


def _wrap_solve(original: Any) -> Any:
    @functools.wraps(original)
    async def solve(self: Any, task: Any, sandbox: Any = None) -> Any:
        if sandbox is None:
            return await original(self, task, sandbox=sandbox)
        records = records_dir()
        sid = session_id(sandbox)
        task_id = (getattr(task, "metadata", None) or {}).get("task_id")
        t0 = time.time()
        try:
            result = await original(self, task, sandbox=sandbox)
        except BaseException as error:
            _append_line(records / ATTEMPTS_FILE, {"task": task_id, "session": sid,
                                                   "outcome": f"raised:{type(error).__name__}",
                                                   "t0": t0, "t1": time.time()})
            raise
        details = getattr(result, "scoring_details", None)
        if details is None:
            details = {}
            result.scoring_details = details
        if not isinstance(details, dict):
            raise HookError(f"d153 H3: scoring_details is a {type(details).__name__}")
        details["d153"] = {"session": sid}
        kind = getattr(getattr(result, "error_kind", None), "value", None)
        _append_line(records / ATTEMPTS_FILE, {"task": task_id, "session": sid, "outcome": kind or "unknown",
                                               "t0": t0, "t1": time.time()})
        return result

    setattr(solve, MARK, "H3")
    return solve


# H4: stale reward removal before HarborEnvironment.verify.


def _wrap_verify(original: Any) -> Any:
    from nemo_evaluator.errors import InfraError

    @functools.wraps(original)
    async def verify(self: Any, response: str, expected: str, sandbox: Any = None, **metadata: Any) -> Any:
        if sandbox is not None:
            result = await sandbox.exec(REWARD_REMOVE_CMD, timeout_sec=REWARD_REMOVE_TIMEOUT)
            if result.return_code != 0:
                raise InfraError(
                    f"d153 H4: stale reward files could not be removed (rc={result.return_code}): "
                    f"{(result.stderr or '')[-300:]}"
                )
        return await original(self, response, expected, sandbox=sandbox, **metadata)

    setattr(verify, MARK, "H4")
    return verify


# Install.


def install(pins_path: str | os.PathLike | None = None) -> dict:
    """Verify the pins, then install H1 to H4 (idempotent per process)."""
    pins_path = Path(pins_path) if pins_path is not None else HERE / "nel-pins.json"
    with _install_lock:
        if _state["installed"] is not None:
            if _state["installed"]["pins_sha256"] != _sha256(pins_path):
                raise PinError("hooks already installed from a different pins file")
            return _state["installed"]
    if not PACKAGE:
        raise HookError("d153nel.register must be imported as part of its package")
    report = verify_pins(pins_path)

    import nemo_evaluator
    import harbor
    import nemo_evaluator.orchestration.orchestrator as orchestrator
    from nemo_evaluator.adapters.registry import InterceptorRegistry
    from nemo_evaluator.adapters.types import Stage
    from nemo_evaluator.environments.harbor import HarborEnvironment
    from nemo_evaluator.solvers.harbor import HarborSolver

    import nemo_evaluator.adapters.registry as registry_module
    import nemo_evaluator.environments.harbor as environments_harbor
    import nemo_evaluator.solvers.harbor as solvers_harbor

    for module in (nemo_evaluator, orchestrator, registry_module, environments_harbor, solvers_harbor):
        _check_origin(module, report["nel"]["root"])
    _check_origin(harbor, report["harbor"]["root"])

    with _install_lock:
        if _state["installed"] is not None:
            return _state["installed"]
        current = orchestrator._make_sandbox_manager
        for hooked in (current, HarborSolver.solve, HarborEnvironment.verify):
            if getattr(hooked, MARK, None) is not None:
                raise HookError("d153 hooks are already installed by another loader")
        originals = {"H1": current, "H3": HarborSolver.solve, "H4": HarborEnvironment.verify}

        InterceptorRegistry.register(LEDGER_TAG_NAME, f"{PACKAGE}.ledger_tag")
        tag_class = InterceptorRegistry.resolve_class(LEDGER_TAG_NAME)
        if getattr(tag_class, "stage", None) != Stage.REQUEST:
            raise HookError("d153 H2: the ledger tag interceptor is not a request stage interceptor")

        orchestrator._make_sandbox_manager = _make_h1(current)
        HarborSolver.solve = _wrap_solve(originals["H3"])
        HarborEnvironment.verify = _wrap_verify(originals["H4"])
        report["hooks"] = ["H1", "H2", "H3", "H4"]
        _state["installed"] = report
        _state["originals"] = originals
    return report


def installed() -> dict | None:
    return _state["installed"]


def uninstall() -> None:
    """Restore NeMo Evaluator's own functions (tests and tooling only; a
    shard process never uninstalls)."""
    with _install_lock:
        if _state["installed"] is None:
            return
        import nemo_evaluator.adapters.registry as registry_module
        import nemo_evaluator.orchestration.orchestrator as orchestrator
        from nemo_evaluator.environments.harbor import HarborEnvironment
        from nemo_evaluator.solvers.harbor import HarborSolver

        originals = _state.pop("originals")
        orchestrator._make_sandbox_manager = originals["H1"]
        HarborSolver.solve = originals["H3"]
        HarborEnvironment.verify = originals["H4"]
        registry_module._EXTRA.pop(LEDGER_TAG_NAME, None)
        _state["installed"] = None
