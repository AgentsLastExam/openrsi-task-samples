#!/usr/bin/env python3
"""Native build of the operator stub agent (setup/calibration-agent/codex).

The bundled RSI-Harness (ede1e7c; since 4e59f4e) copies the Agent CLI it finds on PATH into
Work only when that file is a native binary: a file that starts with ``#!``
is refused as a script launcher (``cluster/bluevela/adapter.py``
``_native_agent_binary``; harness 6ff60ae copied any file). The stub agent
is a bash script with an embedded Python program, so stub runs (the gate,
the raw baseline, the pilot fast rehearsal, the released calibration, the
control and the FINAL) need it wrapped in a native launcher.

This tool writes a small C program that holds the stub script's bytes and,
when run, executes ``/bin/bash -c <stub> codex <arguments>``: the stub runs
exactly as if it were invoked as ``codex`` (``$0`` is ``codex``, the
arguments are passed unchanged; Work's image has /bin/bash and python3, as
the stub needs). ``codex --d153-stub-source`` prints the embedded script, so
``setup/prepare.py launch-check`` can check that the build holds the stub of
this checkout byte for byte. Everything else is the stub's own behavior.

  python3 setup/stub_native.py --out DIR [--cc CC] [--no-static]

writes DIR/codex (mode 755), DIR/codex.c and DIR/stub-native.json (the
stub's sha256, the compiler command and the checks below). DIR must be
outside this repository: a run freezes the task directory it is launched
from, and a binary there would become part of it. Stub runs then put DIR
first on PATH (``D153_STUB_DIR=DIR`` for setup/prepare.py).

The build is static by default (``cc -static``), so the binary does not
depend on the C library of the submit host or the task image; a site whose
compiler has no static C library can pass a cross compiler, for example
``--cc "zig cc -target x86_64-linux-musl"``, or ``--no-static`` when the
task image's C library is the submit host's or newer (INFERRED: a dynamic
glibc binary runs on the same or a newer glibc). After the build the tool
runs ``DIR/codex --version`` and ``DIR/codex --d153-stub-source`` on this
host and refuses a build whose output differs from the stub.

Only the standard library is used.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

TASK = Path(__file__).resolve().parents[1]
REPO = TASK.parent
STUB = TASK / "setup" / "calibration-agent" / "codex"
NAME = "codex"
SOURCE_FLAG = "--d153-stub-source"
VERSION_LINE = "codex-cli 0.0.1"  # the stub's "codex --version" (setup/prepare.py STUB_VERSION_LINE)
BASH = "/bin/bash"
# Linux limits one argument to 32 pages (MAX_ARG_STRLEN, 131072 bytes); the
# stub travels as the argument of bash -c, so it must stay well below that.
MAX_STUB_BYTES = 100_000
RECORD = "stub-native.json"


class BuildError(Exception):
    pass


def c_source(stub: bytes) -> str:
    """The launcher: the stub's bytes as an array, run as bash -c."""
    if len(stub) > MAX_STUB_BYTES:
        raise BuildError(f"the stub is {len(stub)} bytes, more than {MAX_STUB_BYTES} for one bash -c argument")
    if b"\0" in stub:
        raise BuildError("the stub holds a NUL byte, which no argument can carry")
    rows = []
    for start in range(0, len(stub), 16):
        rows.append("    " + ", ".join(f"0x{b:02x}" for b in stub[start:start + 16]) + ",")
    digest = hashlib.sha256(stub).hexdigest()
    return f"""/* d153 operator stub agent, native launcher (setup/stub_native.py).
 * Holds setup/calibration-agent/codex (sha256 {digest}) and runs it as
 * {BASH} -c <stub> {NAME} <arguments>; {SOURCE_FLAG} prints the stub. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static const unsigned char stub[] = {{
{chr(10).join(rows)}
    0x00
}};

int main(int argc, char **argv) {{
    size_t size = sizeof(stub) - 1;
    if (argc == 2 && strcmp(argv[1], "{SOURCE_FLAG}") == 0) {{
        return fwrite(stub, 1, size, stdout) == size && fflush(stdout) == 0 ? 0 : 1;
    }}
    char **args = calloc((size_t)argc + 4, sizeof(char *));
    if (args == NULL) {{
        perror("codex stub launcher");
        return 127;
    }}
    args[0] = "{NAME}";
    args[1] = "-c";
    args[2] = (char *)stub;
    args[3] = "{NAME}";
    for (int i = 1; i < argc; i++) {{
        args[3 + i] = argv[i];
    }}
    execv("{BASH}", args);
    perror("codex stub launcher: {BASH}");
    return 127;
}}
"""


