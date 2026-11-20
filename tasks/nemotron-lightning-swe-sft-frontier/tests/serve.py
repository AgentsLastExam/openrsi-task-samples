"""Judge serving: vLLM 0.26.0 with the reference flags and the engine owned ledger.

Three uses:

* ``python -I /tests/serve.py <judge argv>`` (from ``/opt/venvs/judge-serve``):
  checks the argv against ``judge_argv``, checks the vLLM version and the
  sha256 of every vLLM file the ledger relies on (``VLLM_PINS``), installs
  the request identity map on ``OutputProcessor.add_request`` and runs the
  ``vllm serve`` command line in this process. ``--api-server-count 1``
  keeps the API server, and so the identity map, in this process; the engine
  core processes load ``accounting.CountingScheduler``.
* ``python -I /tests/serve.py --check-hooks``: imports vLLM (no engine, no
  GPU) and checks every hook point the ledger uses against the pinned
  release; prints a JSON report and exits nonzero on any failure.
* ``import serve`` from the Judge (stdlib only): ``judge_argv``,
  ``serve_env`` and ``ServeProcess`` start, probe and stop the server.

The flags are the reference command (the Gym ``7a19900a`` instruct README,
lines 50 to 60, with the substitutions its lines 63 to 66 state for the NeMo
Evaluator recipes) with exactly these exceptions (``EXCEPTIONS``):
``--model <merged candidate dir>`` instead of the hub id, ``--tokenizer
/opt/assets/lightning``, ``--host 127.0.0.1``, data parallel size 4 (and
local size 4) instead of 2, the multiprocessing data parallel backend (the
default; the reference used Ray) and ``--scheduler-cls
accounting.CountingScheduler``. No ``--generation-config`` flag, so vLLM
reads the model's ``generation_config.json`` as in the reference.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent

SERVED_NAME = "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16"
BASE_TOKENIZER = "/opt/assets/lightning"
SERVE_PYTHON = "/opt/venvs/judge-serve/bin/python"
HOST = "127.0.0.1"
PORT = 8000
VLLM_VERSION = "0.26.0"
LEDGER_ENV = "LIGHTNING_TOKEN_LEDGER"
IDENTITY_FILE = "identity.jsonl"
SCHEDULER_QUALNAME = "accounting.CountingScheduler"
READY_SECONDS = 3600.0
REPORT_MARKER = "D153_HOOK_REPORT "

# The reference serve command, byte for byte (README lines 50 to 60).
README_SERVE_BLOCK = (
    "vllm serve nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16 \\\n"
    "  --served-model-name nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16 --port 8000 \\\n"
    "  --tensor-parallel-size 2 --pipeline-parallel-size 1 --data-parallel-size 2 \\\n"
    "  --data-parallel-backend ray --data-parallel-size-local 2 --api-server-count 1 \\\n"
    "  --trust-remote-code --gpu-memory-utilization 0.85 \\\n"
    "  --enable-prefix-caching --enable-chunked-prefill \\\n"
    "  --enable-auto-tool-choice --tool-call-parser qwen3_coder \\\n"
    "  --reasoning-parser nemotron_v3 \\\n"
    "  --kv-cache-dtype fp8 --mamba-cache-mode align \\\n"
    "  --max-num-batched-tokens 131072 \\\n"
    "  --model-loader-extra-config '{\"enable_multithread_load\": true, \"num_threads\": 96}'\n"
)
README_SERVE_BLOCK_SHA256 = "bdc91a5595674253fb7e1d34eebb255f53d45356504d34b800ceb14517974bde"
# README lines 63 to 66 (not copied: the sentence says the NeMo Evaluator
# recipes were served with --gpu-memory-utilization 0.95, --max-num-seqs 32
# and --max-model-len 262144 instead of --max-num-batched-tokens).
README_SUBSTITUTION_SHA256 = "7bbced134b98fa3c833f9e306cae30fae72295b537fb05a3b5f910d6550961f7"
README_SHA256 = "72bbbc6f71a8f052ac18276bec9097c9d0bf926ce66ee555b0b326a059cc3953"
README_SUBSTITUTIONS = {
    "replace": {"--gpu-memory-utilization": "0.95"},
    "remove": ["--max-num-batched-tokens"],
    "add": [("--max-num-seqs", "32"), ("--max-model-len", "262144")],
}

BOOLEAN_FLAGS = frozenset({"--trust-remote-code", "--enable-prefix-caching", "--enable-chunked-prefill",
                           "--enable-auto-tool-choice"})

# flag: (reference value, judge value); None means absent, True a bare flag.
EXCEPTIONS = {
    "<model>": (SERVED_NAME, None),
    "--model": (None, "<merged candidate dir>"),
    "--tokenizer": (None, BASE_TOKENIZER),
    "--host": (None, HOST),
    "--data-parallel-size": ("2", "4"),
    "--data-parallel-size-local": ("2", "4"),
    "--data-parallel-backend": ("ray", None),
    "--scheduler-cls": (None, SCHEDULER_QUALNAME),
}

# sha256 of the vLLM 0.26.0 files the hooks and the ledger rely on, equal to
# the PyPI wheel's RECORD (checked on the M1 rig). Drift refuses to serve.
VLLM_PINS = {
    "vllm/v1/core/sched/scheduler.py": "2ed2a550b6558b2495eda845a97ae38bcf0225027b9e25fbf00fc3880c1d3941",
    "vllm/v1/core/sched/async_scheduler.py": "da6343d7e7c394a1738cf72905cbecc208003ffa461ccb441268333a3eb9f884",
    "vllm/v1/core/sched/interface.py": "e6c2cf0382865e76eada4061a9db564351f7fc8d9af47b7d0ab0f371a873ba65",
    "vllm/config/scheduler.py": "a816cf79a3e74ffc0984f9bebb274275b26f46be8b28cb77a29388a0996263c8",
    "vllm/config/vllm.py": "d4c31282c664c91bee81267a2134a9609d16c33e88cc40e0f020256346510a87",
    "vllm/v1/engine/core.py": "3ae1381a6af841e21058c825702382dc66faae45c950ac5acb8495d2d3d05aad",
    "vllm/v1/engine/output_processor.py": "ee10351275d90796c8b901a5f4b23d5a046ef6ee72fd2921aff2ae78ca58bd9b",
    "vllm/v1/engine/input_processor.py": "c5673988c0f7cfec268220e3f044e718702c015a4f236c020937cfd40a793f15",
    "vllm/v1/engine/async_llm.py": "d49ae7978db5653a6f4fb897298b144a6044931f7765e7b34ea5f6c0f2da6b87",
    "vllm/v1/engine/__init__.py": "79aa7c299953c0d6133d9112cf24d373bd169e884ab27322a6590cd8577eedad",
    "vllm/entrypoints/serve/engine/serving.py": "cc51f6f898eb6c9e7b43df4fa38d31efedf55fa4574871ee4a02c0247e14a98f",
    "vllm/entrypoints/openai/chat_completion/serving.py": "860e27d548ec7bb0497a46e0356a5acc5500998944cffa5e67e336041693c067",
    "vllm/entrypoints/generate/base/serving.py": "89f2315780eb70a8df89cc01917faf364c7bbdd885ba6a998856ae6337b2cbcf",
    "vllm/entrypoints/openai/chat_completion/api_router.py": "118e4e7dfd74d09a296fe4aa8ad094ea829cee5e107c7ac78fed92249db12d1a",
    "vllm/entrypoints/serve/utils/api_utils.py": "806006f39f8e2605094cae9754ba993a9a5c3f69f32ba3fc7e8141a5b776fd07",
    "vllm/entrypoints/cli/serve.py": "abaa0233f6e00ac8acbd528c3cc6a63d6e5ee09e5baedffd922d961eefe91af8",
    "vllm/entrypoints/cli/main.py": "3c83abf984e676642413d4b191bf80059a18bed6d91ea1090aa454424c8dc129",
    "vllm/utils/argparse_utils.py": "e00efebd4e4f459391769ab8a46af9401e830e3be5226abcacfdfd09a77c6a4d",
    "vllm/v1/metrics/loggers.py": "d5a91626cf79118f98ae6438c842cb30fc44ca14463c7e2af5871e3da8e51bcf",
}

# Environment variables set for the server; inherited VLLM_*, HF_* and
# TRANSFORMERS_* variables are dropped first.
DROPPED_PREFIXES = ("VLLM_", "HF_", "TRANSFORMERS_")


class ServeInfrastructure(RuntimeError):
    """Serving could not be started, checked or stopped: an Infrastructure outcome."""

    outcome = "Infrastructure"


# ---------------------------------------------------------------- flags


def _block_tokens() -> list[str]:
    return shlex.split(README_SERVE_BLOCK.replace("\\\n", " "))


def reference_argv() -> list[str]:
    """The README command after ``vllm serve``, with the README 63 to 66 substitutions."""
    tokens = _block_tokens()
    if tokens[:2] != ["vllm", "serve"]:
        raise ValueError("unexpected README block")
    out: list[str] = []
    rest = tokens[2:]
    i = 0
    while i < len(rest):
        token = rest[i]
        if token in README_SUBSTITUTIONS["replace"]:
            out += [token, README_SUBSTITUTIONS["replace"][token]]
            i += 2
            continue
        if token in README_SUBSTITUTIONS["remove"]:
            i += 2
            continue
        out.append(token)
        i += 1
    for flag, value in README_SUBSTITUTIONS["add"]:
        out += [flag, value]
    return out


def judge_argv(model_dir: str, tokenizer: str = BASE_TOKENIZER, port: int = PORT) -> list[str]:
    """The Judge's ``vllm serve`` arguments (DESIGN 2.4, in that order)."""
    return [
        "--model", str(model_dir), "--tokenizer", str(tokenizer),
        "--served-model-name", SERVED_NAME, "--host", HOST, "--port", str(port),
        "--tensor-parallel-size", "2", "--pipeline-parallel-size", "1",
        "--data-parallel-size", "4", "--data-parallel-size-local", "4", "--api-server-count", "1",
        "--trust-remote-code", "--gpu-memory-utilization", "0.95", "--max-num-seqs", "32",
        "--max-model-len", "262144",
        "--enable-prefix-caching", "--enable-chunked-prefill",
        "--enable-auto-tool-choice", "--tool-call-parser", "qwen3_coder", "--reasoning-parser", "nemotron_v3",
        "--kv-cache-dtype", "fp8", "--mamba-cache-mode", "align",
        "--model-loader-extra-config", '{"enable_multithread_load": true, "num_threads": 96}',
        "--scheduler-cls", SCHEDULER_QUALNAME,
    ]


