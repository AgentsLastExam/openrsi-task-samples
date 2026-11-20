"""The d153 screens on every file of an environment, with the Judge's own code (tests/integrity.py).

Run after the canary step, on the stripped tree, as for generated samples:

* the deterministic screens of ``integrity.Screens`` on every text file:
  benchmark instance ids, the shared canaries, the identifiers and URLs of
  the 12 SWE-bench Verified repositories and their diff paths, and, for
  ``instruction.md`` (read as a task statement), the Terminal-Bench 2.1 task
  names;
* the protected n-gram rules P and F of the Judge's keyed table
  (``tests/assets/protected-shingles.bin``, operator side only) on every text
  file, normalized and winnowed as the Judge does;
* the Work agent's own route text: the complete fingerprint log of the agent
  route (the gateway's ``logs/agent-fps.bin``, read again at every admission)
  against the unkeyed fingerprints of every text file, refused at the
  table's ``agent_min_hits`` (6 without a table), as the Judge checks a
  generated sample;
* a canary GUID in any file, binary files included;
* a file that is not UTF-8 text is not skipped: ``expand.py`` decodes UTF-16
  and UTF-32, decompresses streams and opens archives (their members and
  member names), reads other binaries without their NUL bytes, and all of the
  above runs on what it recovers; a format it cannot open, an expansion past
  its limits or a large opaque binary refuses the file
  (``archive_unreadable``, ``archive_too_large``, ``binary_too_large``) unless
  the operator admitted that exact file by its sha256
  (``admission.unscanned_allow_sha256``); an ``instruction.md`` that is not
  UTF-8 text is refused (``instruction_encoding``), since the 13 word rule
  reads it as UTF-8.

Work sees the file and the rule of a finding, never the protected item or
the matched text.
"""
from __future__ import annotations

import array
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

from . import expand, tree

TASK_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_INTEGRITY = TASK_ROOT / "tests" / "integrity.py"
DEFAULT_POLICY = TASK_ROOT / "environment" / "data-policy.json"


def load_integrity(path=None):
    path = Path(path or DEFAULT_INTEGRITY)
    spec = importlib.util.spec_from_file_location("d153_envroute_integrity", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_agent_log(path):
    """Sorted unique fingerprints of the agent route log (8 byte little endian values)."""
    values = array.array("Q")
    if path is not None and Path(path).is_file():
        raw = Path(path).read_bytes()
        values.frombytes(raw[:len(raw) - len(raw) % 8])
        if sys.byteorder != "little":
            values.byteswap()
    out = array.array("Q")
    last = None
    for value in sorted(values):
        if value != last:
            out.append(value)
            last = value
    return out


class D153Screens:
    def __init__(self, *, integrity_path=None, policy_path=None, protected_table=None, agent_log=None,
                 unscanned_allow=()):
        self.m = load_integrity(integrity_path)
        self.policy_data = json.loads(Path(policy_path or DEFAULT_POLICY).read_text())
        self.screens = self.m.Screens(self.policy_data)
        self.table = self.m.ProtectedTable.read(protected_table) if protected_table else None
        self.agent_log = Path(agent_log) if agent_log else None
        self.guids = [g.lower() for g in self.policy_data["screens"]["canary_guids"]]
        self.unscanned_allow = frozenset(unscanned_allow)

    def describe(self):
        return {"protected_table": self.table is not None, "agent_log": self.agent_log is not None,
                "agent_min_hits": self.agent_min_hits, "unscanned_allow": len(self.unscanned_allow)}

    @property
    def agent_min_hits(self):
        return self.table.thresholds["agent_min_hits"] if self.table is not None else 6

    def scan_text(self, rel, text, agent):
        m = self.m
        row = {"instruction": text} if rel == "instruction.md" else {}
        findings = [{"file": rel, "rule": r} for r in sorted(set(self.screens.reasons(row, text, native=False)))]
        data = m.normalize(text)
        windows = [data[i:i + m.SHINGLE_K] for i in m.select_windows(data)]
        if self.table is not None and self.table.violates({m.fingerprint(w, self.table.key) for w in windows}):
            findings.append({"file": rel, "rule": "protected_text"})
        if len(agent):
            hits = {fp for fp in (m.fingerprint(w) for w in windows) if m.sorted_contains(agent, fp)}
            if len(hits) >= self.agent_min_hits:
                findings.append({"file": rel, "rule": "agent_text"})
        return findings

    def scan(self, root):
        """Findings [{file, rule}] over every file of the tree (empty: the tree passes)."""
        agent = read_agent_log(self.agent_log)
        findings = []
        for rel, path in tree.files(root):
            text = tree.read_text(path)
            if text is not None:
                findings.extend(self.scan_text(rel, text, agent))
                continue
            findings.extend(self.scan_binary(rel, path.read_bytes(), agent))
        return findings

    def scan_binary(self, rel, data, agent):
        """A file that is not UTF-8 text: canary GUIDs in its bytes, then the screens on what expand.py recovers."""
        rules = {"instruction_encoding"} if rel == "instruction.md" else set()  # the 13 word rule reads UTF-8
        lowered = data.lower()
        if any(g.encode() in lowered for g in self.guids):
            rules.add("canary")
        if hashlib.sha256(data).hexdigest() not in self.unscanned_allow:
            try:
                for text in expand.texts(data):
                    rules.update(f["rule"] for f in self.scan_text(rel, text, agent))
            except expand.Unscannable as exc:
                rules.add(exc.rule)
        return [{"file": rel, "rule": r} for r in sorted(rules)]