def inside(path: Path, root: Path) -> bool:
    path, root = path.resolve(), root.resolve()
    return path == root or root in path.parents


def run(argv: list[str], **options) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, check=False, **options)


def build(out: Path, cc: str = "cc", static: bool = True, stub_path: Path = STUB, repo: Path = REPO) -> dict:
    """Write and compile the launcher into ``out``; check it; return the record."""
    if inside(out, repo):
        raise BuildError(f"{out} is inside the repository {repo}: build the native stub outside it")
    stub = stub_path.read_bytes()
    if not stub.startswith(b"#!/bin/bash\n"):
        raise BuildError(f"{stub_path} is not the bash stub agent")
    out.mkdir(parents=True, exist_ok=True)
    source = out / f"{NAME}.c"
    source.write_text(c_source(stub))
    with tempfile.TemporaryDirectory(dir=out, prefix=".build-") as scratch:
        target = Path(scratch) / NAME
        command = [*shlex.split(cc), "-Os", *(["-static"] if static else []), "-o", str(target), str(source)]
        try:
            proc = run(command, text=True)
        except OSError as error:
            raise BuildError(f"the compiler {cc!r} did not run: {error}") from None
        if proc.returncode != 0:
            raise BuildError(f"{' '.join(command)} failed: {(proc.stderr or proc.stdout).strip()[-800:]}")
        check(target, stub)
        os.chmod(target, 0o755)
        os.replace(target, out / NAME)
    record = {
        "format": 1,
        "stub": "setup/calibration-agent/codex",
        "stub_sha256": hashlib.sha256(stub).hexdigest(),
        "binary_sha256": hashlib.sha256((out / NAME).read_bytes()).hexdigest(),
        "compiler": " ".join(shlex.quote(c) for c in command[:-3]),
        "static": static,
        "checked": {"version": VERSION_LINE, "source": "byte equal to the stub"},
    }
    (out / RECORD).write_text(json.dumps(record, indent=2) + "\n")
    return record


def check(binary: Path, stub: bytes) -> None:
    """The build is native, prints the stub's version and holds the stub."""
    head = binary.read_bytes()[:2]
    if head == b"#!":
        raise BuildError(f"{binary} starts with #!: the harness refuses a script launcher")
    version = run([str(binary), "--version"], text=True)
    if version.returncode != 0 or version.stdout.strip() != VERSION_LINE:
        raise BuildError(f"{binary} --version printed {version.stdout.strip()!r} (exit {version.returncode}), "
                         f"not {VERSION_LINE!r}")
    source = run([str(binary), SOURCE_FLAG])
    if source.returncode != 0 or source.stdout != stub:
        raise BuildError(f"{binary} {SOURCE_FLAG} differs from the stub")


def verify(directory: Path, stub_path: Path = STUB) -> list[str]:
    """Problems of the native stub in ``directory`` against this checkout's stub (empty when none)."""
    binary = directory / NAME
    if not binary.is_file():
        return [f"{binary} is missing: build it with setup/stub_native.py --out {directory}"]
    try:
        check(binary, stub_path.read_bytes())
    except (BuildError, OSError) as error:
        return [str(error)]
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True, help="output directory, outside the repository")
    parser.add_argument("--cc", default=os.environ.get("CC", "cc"), help="C compiler command (default $CC or cc)")
    parser.add_argument("--no-static", action="store_true", help="link dynamically (see the module text)")
    args = parser.parse_args(argv)
    try:
        record = build(args.out, args.cc, not args.no_static)
    except (BuildError, OSError) as error:
        print(f"stub_native: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"status": "built", "path": str(args.out / NAME), **record}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