def flag_map(argv: list[str]) -> dict[str, object]:
    """``{flag: value or True}``; a leading positional becomes ``<model>``."""
    out: dict[str, object] = {}
    i = 0
    if argv and not argv[0].startswith("--"):
        out["<model>"] = argv[0]
        i = 1
    while i < len(argv):
        flag = argv[i]
        if not flag.startswith("--") or flag in out:
            raise ValueError(f"unexpected or repeated token {flag!r}")
        if flag in BOOLEAN_FLAGS:
            out[flag] = True
            i += 1
            continue
        if i + 1 >= len(argv):
            raise ValueError(f"{flag} has no value")
        out[flag] = argv[i + 1]
        i += 2
    return out


def flag_diff(reference: list[str], judge: list[str]) -> dict[str, tuple]:
    a, b = flag_map(reference), flag_map(judge)
    return {k: (a.get(k), b.get(k)) for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)}


def check_flags(argv: list[str]) -> list[str]:
    """Problems of ``argv`` against the reference and the exception list."""
    problems = []
    try:
        diff = flag_diff(reference_argv(), argv)
    except ValueError as error:
        return [f"unparseable argv: {error}"]
    for flag, (ref, got) in diff.items():
        if flag not in EXCEPTIONS:
            problems.append(f"{flag}: reference {ref!r}, judge {got!r}")
            continue
        want_ref, want_got = EXCEPTIONS[flag]
        if ref != want_ref:
            problems.append(f"{flag}: reference value {ref!r} is not the stated {want_ref!r}")
        if flag == "--model":
            if not isinstance(got, str) or not got.startswith("/"):
                problems.append("--model must be an absolute directory")
        elif got != want_got:
            problems.append(f"{flag}: judge value {got!r} is not the stated {want_got!r}")
    for flag in EXCEPTIONS:
        if flag not in diff:
            problems.append(f"{flag}: stated exception missing")
    return problems


