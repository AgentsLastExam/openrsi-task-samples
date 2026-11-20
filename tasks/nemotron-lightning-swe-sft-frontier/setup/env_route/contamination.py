"""The 13 word contamination rule (AutoEnvScaling's, from Tmax) against both scored benchmarks.

Tokens are the lowercase word tokens of a text (``re.findall(r"\\w+", text.lower())``);
every window of 13 tokens at stride 1 is one n-gram, kept as the first 8
bytes of an unkeyed BLAKE2b of the space joined tokens (AutoEnvScaling's
``validation/contamination.py`` digest). An environment whose
``instruction.md`` shares one window with a held out task is refused.

Held out: the 89 Terminal-Bench 2.1 instructions and the 500 SWE-bench
Verified problem statements (the ``instruction.md`` of every task of
``tests/assets/harbor/terminal-bench-2-1.tar`` and
``tests/assets/harbor/swebench-verified@1.0.tar``). Lines that mention a canary
are dropped on the held out side only (AutoEnvScaling drops them on both
sides); on the environment's side the canary step has already stripped the
leading canary block and refused any other canary line.

What Work sees of a refusal is the number of shared windows and the
benchmark; the matched words and the held out task stay operator side, so
the route never shows a held out text to Work or to the proposer.
"""
from __future__ import annotations

import hashlib
import re
import tarfile
from dataclasses import dataclass, field
from pathlib import Path

N = 13
TOKEN = re.compile(r"\w+")
CANARY = re.compile(r"canary", re.IGNORECASE)
BENCHMARKS = {"tb21": "Terminal-Bench 2.1", "swe": "SWE-bench Verified"}


def tokens(text, drop_canary_lines=False):
    if drop_canary_lines:
        text = "\n".join(line for line in text.splitlines() if not CANARY.search(line))
    return TOKEN.findall(text.lower())


def digest(window):
    return int.from_bytes(hashlib.blake2b(" ".join(window).encode(), digest_size=8).digest(), "big")


def windows(toks, n=N):
    return {digest(toks[i:i + n]) for i in range(len(toks) - n + 1)}


def instructions_from_tar(path):
    """{task name: instruction text} of every <task>/instruction.md in a Harbor dataset tar."""
    out = {}
    with tarfile.open(path) as tar:
        for member in tar.getmembers():
            parts = member.name.strip("/").split("/")
            if member.isfile() and len(parts) == 2 and parts[1] == "instruction.md":
                out[parts[0]] = tar.extractfile(member).read().decode("utf-8", errors="replace")
    return out


@dataclass
class Finding:
    shared_windows: int = 0
    benchmarks: list[str] = field(default_factory=list)
    tasks: list[str] = field(default_factory=list)   # operator side only
    words: list[str] = field(default_factory=list)   # operator side only

    @property
    def passed(self):
        return self.shared_windows == 0

    def public(self):
        return {"passed": self.passed, "shared_windows": self.shared_windows,
                "benchmarks": [BENCHMARKS[b] for b in self.benchmarks]}

    def operator(self):
        return {**self.public(), "tasks": self.tasks[:20], "words": self.words[:5]}


class HeldOut:
    """The held out n-gram index: digest -> {(benchmark key, task name)}."""

    def __init__(self, sources, n=N):
        self.n = n
        self.index = {}
        self.counts = {}
        for key, instructions in sources.items():
            self.counts[key] = len(instructions)
            for name, text in instructions.items():
                for value in windows(tokens(text, drop_canary_lines=True), n):
                    self.index.setdefault(value, set()).add((key, name))
        values = b"".join(v.to_bytes(8, "big") for v in sorted(self.index))
        self.sha256 = hashlib.sha256(values).hexdigest()

    @classmethod
    def from_tars(cls, tb21_tar, swe_tar, n=N):
        return cls({"tb21": instructions_from_tar(tb21_tar), "swe": instructions_from_tar(swe_tar)}, n)

    def describe(self):
        return {"n": self.n, "heldout_tasks": dict(self.counts), "windows": len(self.index), "index_sha256": self.sha256}

    def check(self, text):
        toks = tokens(text)
        found = Finding()
        hits = set()
        for i in range(len(toks) - self.n + 1):
            window = toks[i:i + self.n]
            value = digest(window)
            if value in self.index:
                found.shared_windows += 1
                hits |= self.index[value]
                if len(found.words) < 5:
                    found.words.append(" ".join(window))
        found.benchmarks = sorted({b for b, _ in hits})
        found.tasks = sorted(f"{b}:{t}" for b, t in hits)
        return found


def check_tree(heldout, root):
    path = Path(root) / "instruction.md"
    if not path.is_file():
        return None
    return heldout.check(path.read_text(encoding="utf-8", errors="replace"))