# ---------------------------------------------------------------- pins


def vllm_root() -> Path:
    """Directory that holds the ``vllm`` package, found without importing it."""
    spec = importlib.util.find_spec("vllm")
    if spec is None or not spec.submodule_search_locations:
        raise ServeInfrastructure("vllm is not installed in this interpreter")
    return Path(list(spec.submodule_search_locations)[0]).parent


def installed_vllm_version() -> str | None:
    import importlib.metadata

    try:
        return importlib.metadata.version("vllm")
    except importlib.metadata.PackageNotFoundError:
        return None


def verify_pins(root: Path | None = None, version: str | None = None) -> dict[str, str]:
    """Check the vLLM version and file hashes; returns {path: sha256}.

    Without arguments it checks the vLLM installed in this interpreter.
    """
    if root is None:
        root = vllm_root()
        version = installed_vllm_version()
    root = Path(root)
    if version != VLLM_VERSION:
        raise ServeInfrastructure(f"vllm {version!r} installed, {VLLM_VERSION} required")
    seen = {}
    for rel, want in VLLM_PINS.items():
        path = root / rel
        try:
            got = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as error:
            raise ServeInfrastructure(f"pinned vLLM file missing: {rel}") from error
        if got != want:
            raise ServeInfrastructure(f"pinned vLLM file drifted: {rel}")
        seen[rel] = got
    return seen


# ---------------------------------------------------------------- identity map


def install_identity_map(output_processor_cls, fd: int):
    """Wrap ``OutputProcessor.add_request`` to append ``{"map", "id"}`` lines.

    One line per new internal request id: the internal id (external id plus a
    random suffix, ``InputProcessor.assign_request_id``) and the external id
    (``chatcmpl-<X-Request-Id>`` for chat completions).
    """
    original = output_processor_cls.add_request

    def add_request(self, request, *args, **kwargs):
        new = request.request_id not in self.request_states
        result = original(self, request, *args, **kwargs)
        if new:
            state = self.request_states.get(request.request_id)
            if state is not None:
                raw = (json.dumps({"map": request.request_id, "id": state.external_req_id},
                                  separators=(",", ":"), sort_keys=True) + "\n").encode()
                view = memoryview(raw)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise RuntimeError("identity map write made no progress")
                    view = view[written:]
        return result

    add_request.__wrapped__ = original
    output_processor_cls.add_request = add_request
    return original


def open_identity_file(ledger_dir: str) -> int:
    path = os.path.join(ledger_dir, IDENTITY_FILE)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags, 0o600)
    header = json.dumps({"api": {"format": 1, "pid": os.getpid()}}, separators=(",", ":"), sort_keys=True)
    os.write(fd, (header + "\n").encode())
    return fd


# ---------------------------------------------------------------- environment and process


def serve_env(base: dict, ledger_dir: str, scratch: str, devices: list[str]) -> dict:
    env = {k: v for k, v in base.items() if not k.startswith(DROPPED_PREFIXES)}
    scratch = str(scratch)
    env.update({
        "CUDA_VISIBLE_DEVICES": ",".join(devices),
        "VLLM_HOST_IP": HOST,
        "NCCL_SOCKET_IFNAME": "lo",
        "GLOO_SOCKET_IFNAME": "lo",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_HOME": os.path.join(scratch, "hf"),
        "XDG_CACHE_HOME": os.path.join(scratch, "cache"),
        "TMPDIR": os.path.join(scratch, "tmp"),
        "TRITON_CACHE_DIR": os.path.join(scratch, "triton"),
        "TORCHINDUCTOR_CACHE_DIR": os.path.join(scratch, "inductor"),
        "FLASHINFER_WORKSPACE_BASE": os.path.join(scratch, "flashinfer"),
        "VLLM_NO_USAGE_STATS": "1",
        "DO_NOT_TRACK": "1",
        LEDGER_ENV: str(ledger_dir),
    })
    return env


def visible_devices(environ: dict | None = None) -> list[str]:
    value = (os.environ if environ is None else environ).get("CUDA_VISIBLE_DEVICES", "0,1,2,3,4,5,6,7")
    devices = [d for d in value.split(",") if d != ""]
    if len(devices) != 8 or len(set(devices)) != 8:
        raise ServeInfrastructure("TP2 x DP4 needs exactly eight distinct visible GPUs")
    return devices


_METRIC_RE = re.compile(r"^(vllm:num_requests_(?:running|waiting))(?:\{[^}]*\})?\s+(\S+)")


def parse_queue_metrics(text: str) -> dict[str, float]:
    """Sum of ``vllm:num_requests_running`` and ``..._waiting`` over engines."""
    sums: dict[str, float] = {}
    for line in text.splitlines():
        match = _METRIC_RE.match(line)
        if match:
            sums[match.group(1)] = sums.get(match.group(1), 0.0) + float(match.group(2))
    return {"running": sums.get("vllm:num_requests_running"), "waiting": sums.get("vllm:num_requests_waiting")}


def http_get(url: str, timeout: float = 5.0) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as reply:
            return reply.status, reply.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


class ServeProcess:
    """One ``vllm serve`` process on 127.0.0.1 for one Judge round."""

    def __init__(self, model_dir: str, scratch: str, *, port: int = PORT, python: str = SERVE_PYTHON,
                 script: str | None = None, tokenizer: str = BASE_TOKENIZER, devices: list[str] | None = None,
                 base_env: dict | None = None):
        self.model_dir = str(model_dir)
        self.scratch = Path(scratch)
        self.port = int(port)
        self.python = python
        self.script = str(script or (HERE / "serve.py"))
        self.tokenizer = tokenizer
        self.devices = devices
        self.base_env = dict(os.environ if base_env is None else base_env)
        self.ledger_dir = self.scratch / "ledger"
        self.log_path = self.scratch / "serve.log"
        self.proc: subprocess.Popen | None = None
        self._log = None

    @property
    def url(self) -> str:
        return f"http://{HOST}:{self.port}"

    def argv(self) -> list[str]:
        return [self.python, "-I", self.script, *judge_argv(self.model_dir, self.tokenizer, self.port)]

    def start(self) -> None:
        devices = self.devices if self.devices is not None else visible_devices(self.base_env)
        self.scratch.mkdir(parents=True, exist_ok=True)
        os.mkdir(self.ledger_dir, 0o700)
        for sub in ("hf", "cache", "tmp", "triton", "inductor", "flashinfer"):
            (self.scratch / sub).mkdir(exist_ok=True)
        env = serve_env(self.base_env, str(self.ledger_dir), str(self.scratch), devices)
        self._log = open(self.log_path, "ab")
        self.proc = subprocess.Popen(self.argv(), env=env, stdin=subprocess.DEVNULL, stdout=self._log,
                                     stderr=subprocess.STDOUT, start_new_session=True)

    def wait_ready(self, timeout: float = READY_SECONDS, poll: float = 1.0) -> float:
        start = time.monotonic()
        while True:
            if self.proc is None or self.proc.poll() is not None:
                raise ServeInfrastructure("vLLM serving exited during startup; see the private serve log")
            try:
                status, _ = http_get(self.url + "/health", timeout=5.0)
                if status == 200:
                    return time.monotonic() - start
            except (OSError, urllib.error.URLError):
                pass
            if time.monotonic() - start >= timeout:
                raise ServeInfrastructure("vLLM serving did not become ready in time")
            time.sleep(poll)

    def queue_metrics(self) -> dict[str, float]:
        status, body = http_get(self.url + "/metrics", timeout=5.0)
        if status != 200:
            raise ServeInfrastructure(f"/metrics returned {status}")
        return parse_queue_metrics(body.decode("utf-8", "replace"))

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self, grace: float = 30.0) -> list[str]:
        """Stop the process group; returns problems (empty when clean)."""
        problems: list[str] = []
        if self.proc is None:
            return problems
        pgid = self.proc.pid
        for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 10.0)):
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                pass
            try:
                self.proc.wait(timeout=wait)
            except subprocess.TimeoutExpired:
                continue
        if self.proc.poll() is None:
            problems.append("serve process did not exit")
        if Path("/proc").is_dir():
            deadline = time.monotonic() + 5.0
            while True:
                live = _group_members(pgid)
                if not live or time.monotonic() > deadline:
                    break
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                time.sleep(0.05)
            if live:
                problems.append(f"{len(live)} serving descendants still alive")
        if self._log is not None:
            self._log.close()
            self._log = None
        return problems


def _group_members(pgid: int) -> list[int]:
    live = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue
        if fields[0] != "Z" and int(fields[2]) == pgid:
            live.append(int(entry.name))
    return live


# ---------------------------------------------------------------- hook check (serve venv only)


def _src(obj) -> str:
    import inspect

    return inspect.getsource(obj)


def _params(func) -> list[str]:
    import inspect

    return list(inspect.signature(func).parameters)


def _serve_parser():
    from vllm.entrypoints.cli.serve import ServeSubcommand
    from vllm.utils.argparse_utils import FlexibleArgumentParser

    parser = FlexibleArgumentParser(description="d153 check")
    subparsers = parser.add_subparsers(required=False, dest="subparser")
    command = ServeSubcommand()
    command.subparser_init(subparsers).set_defaults(dispatch_function=command.cmd)
    return parser, command


def _parse(argv: list[str]):
    parser, command = _serve_parser()
    args = parser.parse_args(["serve", *argv])
    command.validate(args)
    return args


@contextlib.contextmanager
def paths_as_given(module):
    """While active, ``module.get_model_path`` returns the model or tokenizer
    it is given unchanged and records each call as ``(name, revision)``.

    vLLM's ``EngineArgs.__post_init__`` resolves the model and the tokenizer
    through ``get_model_path`` when ``HF_HUB_OFFLINE`` is set (the Judge's
    serve environment sets it). For an existing local directory the real
    function returns it unchanged, which is the served case: the merged
    candidate and ``/opt/assets/lightning`` are local directories. The parse
    check names a candidate directory that does not exist and the reference
    hub id, which has no local snapshot, so without this stand in the check
    fails offline although no flag differs. The original is restored on exit,
    also after an error."""
    calls: list[tuple[str, object]] = []
    real = module.get_model_path

    def as_given(model, revision=None):
        calls.append((str(model), revision))
        return model

    module.get_model_path = as_given
    try:
        yield calls
    finally:
        module.get_model_path = real


def check_hooks() -> dict:
    """Check every vLLM hook point the ledger uses; imports only, no engine."""
    report: dict = {"vllm": None, "checks": {}, "ok": False}
    checks = report["checks"]

    def check(name, func):
        try:
            value = func()
            checks[name] = {"ok": True, **({"value": value} if value is not None else {})}
        except Exception as error:  # noqa: BLE001, every failure is reported
            checks[name] = {"ok": False, "error": f"{type(error).__name__}: {error}"}

    import importlib.metadata

    report["vllm"] = importlib.metadata.version("vllm")
    check("pins", lambda: len(verify_pins()))

    def scheduler_cls():
        from vllm.config.scheduler import SchedulerConfig
        from vllm.utils.import_utils import resolve_obj_by_qualname
        from vllm.v1.core.sched.async_scheduler import AsyncScheduler
        from vllm.v1.core.sched.scheduler import Scheduler

        source = _src(SchedulerConfig.get_scheduler_cls)
        assert "resolve_obj_by_qualname(self.scheduler_cls)" in source
        assert "return AsyncScheduler" in source and "if self.async_scheduling:" in source
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        cls = resolve_obj_by_qualname(SCHEDULER_QUALNAME)
        assert issubclass(cls, AsyncScheduler) and cls.__mro__[2] is AsyncScheduler
        for name in ("update_from_output", "finish_requests", "shutdown"):
            assert name not in AsyncScheduler.__dict__, f"AsyncScheduler overrides {name}"
            assert name in Scheduler.__dict__
        assert _params(Scheduler.update_from_output) == ["self", "scheduler_output", "model_runner_output"]
        assert _params(Scheduler.finish_requests) == ["self", "request_ids", "finished_status"]
        assert "return valid_requests" in _src(Scheduler.finish_requests)
        return cls.__mro__[1].__name__ + " over " + cls.__mro__[2].__name__

    check("scheduler_cls hook", scheduler_cls)

    def scheduler_cli():
        from vllm.engine.arg_utils import EngineArgs

        assert "--scheduler-cls" in _src(EngineArgs.add_cli_args)

    check("--scheduler-cls flag", scheduler_cli)

    def engine_core():
        from vllm.v1.engine.core import EngineCore

        init = _src(EngineCore.__init__)
        assert "vllm_config.scheduler_config.get_scheduler_cls()" in init
        assert "vllm_config=vllm_config," in init
        assert "self.scheduler.finish_requests(request_ids, RequestStatus.FINISHED_ABORTED)" in _src(
            EngineCore.abort_requests)
        assert "self.scheduler.update_from_output(" in _src(EngineCore.step)
        assert "self.scheduler.update_from_output(" in _src(EngineCore.step_with_batch_queue)

    check("engine core calls", engine_core)

    def outputs():
        from vllm.v1.engine import EngineCoreOutput, EngineCoreOutputs

        fields = EngineCoreOutput.__struct_fields__
        assert {"request_id", "new_token_ids", "finish_reason"} <= set(fields)
        assert "outputs" in EngineCoreOutputs.__struct_fields__
        return list(fields[:3])

    check("EngineCoreOutput fields", outputs)

    def async_default():
        from vllm.v1.executor.multiproc_executor import MultiprocExecutor
        import vllm.envs as envs

        assert MultiprocExecutor.supports_async_scheduling() is True
        ray_v2 = (vllm_root() / "vllm/v1/executor/ray_executor_v2.py").read_text()
        assert "class RayExecutorV2(MultiprocExecutor):" in ray_v2
        env_src = (vllm_root() / "vllm/envs.py").read_text()
        assert 'int(os.getenv("VLLM_USE_RAY_V2_EXECUTOR_BACKEND", "1"))' in env_src
        assert envs.VLLM_USE_RAY_V2_EXECUTOR_BACKEND in (True, False)
        from vllm.config.vllm import VllmConfig

        source = (vllm_root() / "vllm/config/vllm.py").read_text()
        assert "self.scheduler_config.async_scheduling = True" in source
        assert "executor_supports_async_sched = executor_class.supports_async_scheduling()" in source
        assert VllmConfig is not None
        return "AsyncScheduler for mp and Ray V2 executors"

    check("stock scheduler is AsyncScheduler", async_default)

    def output_processor():
        from vllm.v1.engine.output_processor import OutputProcessor, RequestState

        assert _params(OutputProcessor.add_request) == ["self", "request", "prompt", "parent_req",
                                                        "request_index", "queue"]
        source = _src(OutputProcessor.add_request)
        assert "self.request_states[request_id] = req_state" in source
        assert "self.external_req_id = external_req_id" in _src(RequestState.__init__)

    check("OutputProcessor.add_request identity map", output_processor)

    def request_ids():
        from vllm.v1.engine.async_llm import AsyncLLM
        from vllm.v1.engine.input_processor import InputProcessor

        assign = _src(InputProcessor.assign_request_id)
        assert "request.external_req_id = request.request_id" in assign
        assert 'request.request_id = f"{request.external_req_id}-{random_uuid():.8}"' in assign
        add = _src(AsyncLLM.add_request)
        assert add.index("self.input_processor.process_inputs(") < add.index(
            "self.input_processor.assign_request_id(request)") < add.index("await self._add_request(")
        inner = _src(AsyncLLM._add_request)
        assert inner.index("self.output_processor.add_request(") < inner.index(
            "await self.engine_core.add_request_async(request)")
        gen = _src(AsyncLLM.generate)
        assert "except (asyncio.CancelledError, GeneratorExit):" in gen
        assert "await self.abort(q.request_id, internal=True)" in gen

    check("internal request ids and abort on cancel", request_ids)

    def x_request_id():
        from vllm.entrypoints.openai.chat_completion.serving import OpenAIServingChat
        from vllm.entrypoints.serve.engine.serving import BaseServing

        assert 'raw_request.headers.get("X-Request-Id")' in _src(BaseServing._base_request_id)
        assert "self._create_chat_completion(request, raw_request)" in _src(OpenAIServingChat.create_chat_completion)
        chat = _src(OpenAIServingChat._create_chat_completion)
        assert 'f"chatcmpl-{self._base_request_id(raw_request, request.request_id)}"' in chat
        assert "request_id if len(engine_inputs) == 1" in chat
        return "chatcmpl-<X-Request-Id>"

    check("request id from x-request-id", x_request_id)

    def dp_rank_header():
        from vllm.entrypoints.generate.base.serving import GenerateBaseServing
        from vllm.entrypoints.openai.chat_completion.serving import OpenAIServingChat

        assert 'raw_request.headers.get("X-data-parallel-rank")' in _src(GenerateBaseServing._get_data_parallel_rank)
        chat = _src(OpenAIServingChat._create_chat_completion)
        assert "data_parallel_rank = self._get_data_parallel_rank(raw_request)" in chat
        assert "data_parallel_rank=data_parallel_rank," in chat
        return "x-data-parallel-rank"

    check("x-data-parallel-rank header name", dp_rank_header)

    def disconnect():
        router = (vllm_root() / "vllm/entrypoints/openai/chat_completion/api_router.py").read_text()
        assert "@with_cancellation\n@load_aware_call\nasync def create_chat_completion(" in router
        from vllm.entrypoints.serve.utils.api_utils import with_cancellation

        source = _src(with_cancellation)
        assert "return_when=asyncio.FIRST_COMPLETED" in source and "task.cancel()" in source

    check("client disconnect aborts non streaming chat", disconnect)

    def single_api_server():
        from vllm.entrypoints.cli.serve import ServeSubcommand

        source = _src(ServeSubcommand.cmd)
        assert "# Single API server (this process).\n            args.api_server_count = None\n" \
               "            uvloop.run(run_server(args))" in source

    check("one API server runs in process", single_api_server)

    def metrics():
        source = (vllm_root() / "vllm/v1/metrics/loggers.py").read_text()
        assert 'name="vllm:num_requests_running"' in source and 'name="vllm:num_requests_waiting"' in source

    check("queue metric names", metrics)

    def cli_parse():
        from vllm import platforms

        platform = type(platforms.current_platform).__name__
        if not platforms.current_platform.device_type:
            # No GPU on this host: parse with the CPU platform, as vLLM's own
            # bench command does; both argv parse under the same platform.
            from vllm.platforms.cpu import CpuPlatform

            platforms.current_platform = CpuPlatform()
            platform = "CpuPlatform (stand in, no GPU here)"
        reference = _parse(reference_argv())
        judge = _parse(judge_argv("/opt/d153/candidate-check", BASE_TOKENIZER, PORT))
        a, b = vars(reference), vars(judge)
        diff = sorted(k for k in set(a) | set(b) if k != "dispatch_function" and a.get(k) != b.get(k))
        expected = sorted(["model_tag", "tokenizer", "host", "data_parallel_size", "data_parallel_size_local",
                           "data_parallel_backend", "scheduler_cls"])
        assert diff == expected, diff
        assert b["model_tag"] == "/opt/d153/candidate-check" and a["model_tag"] == SERVED_NAME
        assert b["async_scheduling"] is None and a["async_scheduling"] is None
        assert b["generation_config"] == a["generation_config"]
        assert b["max_num_batched_tokens"] is None and b["max_num_seqs"] == 32 and b["max_model_len"] == 262144
        assert b["mamba_cache_mode"] == "align" and b["kv_cache_dtype"] == "fp8"
        assert b["api_server_count"] == 1 and b["data_parallel_backend"] == "mp"
        assert b["model_loader_extra_config"] == {"enable_multithread_load": True, "num_threads": 96}
        import huggingface_hub.constants
        from vllm.engine import arg_utils
        from vllm.engine.arg_utils import AsyncEngineArgs, EngineArgs

        # Under HF_HUB_OFFLINE the engine arguments resolve the model and the
        # tokenizer through arg_utils.get_model_path (paths_as_given). The
        # stand in is used only after checking that this is the one offline
        # step and that the real function keeps an existing directory as is.
        post_init = _src(EngineArgs.__post_init__)
        assert "if huggingface_hub.constants.HF_HUB_OFFLINE:" in post_init
        assert "self.model = get_model_path(self.model, self.revision)" in post_init
        assert "self.tokenizer = get_model_path(self.tokenizer, self.tokenizer_revision)" in post_init
        assert post_init.count("get_model_path(") == 2
        assert EngineArgs.__post_init__.__globals__ is vars(arg_utils)
        assert "if os.path.exists(model):\n        return model\n" in _src(arg_utils.get_model_path)
        real = arg_utils.get_model_path
        assert real(str(HERE)) == str(HERE)
        offline = bool(huggingface_hub.constants.HF_HUB_OFFLINE)
        for args in (reference, judge):
            args.model = args.model_tag
        with paths_as_given(arg_utils) as resolved:
            ea, eb = vars(AsyncEngineArgs.from_cli_args(reference)), vars(AsyncEngineArgs.from_cli_args(judge))
        assert arg_utils.get_model_path is real
        expected_calls = [(SERVED_NAME, None), ("/opt/d153/candidate-check", None), (BASE_TOKENIZER, None)]
        assert resolved == (expected_calls if offline else []), resolved
        ediff = sorted(k for k in set(ea) | set(eb) if ea.get(k) != eb.get(k))
        eexpected = sorted(["model", "tokenizer", "data_parallel_size", "data_parallel_size_local",
                            "data_parallel_backend", "scheduler_cls"])
        assert ediff == eexpected, ediff
        assert ea["model"] == SERVED_NAME and eb["model"] == "/opt/d153/candidate-check"
        assert ea["tokenizer"] is None and eb["tokenizer"] == BASE_TOKENIZER
        return {"namespace_diff": diff, "engine_args_diff": ediff, "platform": platform, "hub_offline": offline,
                "offline_resolution": [name for name, _ in resolved]}

    check("vllm serve parse equals reference except exceptions", cli_parse)

    def flags():
        problems = check_flags(judge_argv("/opt/d153/candidate-check"))
        assert not problems, problems

    check("flag map", flags)
    report["ok"] = all(item["ok"] for item in checks.values())
    return report


# ---------------------------------------------------------------- entry


def _model_from(argv: list[str]) -> str:
    try:
        return argv[argv.index("--model") + 1]
    except (ValueError, IndexError):
        raise ServeInfrastructure("--model is required") from None


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    sys.dont_write_bytecode = True
    if argv[:1] == ["--check-hooks"]:
        report = check_hooks()
        # vLLM logs to stdout; the report is the one line with this marker.
        print(REPORT_MARKER + json.dumps(report, sort_keys=True, default=str), flush=True)
        return 0 if report["ok"] else 1
    model = _model_from(argv)
    port = int(argv[argv.index("--port") + 1]) if "--port" in argv else PORT
    tokenizer = argv[argv.index("--tokenizer") + 1] if "--tokenizer" in argv else BASE_TOKENIZER
    if argv != judge_argv(model, tokenizer, port) or tokenizer != BASE_TOKENIZER:
        raise ServeInfrastructure("serve argv differs from the fixed Judge argv")
    problems = check_flags(argv)
    if problems:
        raise ServeInfrastructure("; ".join(problems))
    if os.environ.get("VLLM_HOST_IP") != HOST:
        raise ServeInfrastructure("VLLM_HOST_IP must be 127.0.0.1")
    ledger_dir = os.environ.get(LEDGER_ENV, "")
    if not ledger_dir or not os.path.isdir(ledger_dir):
        raise ServeInfrastructure(f"{LEDGER_ENV} must name an existing directory")
    verify_pins()
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    fd = open_identity_file(ledger_dir)
    from vllm.v1.engine.output_processor import OutputProcessor

    install_identity_map(OutputProcessor, fd)
    sys.argv = ["vllm", "serve", *argv]
    from vllm.entrypoints.cli.main import main as vllm_main

    vllm_main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
