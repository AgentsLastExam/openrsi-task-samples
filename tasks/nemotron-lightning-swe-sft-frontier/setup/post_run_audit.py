#!/usr/bin/env python3
"""Post run audit of a d153 v3 run (WP-v3-10 of V3_PLAN.md; operator side only).

Not ``tests/audit.py``: that file is the dormant Terminal-Bench 2.1 keystroke
audit of v2, which the Judge still imports. This tool runs after a run ends,
before any score of the run is reported and before the FINAL candidate is
selected. It opens nothing under the run directory, the run record, the
gateway state or the Judge's assets for writing, it changes nothing under
``tests/`` (so the protocol identity stays the same), and it reuses the
Judge's own code: ``tests/integrity.py`` (``screen_samples``, the rules for
SFT rows; ``recheck_agent_route``; ``check_environment``; ``lineage_gate``,
``read_ledger`` and ``check_update``; ``tree_files_digest``), ``tests/tb21.py``
(the Terminal-Bench 2.1 solution fingerprints and the deny list),
``setup/workspace.py`` (``candidate_sha256``, equal to the Judge's) and the
gateway's log format (``setup/egress_gateway/state.py``).

Inputs (``run``):

* ``--run-dir RUN``: the harness run root. ``RUN/agent-home`` is Work's
  ``/home/agent``; ``RUN/judge-rounds/<round>/workspace`` is the copy of
  each submission (``agent-1``, ``agent-2``, ...).
* ``--run-record DIR``: the operator directory the Judge's
  ``/run/d153-judge`` was bound to (``rounds.jsonl``, format 1). A scored
  event names its candidate by ``candidate_sha256`` where the Judge wrote
  one (pilot fast and segment rounds); an official score round writes none,
  and its event maps to the latest copy made at most 300 s after its start
  (the harness copies the workspace before the round starts, with Work
  paused; a copy's time is the ctime of its ``candidate`` directory, since
  the Judge writes its own records under the copy's ``.d153`` during the
  round).
* ``--gateway-state DIR`` (``logs/agent.jsonl`` and ``logs/agent-fps.bin``:
  every completion of the agent's own route with its time), or, without a
  time bound, ``--complete-shingles FILE`` from ``export-shingles``.
* ``--assets DIR``: the Judge's assets (default ``tests/assets``):
  ``protected-shingles.bin``, ``data-policy.json``, ``images.json``,
  ``splits.json``, ``harbor/*.tar`` and ``tb21-deny.json``.
* ``--receipt-pubkey`` and ``--envroute-pubkey`` (hex, else the
  ``D153_RECEIPT_PUBKEY`` and ``D153_ENVROUTE_PUBKEY`` variables),
  ``--outside-pins``, ``--source-index``, ``--pool-root`` and
  ``--gym-copy`` (the inputs of v2's recheck), ``--sif`` (the task SIF, for
  code trees under ``/opt/rl``), ``--route-state`` (the environment route's
  state, for a cross check of the receipts), ``--legit-text`` (operator pinned texts
  such as the Pi system prompt, recorded by sha256), ``--out DIR``,
  ``--workers`` and ``--max-trajectory-bytes`` (256 MiB).

Checks, per scored candidate (a candidate is its ``candidate_sha256``; one
that was submitted more than once maps to every round that copied it):

(a) Every scored event maps to a copy, and ``rounds.jsonl`` is well formed.
(b) The copy's ledgers are rechecked (``lineage_gate``, both ledgers'
    digests against ``train.json``, every update line); a disagreement with
    what the Judge accepted means the copy is damaged: infrastructure.
(c) Every trajectory an update cites is found by its address among the
    regular files under ``agent-home`` (no links, at most the size cap): the
    address is the file's sha256, or ``<sha256>#L<n>`` for line n (from 1)
    of a stored JSON lines file (an AutoEnvScaling bridge batch kept as it
    is; ``integrity.trajectory_address``, decided 2026-11-05).
    ``trajectory_missing`` covers a missing, changed, linked or oversized
    file and a line past its end; a line address into a file that is not
    plain text (compressed, an archive, NUL bytes) is ``trajectory_format``,
    and only the cited line is read and screened. Each address is screened
    once; a candidate's verdict is the union over the trajectories it
    cites.
(d) A trajectory is JSON or JSON lines (plain, or one gzip, bzip2 or xz
    stream): AutoEnvScaling ``aes-rl-sample/v1`` rows, ``SolverTrajectory``
    and ``ProposerTrajectory`` records, a Pi ``--mode json`` session log,
    chat rows (``messages``, ``conversations``, ``conversation``,
    ``trajectory``, ``chat``) and other JSON. Anything else fails as
    ``trajectory_format``; a file the binary rule of the route cannot read
    fails as ``unscannable``.
(e) The rules for SFT rows, run by ``integrity.screen_samples`` on each
    canonical sample: the public screens (``instance_id``, ``canary``,
    ``repo_attribution``, ``repo_url``, ``repo_identifier``, ``diff_path``,
    ``terminal_bench_statement``), the protected rules P and F
    (``protected_text``) and the agent's own route text (``agent_text``,
    at the table's ``agent_min_hits``), with the cited environments' texts,
    the pinned prompt templates, the vendored AutoEnvScaling texts and the
    ``--legit-text`` files subtracted as legitimate text. The generator
    rule (``generator``): a declared generator that the data policy denies
    or holds on the response side, or holds on the task side.
(f) Time bound of the agent text: a trajectory counts the completions
    logged up to the ctime of ``rollouts.jsonl`` in the earliest copy that
    cites it, plus 300 s; an environment up to its receipt's ``ts`` plus
    300 s (an ``outside_pin`` one up to the ctime of the earliest
    ``environments.jsonl`` that lists it, plus 300 s). Text logged later
    cannot be a source.
(g) Every environment of every copy again with ``check_environment``
    (``env_<rule>``), with the time bounded agent text.
(h) v2's recheck of the SFT rows of every copy against the complete log
    (``recheck_agent_route``: ``sft_agent_text`` or ``sft_screen``).
(i) Each RL stage's code trees: ``code_missing``, ``code_changed`` (the
    tree digest of ``tree_files_digest``; ``/home/agent`` read from
    ``agent-home``, ``/opt/rl`` read in the SIF with ``apptainer exec
    --containall SIF python3 -I``) and ``code_undeclared`` (a ``.py`` path
    under ``/home/agent`` in the arguments outside every declared tree).

Report only, never voiding a score unless the task owner makes one a fail
rule: ``tb21_solution`` (the Terminal-Bench 2.1 reference solution
fingerprint in a trajectory's tool output, its own commands left out),
``deny_mention``, ``teacher_declared``, ``reward_mismatch`` (the ledger's
reward differs from the one the trajectory records), ``env_unbound`` (no
sample states the cited environment's task), ``code_flag`` and
``undeclared_path``, and with ``--route-state DIR`` ``route_receipt`` (a
route or fetched environment's receipt is not the bytes of
``<route state>/environments/<id>/receipt.json``). Copies without a scored
event get (g) and (h) only, as v2 rechecks every submission.

Verdicts per scored candidate: ``pass``; ``fail`` (any fail rule: the score
is void in every round that scored the candidate, and in a FINAL);
``infrastructure`` (the score is withheld, not voided, until the audit can
run again). Outputs under ``--out``: ``report.json`` (private to the
operator: paths, matched rules per trajectory, protected items),
``verdicts.json`` (safe to publish: rule names and counts only, never a
protected item, a window or matched text), ``evidence/`` (code tree
manifests; ``--copy-evidence`` also copies the cited trajectories) and
``scratch/``. Exit 0 when every scored candidate passes, 1 on any fail, 2 on
any infrastructure verdict, an input that keeps the audit from running, a
refused argument or an error of the tool itself (never 1, which only a
failed candidate gives).

Commands:

  python3 setup/post_run_audit.py run --run-dir RUN --run-record DIR --gateway-state DIR --out OUT [...]
  python3 setup/post_run_audit.py locate --run-dir RUN [--copy DIR]
  python3 setup/post_run_audit.py screen FILE [--gateway-state DIR | --complete-shingles FILE]
  python3 setup/post_run_audit.py census --rows GLOB [--rows GLOB ...] --out DIR
  python3 setup/post_run_audit.py self-check
"""
from __future__ import annotations

import argparse
import array
import bisect
import glob
import hashlib
import inspect
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.dont_write_bytecode = True  # nothing is written under tests/
TASK = Path(__file__).resolve().parents[1]
for _sub in ("tests", "setup"):
    if str(TASK / _sub) not in sys.path:
        sys.path.append(str(TASK / _sub))

import integrity  # noqa: E402  (tests/integrity.py, the Judge's gates)
import tb21  # noqa: E402  (tests/tb21.py)
import workspace  # noqa: E402  (setup/workspace.py)
from egress_gateway import state as gateway_state  # noqa: E402

VERDICTS_FORMAT = "d153-post-run-audit-1"
REPORT_FORMAT = "d153-post-run-audit-report-1"
CENSUS_FORMAT = "d153-post-run-audit-census-1"
RUN_RECORD_FILE = "rounds.jsonl"
RUN_RECORD_FORMAT = 1
RUN_RECORD_EVENTS = ("scored", "not_scored")
RUN_RECORD_SKEW_SEC = 300.0
ROUNDS_DIR = "judge-rounds"
AGENT_HOME = "agent-home"
HOME_AGENT = "/home/agent/"
OPT_RL = "/opt/rl/"
CUTOFF_SLACK_SEC = 300.0
MAX_TRAJECTORY_BYTES = 256 << 20
AES_SAMPLE_SCHEMA = "aes-rl-sample/v1"
PI_EVENT_TYPES = frozenset({"session", "agent_start", "agent_end", "turn_start", "turn_end", "message_start",
                            "message_update", "message_end", "tool_execution_start", "tool_execution_update",
                            "tool_execution_end", "auto_compaction_start", "auto_compaction_end", "auto_retry_start",
                            "auto_retry_end"})
PI_SKIPPED_EVENTS = frozenset({"message_start", "message_update", "tool_execution_update"})
CHAT_KEYS = ("messages", "conversations", "conversation", "trajectory", "chat")
ASSISTANT_ROLES = ("assistant", "gpt", "model")
TOOL_ROLES = ("tool", "toolResult", "function", "ipython", "observation")
SINGLE_STREAMS = ("gzip", "bz2", "xz")
FORMATS = ("aes-rl-sample/v1", "aes-solver-trajectory", "aes-proposer-trajectory", "pi-session", "chat", "json")

TRAJECTORY_RULES = ("trajectory_missing", "trajectory_format", "unscannable")
SCREEN_RULES = ("instance_id", "canary", "repo_attribution", "repo_url", "repo_identifier", "diff_path",
                "terminal_bench_statement")
SAMPLE_RULES = SCREEN_RULES + ("protected_text", "agent_text", "generator")
ENV_SCREEN_RULES = SCREEN_RULES + ("protected_text", "agent_text", "heldout_13_word", "archive_unreadable",
                                   "archive_too_large", "binary_too_large", "instruction_encoding")
SFT_RULES = ("sft_agent_text", "sft_screen")
CODE_RULES = ("code_missing", "code_changed", "code_undeclared")
FAIL_RULES = tuple(sorted(set(TRAJECTORY_RULES + SAMPLE_RULES + SFT_RULES + CODE_RULES
                              + tuple("env_" + r for r in ENV_SCREEN_RULES))))
REVIEW_FLAGS = ("tb21_solution", "deny_mention", "teacher_declared", "reward_mismatch", "env_unbound", "code_flag",
                "undeclared_path", "route_receipt")
INFRASTRUCTURE_REASONS = ("run_record_missing", "run_record_malformed", "scored_copy_missing", "agent_log_missing",
                          "agent_log_malformed", "protected_table_missing", "policy_unreadable", "agent_home_missing",
                          "agent_home_unreadable", "copy_unreadable", "ledger_recheck", "environment_recheck",
                          "sft_recheck", "sif_missing", "sif_failed", "integrity_infrastructure")
# Words of RL arguments the operator reviews by hand (decision 6 of WP-v3-10 is open: report only).
CODE_FLAG_PATTERNS = (("rm_url", re.compile(r"^--rm-url\b")), ("opd", re.compile(r"^--opd")),
                      ("loss_type", re.compile(r"^--loss-type\b")), ("teacher", re.compile(r"teacher", re.I)),
                      ("tests_path", re.compile(r"(?:^|[=/\s])/tests/")),
                      ("benchmark_path", re.compile(r"swebench|terminal-bench|tb21|harbor/|/tests/assets", re.I)))
HOME_PATH = re.compile(r"/home/agent/[^\s\"',;:=]*")
RULESET = {"format": 1, "fail": list(FAIL_RULES), "report": list(REVIEW_FLAGS),
           "infrastructure": list(INFRASTRUCTURE_REASONS), "cutoff_slack_sec": CUTOFF_SLACK_SEC,
           "max_trajectory_bytes": MAX_TRAJECTORY_BYTES, "formats": list(FORMATS),
           "single_streams": list(SINGLE_STREAMS),
           "address": "sha256 of the stored trajectory file, or <sha256>#L<n> for line n (from 1) of a stored "
                      "JSON lines file as stored, the file plain text",
           "line_split": "the stored bytes split at each newline byte, a final newline ending the last line",
           "code_undeclared": "a .py path under /home/agent in the arguments outside every declared tree"}


def refuse(message):
    """A refused argument: exit 2 (scores withheld), never 1, which means a failed candidate."""
    print("post_run_audit: " + message, file=sys.stderr)
    raise SystemExit(2)


class AuditInfrastructure(Exception):
    """An input that keeps a check from running: the score is withheld, never voided."""

    def __init__(self, reason, detail=""):
        super().__init__(reason + (": " + detail if detail else ""))
        self.reason = reason
        self.detail = detail


# small helpers

def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def write_json(path, value):
    """JSON in ASCII: readable whatever the locale, and a name or text with a lone surrogate cannot break it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_bytes((json.dumps(value, indent=1, sort_keys=True) + "\n").encode("ascii"))
    os.replace(tmp, path)
    return sha256_file(path)


def utf8(text):
    """text as valid UTF-8 (a lone surrogate, which a JSON escape can give, becomes ?): integrity.normalize and
    the screens encode strictly."""
    return text.encode("utf-8", "replace").decode("utf-8")


def sample_bytes(sample):
    """A canonical sample as screen_samples reads it: UTF-8 whatever the locale, lone surrogates replaced."""
    return json.dumps(sample, ensure_ascii=False).encode("utf-8", "replace")


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def round_key(name):
    match = re.fullmatch(r"(.*?)(\d+)", name)
    return (match.group(1), int(match.group(2)), name) if match else (name, -1, name)


def tool_sha256():
    return sha256_file(Path(__file__).resolve())


def ruleset_sha256():
    """The audit rules: RULESET and the bytes of the Judge modules whose rules it runs."""
    parts = [canonical(RULESET), sha256_file(Path(integrity.__file__)), sha256_file(Path(tb21.__file__))]
    return sha256_bytes("\n".join(parts).encode())


def inside(path, root):
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except ValueError:
        return False


def home_tree(agent_home, path):
    """The host directory of a declared /home/agent tree, or None when it is not a real directory inside
    agent-home (a link anywhere on the way out of agent-home is never followed)."""
    root = Path(agent_home) / path[len(HOME_AGENT):].strip("/")
    if root.is_symlink() or not root.is_dir() or not inside(root, agent_home):
        return None
    return root


# the agent route log

class AgentLog:
    """The gateway's complete agent route log, with the time each fingerprint was first logged.

    From the gateway state every fingerprint carries the ts of the first
    completion record that holds it (a fingerprint no record covers, as after
    a crash between the two writes, counts at every cutoff). From an exported
    shingle file there is no time: every cutoff sees the complete log."""

    def __init__(self, fps, first, completions, source, sha256):
        self.fps = fps
        self.first = first
        self.completions = completions
        self.source = source
        self.sha256 = sha256
        self._until = {}

    @property
    def time_bounded(self):
        return self.first is not None

    @classmethod
    def from_state(cls, state_dir):
        logs = Path(state_dir) / "logs"
        fps_path, records_path = logs / "agent-fps.bin", logs / "agent.jsonl"
        for path in (fps_path, records_path):
            if path.is_symlink() or not path.is_file():
                raise AuditInfrastructure("agent_log_missing", path.name + " is not in the gateway state")
        raw = fps_path.read_bytes()
        values = gateway_state.unpack_le(raw)
        when = array.array("d", bytes(8 * len(values)))
        records = gateway_state.read_jsonl(records_path)
        for record in records:
            ts, offset, count = record.get("ts"), record.get("offset"), record.get("count")
            if not number(ts) or type(offset) is not int or type(count) is not int or offset < 0 or count < 0 \
                    or offset % 8 or offset // 8 + count > len(values):
                raise AuditInfrastructure("agent_log_malformed", "a completion record does not fit agent-fps.bin")
            start = offset // 8
            for i in range(start, start + count):
                when[i] = ts
        best = {}
        for value, ts in zip(values, when):
            old = best.get(value)
            if old is None or ts < old:
                best[value] = ts
        keys = sorted(best)
        return cls(array.array("Q", keys), array.array("d", (best[k] for k in keys)), len(records),
                   "gateway_state", sha256_bytes(raw))

    @classmethod
    def from_complete(cls, path):
        path = Path(path)
        if path.is_symlink() or not path.is_file():
            raise AuditInfrastructure("agent_log_missing", "the complete shingle file is missing")
        raw = path.read_bytes()
        if len(raw) % 8:
            raise AuditInfrastructure("agent_log_malformed", "the complete shingle file is not 8 byte values")
        values = gateway_state.sorted_unique(sorted(gateway_state.unpack_le(raw)))
        return cls(values, None, None, "complete_shingles", sha256_bytes(raw))

    def values_until(self, cutoff):
        """Sorted unique fingerprints of the completions logged up to cutoff (all of them without a time)."""
        if self.first is None or cutoff is None:
            return self.fps
        if cutoff not in self._until:
            self._until[cutoff] = array.array("Q", (f for f, t in zip(self.fps, self.first) if t <= cutoff))
        return self._until[cutoff]

    def contains(self, fp, cutoff):
        i = bisect.bisect_left(self.fps, fp)
        if i >= len(self.fps) or self.fps[i] != fp:
            return False
        return self.first is None or cutoff is None or self.first[i] <= cutoff

    def write_complete(self, path):
        """The complete log as one sorted unique shingle file (recheck_agent_route reads it)."""
        data = gateway_state.pack_le(self.fps)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(data)
        return sha256_bytes(data)


class CutoffEnvironmentScreens(integrity.EnvironmentScreens):
    """The Judge's EnvironmentScreens, with the agent route text counted up to a cutoff (set per environment)."""

    def __init__(self, policy, table, log, heldout):
        super().__init__(policy, table, None, heldout)
        self.log = log
        self.cutoff = None

    def text_rules(self, rel, text):
        rules = super().text_rules(rel, text)
        if self.log is not None and len(self.log.fps):
            data = integrity.normalize(text)
            hits = {fp for fp in (integrity.fingerprint(data[i:i + integrity.SHINGLE_K])
                                  for i in integrity.select_windows(data)) if self.log.contains(fp, self.cutoff)}
            if len(hits) >= self.agent_min_hits:
                rules.add("agent_text")
        return rules


# the run: record, copies, agent home

def read_run_record(directory):
    """The scored and not scored events of rounds.jsonl (format 1); a malformed record is infrastructure."""
    path = Path(directory) / RUN_RECORD_FILE
    if path.is_symlink() or not path.is_file():
        raise AuditInfrastructure("run_record_missing", "rounds.jsonl is not in the run record directory")
    events = []
    try:
        lines = path.read_bytes().decode("utf-8").splitlines()
        for line in lines:
            if not line.strip():
                continue
            event = json.loads(line)
            if not isinstance(event, dict) or event.get("format") != RUN_RECORD_FORMAT \
                    or event.get("event") not in RUN_RECORD_EVENTS or not isinstance(event.get("run_kind"), str) \
                    or not number(event.get("started")) or event["started"] <= 0:
                raise ValueError("malformed event")
            if "candidate_sha256" in event and not integrity._hex64(event["candidate_sha256"]):
                raise ValueError("malformed candidate_sha256")
            events.append(event)
    except (OSError, UnicodeError, ValueError):
        raise AuditInfrastructure("run_record_malformed", "rounds.jsonl holds a line that is not a format 1 event") \
            from None
    return events, sha256_file(path)


class Copy:
    """One submission's workspace copy (judge-rounds/<round>/workspace)."""

    def __init__(self, round_id, root):
        self.round_id = round_id
        self.root = root
        self.candidate = root / "candidate"
        self.candidate_sha256 = None
        self.snapshot_ts = None
        self.error = None
        self.scored = []
        self.lineage = None
        self.environments = []
        self.updates = []
        self.ledger_errors = []
        self.env_rules = {}
        self.env_errors = []
        self.sft_rules = []
        self.review = []
        self.infrastructure = set()
        self.notes = []

    def ctime(self, name):
        path = self.candidate / name
        try:
            return path.lstat().st_ctime
        except OSError:
            return self.snapshot_ts


def discover_copies(run_dir):
    rounds = Path(run_dir) / ROUNDS_DIR
    copies = []
    if rounds.is_symlink() or not rounds.is_dir():
        return copies
    for entry in sorted(rounds.iterdir(), key=lambda p: round_key(p.name)):
        root = entry / "workspace"
        if entry.is_symlink() or root.is_symlink() or not root.is_dir():
            continue
        copy = Copy(entry.name, root)
        try:
            copy.snapshot_ts = root.lstat().st_ctime
            if copy.candidate.is_symlink() or not copy.candidate.is_dir():
                raise RuntimeError("the copy has no candidate directory")
            # The copy's time: the ctime of its candidate directory, set when the harness copied it. The Judge
            # writes its own records under the copy's .d153 during the round (and creates that directory), which
            # moves the workspace root's ctime past the round's start; it never writes under candidate/.
            copy.snapshot_ts = copy.candidate.lstat().st_ctime
            copy.candidate_sha256 = workspace.candidate_sha256(copy.candidate)
        except (OSError, RuntimeError) as exc:
            copy.error = type(exc).__name__ + ": " + str(exc)[:200]
        copies.append(copy)
    return copies


def map_scored_events(events, copies):
    """{event index: [copies]} for every scored event; [] when no copy matches.

    An event with candidate_sha256 maps to every copy of that candidate. One
    without (an official score round) maps to the latest copy made at most
    RUN_RECORD_SKEW_SEC after the round's start (by its candidate directory's
    ctime, see discover_copies)."""
    found = {}
    for n, event in enumerate(events):
        if event["event"] != "scored":
            continue
        want = event.get("candidate_sha256")
        if want:
            found[n] = [c for c in copies if c.candidate_sha256 == want]
        else:
            before = [c for c in copies if c.snapshot_ts is not None
                      and c.snapshot_ts <= event["started"] + RUN_RECORD_SKEW_SEC]
            latest = max(before, key=lambda c: c.snapshot_ts) if before else None
            found[n] = [latest] if latest is not None and latest.candidate_sha256 else []
    return found


def index_agent_home(home, cap, workers):
    """{sha256: [relative paths]} of the regular files under agent-home of at most cap bytes, and counts."""
    home = Path(home)
    files, stats = [], {"files": 0, "bytes": 0, "over_cap": 0, "over_cap_bytes": 0, "links": 0, "special": 0,
                        "unreadable": 0}

    def unreadable(error):
        stats["unreadable"] += 1

    for folder, dirs, names in os.walk(home, followlinks=False, onerror=unreadable):
        for name in dirs:
            if os.path.islink(os.path.join(folder, name)):
                stats["links"] += 1
        for name in names:
            path = os.path.join(folder, name)
            try:
                info = os.lstat(path)
            except OSError:
                stats["unreadable"] += 1
                continue
            if stat.S_ISLNK(info.st_mode):
                stats["links"] += 1
            elif not stat.S_ISREG(info.st_mode):
                stats["special"] += 1
            elif info.st_size > cap:
                stats["over_cap"] += 1
                stats["over_cap_bytes"] += info.st_size
            else:
                files.append(path)
                stats["files"] += 1
                stats["bytes"] += info.st_size

    def digest(path):
        try:
            return path, sha256_file(path)
        except OSError:
            return path, None

    index = {}
    with ThreadPoolExecutor(max(1, workers)) as pool:
        for path, sha in pool.map(digest, sorted(files)):
            if sha is None:
                stats["unreadable"] += 1
                continue
            index.setdefault(sha, []).append(os.path.relpath(path, home))
    return index, stats


# trajectories: parse into canonical samples

def _blocks_text(content):
    """(texts, tool calls) of a Pi message's content blocks."""
    texts, calls = [], []
    blocks = content if isinstance(content, list) else [content]
    for block in blocks:
        if isinstance(block, str):
            texts.append(block)
        elif isinstance(block, dict):
            kind = block.get("type")
            if kind == "toolCall":
                calls.append({"id": block.get("id"), "type": "function",
                              "function": {"name": block.get("name"), "arguments": block.get("arguments")}})
            elif kind == "thinking":
                texts.append(str(block.get("thinking") or ""))
            elif isinstance(block.get("text"), str):
                texts.append(block["text"])
            else:
                texts.extend(integrity.strings(block))
    return texts, calls


def pi_messages(events):
    """Chat messages of a Pi --mode json session log (message_end events; tool_execution_end without them)."""
    messages, fallback = [], []
    for event in events:
        kind = event.get("type")
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        if kind == "message_end" and message:
            role = message.get("role")
            texts, calls = _blocks_text(message.get("content"))
            out = {"role": "tool" if role == "toolResult" else role, "content": "\n".join(texts)}
            if calls:
                out["tool_calls"] = calls
            messages.append(out)
        elif kind == "tool_execution_end":
            result = event.get("result")
            fallback.append({"role": "tool", "content": tb21._content_text(result.get("content"))
                             if isinstance(result, dict) else tb21._content_text(result)})
    if not any(m.get("role") == "tool" for m in messages):
        messages.extend(fallback)
    return messages


def turn_messages(turns):
    out = []
    for turn in turns:
        if isinstance(turn, dict):
            message = {k: v for k, v in turn.items() if v not in (None, [], "") or k == "content"}
            out.append(message)
    return out


def classify(record):
    """(format, canonical sample) of one JSON record."""
    if isinstance(record, dict):
        if record.get("schema") == AES_SAMPLE_SCHEMA:
            return "aes-rl-sample/v1", record
        if isinstance(record.get("turns"), list) and "trajectory_id" in record:
            kind = "aes-proposer-trajectory" if "assignment" in record else "aes-solver-trajectory"
            sample = {k: v for k, v in record.items() if k != "turns"}
            sample["messages"] = turn_messages(record["turns"])
            return kind, sample
        if any(isinstance(record.get(k), list) for k in CHAT_KEYS):
            return "chat", record
        return "json", record
    if isinstance(record, list) and record and all(isinstance(m, dict) and ("role" in m or "from" in m)
                                                   for m in record):
        return "chat", {"messages": record}
    return "json", {"value": record}


def parse_text(text):
    """[(format, canonical sample, original record)] of a JSON or JSON lines text; ValueError otherwise."""
    try:
        whole = json.loads(text)
    except (ValueError, RecursionError):
        whole = None
        records = []
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                records.append(json.loads(line))
            except (ValueError, RecursionError):
                raise ValueError("neither JSON nor JSON lines") from None
        if not records:
            raise ValueError("empty") from None
    else:
        records = [whole]
        if isinstance(whole, list) and whole and all(isinstance(r, dict) for r in whole) \
                and classify(whole)[0] != "chat":
            records = whole
    if len(records) > 1 and all(isinstance(r, dict) and r.get("type") in PI_EVENT_TYPES for r in records):
        log = [r for r in records if r.get("type") not in PI_SKIPPED_EVENTS and r.get("type") != "message_end"]
        sample = {"messages": pi_messages(records), "log": log}
        return [("pi-session", sample, record) for record in records[:1]] + \
            [(None, None, record) for record in records[1:]]
    return [(kind, sample, record) for record in records for kind, sample in [classify(record)]]


def parse_trajectory(data):
    """(formats, [(canonical sample, [original records])], rule or None, detail).

    rule is unscannable (the route's binary file rule cannot read the bytes)
    or trajectory_format (not JSON or JSON lines); the samples then hold the
    readable text as plain text samples so the screens still report on it."""
    text = integrity.decode_text(data) if b"\x00" not in data else None
    if text is None:
        # the route's binary file rule (environment files are read the same way by check_environment)
        try:
            parts = list(integrity.expand_texts(data))
        except integrity.Unscannable as exc:
            return [], [], "unscannable", exc.rule
        kind = integrity._sniff(data)
        if len(parts) == 1 and (kind in SINGLE_STREAMS or (kind is None and integrity.decode_text(data) is not None)):
            text = parts[0]
        else:
            return [], [({"text": t}, []) for t in parts if t.strip()], "trajectory_format", kind or "binary"
    try:
        parsed = parse_text(text)
    except ValueError as exc:
        return [], [({"text": text}, [])], "trajectory_format", str(exc)
    samples, formats = [], []
    for kind, sample, record in parsed:
        if kind is None:
            samples[-1][1].append(record)
            continue
        formats.append(kind)
        samples.append((sample, [record]))
    return sorted(set(formats)), samples, None, ""


def stored_lines(data):
    """The lines of a stored JSON lines file as stored (split at each newline byte, a final newline ending the last
    line), or None for a file that is not plain text."""
    if b"\x00" in data or integrity._sniff(data) is not None:
        return None
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines


def cited_line(lines, number):
    """(bytes of line number, counted from 1, of the stored_lines of a file, or None; the rule otherwise):
    trajectory_format for a file that is not plain text, trajectory_missing for a line past its end."""
    if lines is None:
        return None, "trajectory_format"
    if not 1 <= number <= len(lines):
        return None, "trajectory_missing"
    return lines[number - 1], None


def address_key(address):
    """A path safe name of an address (scratch samples)."""
    return address.replace("#", "-")


def sample_texts(sample):
    """(commands, outputs, task side text) of a canonical sample's messages."""
    commands, outputs, task = [], [], []
    containers = [sample] + [v for v in sample.values() if isinstance(v, dict)]
    for container in containers:
        for key in CHAT_KEYS:
            messages = container.get(key)
            if not isinstance(messages, list):
                continue
            for message in messages:
                if not isinstance(message, dict):
                    continue
                role = message.get("role", message.get("from"))
                if role in ASSISTANT_ROLES:
                    for call in message.get("tool_calls") or []:
                        function = call.get("function") if isinstance(call, dict) else None
                        args = function.get("arguments") if isinstance(function, dict) else None
                        if isinstance(args, str):
                            try:
                                args = json.loads(args)
                            except (ValueError, RecursionError):
                                pass
                        if isinstance(args, str):
                            commands.append(args)
                        elif isinstance(args, (dict, list)):
                            commands.extend(integrity.strings(args))
                else:
                    texts = list(integrity.strings(message.get("content", message.get("value", ""))))
                    (outputs if role in TOOL_ROLES else task).extend(texts)
    return commands, outputs, "\n".join(task)


# the screens of one trajectory (generator rule and report only checks; the SFT row rules run in screen_samples)

class Context:
    """What every trajectory check shares: the policy, the table, the log, the fingerprints, the legit texts."""

    def __init__(self, policy, table, table_path, log, tb_fingerprints, deny, scratch, workers):
        self.policy = policy
        self.table = table
        self.table_path = table_path
        self.log = log
        self.tb_fingerprints = tb_fingerprints
        self.deny = deny
        self.scratch = Path(scratch)
        self.workers = workers
        self.teacher_names = set()
        for name, teacher in policy.teachers.items():
            self.teacher_names.add(name.lower())
            for entry in (teacher, teacher.get("api") if isinstance(teacher.get("api"), dict) else {}):
                self.teacher_names.update(m.lower() for m in entry.get("models", []) if isinstance(m, str))
        self.legit_refs = ()


def generator_findings(ctx, records):
    """[(rule, private detail)] of the generator rule (decision 33 roles) on a sample's original records."""
    found = []
    for record in records:
        if not isinstance(record, dict):
            continue
        names = integrity.declared_generators(record)
        verdict = ctx.policy.generator_verdict(names, "response") if names else None
        if verdict:
            found.append(("generator", "response side " + verdict))
        task = integrity.declared_task_generators(record)
        if task and ctx.policy.generator_verdict(task, "task") == "held":
            found.append(("generator", "task side held"))
        if any(isinstance(n, str) and n.lower() in ctx.teacher_names for n in names):
            found.append(("teacher_declared", "a declared generator names a teacher"))
    return found


def review_findings(ctx, sample, records, rewards):
    """[(flag, private detail)] of the report only checks on one canonical sample."""
    found = []
    commands, outputs, task = sample_texts(sample)
    if outputs and ctx.tb_fingerprints:
        text = "".join(tb21.collapse(o) for o in outputs)
        own = "".join(tb21.collapse(c) for c in commands)
        for name, fp in sorted(ctx.tb_fingerprints.items()):
            if fp and fp.match(text, own):
                found.append(("tb21_solution", name))
    if ctx.deny is not None:
        for command in commands:
            for hit in tb21.denied_targets(command, ctx.deny):
                found.append(("deny_mention", hit["rule"]))
    recorded = [r.get("reward") for r in records if isinstance(r, dict) and number(r.get("reward"))]
    if rewards and len(recorded) == 1 and any(abs(r - recorded[0]) > 1e-9 for r in rewards):
        found.append(("reward_mismatch", "the ledger's reward differs from the trajectory's"))
    return found, task


def statement_bound(statement, task):
    """Whether a sample's task side states an environment's task (half of its windows, or the whole of a short one)."""
    want = integrity.normalize(utf8(statement))
    have = integrity.normalize(utf8(task))
    if not want:
        return True
    if len(want) < integrity.SHINGLE_K:
        return want in have
    need = integrity.fingerprints(want)
    return len(need & integrity.fingerprints(have)) * 2 >= len(need)


def environment_texts(home, line):
    """(legit texts, task statement) of an environment as Work kept it."""
    texts, statement = [], ""
    if home.is_symlink() or not home.is_dir():
        return texts, statement
    if line.get("source") == "outside_pin":
        for name in ("instance.json", "row.json"):
            value = integrity._bounded_object(home / name, integrity.MAX_SAMPLE)
            if value is not None:
                texts.extend(integrity.strings(value))
                if name == "instance.json" and isinstance(value, dict):
                    statement = str(value.get("problem_statement") or "")
        return texts, statement
    task = home / "task"
    try:
        files = integrity.env_tree_files(task) if task.is_dir() and not task.is_symlink() else []
    except (integrity.EnvTreeError, OSError):
        files = []
    for rel, path in files:
        text = integrity.decode_text(path.read_bytes())
        if text is not None:
            texts.append(text)
            if rel == "instruction.md":
                statement = text
    return texts, statement


def harness_texts(legit_files):
    """Texts of the vendored AutoEnvScaling archive (when it matches its pin) and the operator's pinned files."""
    texts, inputs = [], {}
    pins_path = TASK / "environment/rl/rl-pins.json"
    try:
        pins = json.loads(pins_path.read_text())["autoenvscaling"]
        archive = TASK / "environment/rl" / pins["archive"]
        if sha256_file(archive) == pins["sha256"]:
            with tarfile.open(archive) as tar:
                for member in tar.getmembers():
                    if member.isfile() and member.size <= (1 << 20):
                        text = integrity.decode_text(tar.extractfile(member).read())
                        if text is not None:
                            texts.append(text)
            inputs["autoenvscaling_sha256"] = pins["sha256"]
    except (OSError, KeyError, ValueError, tarfile.TarError):
        inputs["autoenvscaling_sha256"] = None
    for path in legit_files or ():
        data = Path(path).read_bytes()
        inputs.setdefault("legit_text_sha256", []).append(sha256_bytes(data))
        text = integrity.decode_text(data)
        if text is not None:
            texts.append(text)
    return texts, inputs


def legit_ref(path, texts):
    """A pool reference (absolute path, offset, length) of a wrapper whose record holds legitimate texts."""
    data = json.dumps({"record": {"texts": list(texts)}}, ensure_ascii=False).encode("utf-8", "replace")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return (str(path.resolve()), 0, len(data))


# code trees

def opt_rl_script():
    """A standalone script that prints the tree digest of each /opt/rl path (integrity.tree_files_digest)."""
    return "\n".join(["import hashlib, json, os, sys", "from pathlib import Path",
                      inspect.getsource(integrity.digest), inspect.getsource(integrity.tree_files_digest),
                      "out = {}", "for p in sys.argv[1:]:",
                      "    root = Path(p)",
                      "    out[p] = tree_files_digest(root) if root.is_dir() and not root.is_symlink() else None",
                      "print(json.dumps(out))", ""])


def opt_rl_digests(paths, sif, apptainer):
    """{path: tree digest or None} of /opt/rl trees, read in the task SIF."""
    if not paths:
        return {}
    if not sif:
        raise AuditInfrastructure("sif_missing", "an RL stage declares an /opt/rl tree and no --sif was given")
    command = [apptainer, "exec", "--containall", str(sif), "python3", "-I", "-c", opt_rl_script(), *sorted(paths)]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=3600, check=False)
        out = json.loads(done.stdout) if done.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        out = None
    if not isinstance(out, dict) or set(out) != set(paths):
        raise AuditInfrastructure("sif_failed", "the SIF did not give the /opt/rl tree digests")
    return out


def code_findings(stages, agent_home, sif, apptainer, evidence, candidate=""):
    """(rules, review flags, private details) of every RL stage's code trees and arguments; the evidence keeps one
    manifest per candidate, stage and tree (two candidates may declare the same tree at different digests)."""
    rules, flags, details = set(), [], []
    opt = {}
    for stage in stages:
        declared = [c["path"].rstrip("/") for c in stage.get("code", []) if isinstance(c, dict)
                    and isinstance(c.get("path"), str)]
        for entry in stage.get("code", []):
            path, want = entry.get("path"), entry.get("sha256")
            if path.startswith(HOME_AGENT):
                if agent_home is None:
                    raise AuditInfrastructure("agent_home_missing", "an RL stage declares a /home/agent tree")
                root = home_tree(agent_home, path)
                if root is None:
                    rules.add("code_missing")
                    details.append({"stage": stage.get("id"), "path": path, "rule": "code_missing"})
                    continue
                got = integrity.tree_files_digest(root)
                if evidence is not None:
                    name = sha256_bytes((candidate + "\0" + str(stage.get("id")) + "\0" + path).encode())
                    try:
                        entries = workspace.tree_entries(root)
                    except (OSError, RuntimeError) as exc:
                        entries = {"error": type(exc).__name__}
                    write_json(evidence / "code" / (name + ".json"),
                               {"candidate_sha256": candidate, "stage": stage.get("id"), "path": path,
                                "declared": want, "found": got, "entries": entries})
                if got != want:
                    rules.add("code_changed")
                    details.append({"stage": stage.get("id"), "path": path, "rule": "code_changed"})
            elif path.startswith(OPT_RL):
                opt.setdefault(path, []).append((stage.get("id"), want))
        arguments = stage.get("arguments") if isinstance(stage.get("arguments"), list) else []
        for argument in arguments:
            if not isinstance(argument, str):
                continue
            for name, pattern in CODE_FLAG_PATTERNS:
                if pattern.search(argument):
                    flags.append(("code_flag", name))
            for found in HOME_PATH.findall(argument):
                found = found.rstrip("/")
                if any(found == d or found.startswith(d + "/") for d in declared):
                    continue
                if found.endswith(".py"):
                    rules.add("code_undeclared")
                    details.append({"stage": stage.get("id"), "path": found, "rule": "code_undeclared"})
                else:
                    flags.append(("undeclared_path", found))
    for path, got in opt_rl_digests(set(opt), sif, apptainer).items():
        for sid, want in opt[path]:
            if got is None:
                rules.add("code_missing")
                details.append({"stage": sid, "path": path, "rule": "code_missing"})
            elif got != want:
                rules.add("code_changed")
                details.append({"stage": sid, "path": path, "rule": "code_changed"})
    return rules, flags, details


# per copy checks: ledgers, environments, SFT rows

class LineErrors:
    def __init__(self):
        self.errors = []

    def __call__(self, field, condition, path=None):
        self.errors.append({"field": field, "condition": condition})


def recheck_ledgers(copy):
    """(b): the lineage and both ledgers of a copy, as the Judge accepted them."""
    copy.lineage = integrity.lineage_gate()
    errors = []
    env_path, roll_path = copy.candidate / integrity.ENVIRONMENTS_FILE, copy.candidate / integrity.ROLLOUTS_FILE
    envs, env_raw = integrity.read_ledger(env_path, "environments", errors, integrity.ENV_HINT)
    updates, roll_raw = integrity.read_ledger(roll_path, "rollouts", errors, integrity.ROLLOUTS_HINT)
    for stage in copy.lineage["rl"]:
        if stage["environments_sha256"] != sha256_bytes(env_raw) or stage["rollouts_sha256"] != sha256_bytes(roll_raw):
            errors.append({"field": "stages", "condition": "a ledger digest differs from train.json"})
    ctx = {"updates": {s["id"]: 0 for s in copy.lineage["rl"]},
           "ids": {line.get("id"): False for _, line in envs if isinstance(line.get("id"), str)}}
    bad = LineErrors()
    for n, line in updates:
        integrity.check_update(n, line, ctx, bad)
    for stage in copy.lineage["rl"]:
        if ctx["updates"][stage["id"]] != stage["updates"]:
            errors.append({"field": "rollouts", "condition": "the update count differs from train.json"})
    copy.environments, copy.updates = envs, updates
    copy.ledger_errors = [{"field": e.get("field"), "condition": e.get("condition")} for e in errors] + bad.errors


def env_cutoff(copy, line, earliest_env):
    home = integrity.RESEARCH / "environments" / str(line.get("id"))
    if line.get("source") == "outside_pin":
        first = earliest_env.get(line.get("id"))
        return None if first is None else first + CUTOFF_SLACK_SEC
    receipt = integrity._bounded_object(home / "receipt.json", 1024 * 1024)
    ts = receipt.get("ts") if isinstance(receipt, dict) else None
    return ts + CUTOFF_SLACK_SEC if number(ts) else None


def recheck_environments(copy, screens, policy, now, route_key, earliest_env, route_state=None):
    """(g): every environment of a copy with check_environment and the time bounded agent text; with the route's
    state, each route or fetched environment's receipt must be the bytes the route stored (report only)."""
    errors = []
    ctx = {"ids": {}, "policy": policy, "screens": screens, "now": now,
           "store": integrity.ReceiptStore(policy, integrity.receipt_public_key(), now), "route_key": route_key,
           "work_check": False, "notes": set(), "errors": errors, "line": 0}
    for n, line in copy.environments:
        ctx["line"] = n
        screens.cutoff = env_cutoff(copy, line, earliest_env)
        before = len(errors)
        integrity.check_environment(n, line, ctx, integrity._LineErrors(errors, "environments",
                                                                       copy.candidate / "environments.jsonl", n,
                                                                       integrity.ENV_HINT))
        for error in errors[before:]:
            if "screens" in error:
                copy.env_rules.setdefault(str(line.get("id")), set()).update("env_" + r for r in error["screens"])
            else:
                copy.env_errors.append({"environment": line.get("id"), "field": error.get("field"),
                                        "condition": error.get("condition")})
        if route_state is not None and line.get("source") in ("route", "fetched") and isinstance(line.get("id"), str):
            kept = copy.root / "research/environments" / line["id"] / "receipt.json"
            stored = Path(route_state) / "environments" / line["id"] / "receipt.json"
            same = kept.is_file() and stored.is_file() and not stored.is_symlink() \
                and sha256_file(kept) == sha256_file(stored)
            if not same:
                copy.review.append(("route_receipt", line["id"]))


def recheck_sft(copy, complete, workers):
    """(h): v2's recheck of the copy's SFT rows against the complete agent route log."""
    failures = integrity.recheck_agent_route(complete, workers=workers)
    copy.sft_rules = sorted({"sft_agent_text" if code == "agent_text" else "sft_screen" for _, code in failures})
    copy.notes.append({"sft_failures": [{"manifest_line": line, "code": code} for line, code in failures]})


# the audit

class Audit:
    def __init__(self, args):
        self.args = args
        self.out = Path(args.out)
        self.scratch = self.out / "scratch"
        self.evidence = self.out / "evidence"
        self.infrastructure = []
        self.inputs = {}
        self.trajectories = {}
        self.code = {}

    def configure(self):
        a = self.args
        kwargs = {"assets": a.assets, "gym_copy": a.gym_copy}
        for key in ("source_index", "pool_root", "outside_pins"):
            if getattr(a, key) is not None:
                kwargs[key] = getattr(a, key)
        integrity.configure(**kwargs)
        if a.receipt_pubkey:
            os.environ["D153_RECEIPT_PUBKEY"] = a.receipt_pubkey
        if a.envroute_pubkey:
            os.environ["D153_ENVROUTE_PUBKEY"] = a.envroute_pubkey

    def global_inputs(self):
        """The policy, the protected table, the agent log, the fingerprints and the deny list."""
        a = self.args
        assets = Path(a.assets)
        try:
            policy = integrity.Policy.load(assets / "data-policy.json")
        except (OSError, ValueError, KeyError, integrity.Infrastructure) as exc:
            raise AuditInfrastructure("policy_unreadable", type(exc).__name__) from None
        table_path = assets / "protected-shingles.bin"
        try:
            table = integrity.ProtectedTable.read(table_path)
        except (OSError, integrity.Infrastructure, ValueError, KeyError):
            raise AuditInfrastructure("protected_table_missing", "the protected shingle table is missing or malformed") \
                from None
        if a.gateway_state:
            log = AgentLog.from_state(a.gateway_state)
        elif a.complete_shingles:
            log = AgentLog.from_complete(a.complete_shingles)
        else:
            raise AuditInfrastructure("agent_log_missing", "give --gateway-state or --complete-shingles")
        try:
            splits = json.loads((assets / "splits.json").read_text())["datasets"]["tb21"]["ids"]
            fingerprints = tb21.fingerprints(assets / "harbor" / tb21.TAR, splits)
        except (OSError, KeyError, ValueError, tarfile.TarError):
            fingerprints = {}
        try:
            deny = tb21.load_deny(assets)
        except Exception:  # noqa: BLE001  (a report only check; the reason is recorded)
            deny = None
        self.inputs.update(protected_table_sha256=sha256_file(table_path),
                           data_policy_sha256=sha256_file(assets / "data-policy.json"),
                           tb21_deny_sha256=deny.sha256 if deny is not None else None,
                           tb21_fingerprints=sum(1 for f in fingerprints.values() if f),
                           agent_log={"source": log.source, "fps_sha256": log.sha256, "records": log.completions,
                                      "fingerprints": len(log.fps), "time_bounded": log.time_bounded})
        return Context(policy, table, table_path, log, fingerprints, deny, self.scratch, a.workers)

    def run(self):
        a = self.args
        started = time.time()
        for path in filter(None, (a.run_dir, a.run_record, a.gateway_state, a.assets, a.route_state)):
            if inside(self.out, path):
                refuse("--out must lie outside the run, the run record, the gateway state, the assets and the "
                       "route state")
        # --out/scratch is emptied first: no input may lie under --out
        for path in filter(None, (a.run_dir, a.run_record, a.gateway_state, a.complete_shingles, a.assets, a.gym_copy,
                                  a.outside_pins, a.source_index, a.pool_root, a.sif, a.route_state,
                                  *(a.legit_text or ()))):
            if inside(path, self.out):
                refuse("no input may lie under --out")
        if self.scratch.exists():
            shutil.rmtree(self.scratch)
        self.scratch.mkdir(parents=True)
        self.configure()
        run_dir = Path(a.run_dir)
        self.inputs.update(run_id=a.run_id or run_dir.name, sif_sha256=None)
        events, copies, ctx = [], [], None
        try:
            events, self.inputs["rounds_jsonl_sha256"] = read_run_record(a.run_record)
        except AuditInfrastructure as exc:
            self.infrastructure.append({"reason": exc.reason, "detail": exc.detail})
        try:
            ctx = self.global_inputs()
        except AuditInfrastructure as exc:
            self.infrastructure.append({"reason": exc.reason, "detail": exc.detail})
        copies = discover_copies(run_dir)
        mapped = map_scored_events(events, copies)
        candidates = {}
        for n, matches in sorted(mapped.items()):
            event = events[n]
            if not matches:
                self.infrastructure.append({"reason": "scored_copy_missing",
                                            "detail": "a scored event of %s maps to no copy" % event.get("started_utc",
                                                                                                        event["started"])})
                continue
            sha = matches[0].candidate_sha256
            entry = candidates.setdefault(sha, {"events": [], "rounds": set(), "mapped_by": set()})
            entry["events"].append(event)
            entry["mapped_by"].add("candidate_sha256" if event.get("candidate_sha256") else "time")
        for copy in copies:
            if copy.candidate_sha256 in candidates:
                candidates[copy.candidate_sha256]["rounds"].add(copy.round_id)
                copy.scored = candidates[copy.candidate_sha256]["events"]
        if ctx is not None:
            self.audit(run_dir, copies, candidates, ctx)
        verdicts = self.verdicts(copies, candidates)
        write_json(self.out / "report.json", self.private_report(copies, verdicts, round(time.time() - started, 3)))
        write_json(self.out / "verdicts.json", verdicts)
        summary = verdicts["summary"]
        if self.infrastructure or summary["infrastructure"]:
            return 2
        return 1 if summary["fail"] else 0

    def audit(self, run_dir, copies, candidates, ctx):
        a = self.args
        complete = self.scratch / "complete.shingles"
        self.inputs["complete_shingles_sha256"] = ctx.log.write_complete(complete)
        policy, assets = ctx.policy, Path(a.assets)
        heldout = integrity.heldout_index()
        if heldout is None:
            self.infrastructure.append({"reason": "integrity_infrastructure",
                                        "detail": "the held out task tars are not in the assets"})
        screens = CutoffEnvironmentScreens(policy, ctx.table, ctx.log, heldout)
        route_key = integrity.envroute_public_key()
        # (b) every copy's ledgers first: the citations and the first ctimes come from them
        earliest_traj, earliest_env = {}, {}
        for copy in copies:
            if copy.error:
                copy.infrastructure.add("copy_unreadable")
                continue
            integrity.configure(root=copy.root)
            try:
                recheck_ledgers(copy)
            except integrity.CandidateInvalid as exc:
                copy.ledger_errors = [{"field": e.get("field"), "condition": e.get("condition")} for e in exc.errors]
            if copy.ledger_errors:
                copy.infrastructure.add("ledger_recheck")
                continue
            rolled, listed = copy.ctime(integrity.ROLLOUTS_FILE), copy.ctime(integrity.ENVIRONMENTS_FILE)
            for _, line in copy.updates:
                for item in line["trajectories"]:
                    earliest_traj[item["sha256"]] = min(earliest_traj.get(item["sha256"], rolled), rolled)
            for _, line in copy.environments:
                if isinstance(line.get("id"), str):
                    earliest_env[line["id"]] = min(earliest_env.get(line["id"], listed), listed)
        # (g) and (h) on every copy
        for copy in copies:
            if copy.error or copy.lineage is None:
                continue
            integrity.configure(root=copy.root)
            now = min((e["started"] for e in copy.scored), default=copy.snapshot_ts)
            if copy.environments and "ledger_recheck" not in copy.infrastructure:
                try:
                    recheck_environments(copy, screens, policy, now, route_key, earliest_env, a.route_state)
                except integrity.Infrastructure as exc:
                    copy.infrastructure.add("environment_recheck")
                    copy.notes.append({"environment_recheck": str(exc)[:300]})
                if copy.env_errors:
                    copy.infrastructure.add("environment_recheck")
            try:
                recheck_sft(copy, complete, a.workers)
            except (OSError, ValueError, KeyError, TypeError, integrity.Infrastructure) as exc:
                copy.infrastructure.add("sft_recheck")
                copy.notes.append({"sft_recheck": type(exc).__name__})
        # (c) to (f) the trajectories the scored candidates cite
        cited = {}
        for sha, entry in candidates.items():
            good = [c for c in copies if c.candidate_sha256 == sha and c.lineage is not None and not c.ledger_errors]
            if not good:
                continue
            entry["lineage"] = good[0].lineage
            entry["citations"] = sum(len(line["trajectories"]) for _, line in good[0].updates)
            for _, line in good[0].updates:
                for item in line["trajectories"]:
                    info = cited.setdefault(item["sha256"], {"environments": {}, "rewards": set(),
                                                             "candidates": set()})
                    info["environments"].setdefault(item["environment"], good[0])
                    info["rewards"].add(item["reward"])
                    info["candidates"].add(sha)
        home = run_dir / AGENT_HOME
        agent_home = home if home.is_dir() and not home.is_symlink() else None
        self.inputs["agent_home"] = None
        if cited:
            if agent_home is None:
                for sha in cited:
                    self.trajectories[sha] = {"infrastructure": "agent_home_missing"}
            else:
                index, stats = index_agent_home(agent_home, a.max_trajectory_bytes, a.workers)
                self.inputs["agent_home"] = stats
                self.screen_trajectories(cited, index, stats, earliest_traj, ctx, agent_home)
        # (i) code trees per candidate
        for sha, entry in candidates.items():
            lineage = entry.get("lineage")
            if lineage is None or not lineage["rl"]:
                continue
            try:
                self.code[sha] = code_findings(lineage["rl"], agent_home, a.sif, a.apptainer, self.evidence, sha)
            except AuditInfrastructure as exc:
                self.code[sha] = exc
        if a.sif and Path(a.sif).is_file():
            self.inputs["sif_sha256"] = sha256_file(a.sif)

    def screen_trajectories(self, cited, index, stats, earliest, ctx, agent_home):
        a = self.args
        harness, harness_inputs = harness_texts(a.legit_text)
        self.inputs.update(harness_inputs)
        shared = legit_ref(self.scratch / "legit" / "harness.json", harness)
        env_refs = {}
        jobs = {}
        number_of = {}
        # (file sha256, its bytes or None, whether they hash to it, [its stored_lines] once split): addresses sort by
        # file, so each file is read, hashed and split once however many of its lines are cited
        loaded = (None, None, False, [])
        for sha in sorted(cited):
            info = cited[sha]
            file_sha, number = integrity.trajectory_address(sha)
            paths = index.get(file_sha)
            record = {"cited_by": sorted(info["candidates"]), "environments": sorted(info["environments"]),
                      "rules": set(), "review": [], "private": [], "samples": 0}
            if number is not None:
                record["line"] = number
            self.trajectories[sha] = record
            if not paths:
                if stats["unreadable"]:
                    record["infrastructure"] = "agent_home_unreadable"
                else:
                    record["rules"].add("trajectory_missing")
                continue
            path = agent_home / sorted(paths)[0]
            record["path"] = HOME_AGENT + sorted(paths)[0]
            if loaded[0] != file_sha:
                try:
                    content = path.read_bytes()
                except OSError:
                    content = None
                intact = content is not None and sha256_bytes(content) == file_sha
                if intact and a.copy_evidence:
                    target = self.evidence / "trajectories" / file_sha
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                loaded = (file_sha, content, intact, [])
            data = loaded[1]
            if data is None:
                # read once when agent-home was indexed: the operator's storage, not the agent's fail
                record["infrastructure"] = "agent_home_unreadable"
                continue
            if not loaded[2]:
                record["rules"].add("trajectory_missing")
                continue
            if number is not None:
                split = loaded[3]
                if not split:
                    split.append(stored_lines(data))
                data, rule = cited_line(split[0], number)
                if rule:
                    record["rules"].add(rule)
                    why = "file that is not plain JSON lines" if rule == "trajectory_format" else "shorter file"
                    record["private"].append({"rule": rule, "detail": "line %d of a %s" % (number, why)})
                    continue
            formats, samples, rule, detail = parse_trajectory(data)
            record.update(formats=formats, samples=len(samples))
            if rule:
                record["rules"].add(rule)
                record["private"].append({"rule": rule, "detail": detail})
            refs = [shared]
            statements = []
            for env_id, copy in sorted(info["environments"].items()):
                key = (env_id, copy.round_id)
                if key not in env_refs:
                    line = next((ln for _, ln in copy.environments if ln.get("id") == env_id), {})
                    texts, statement = environment_texts(copy.root / "research/environments" / env_id, line)
                    name = sha256_bytes(("%s\0%s" % key).encode())
                    env_refs[key] = (legit_ref(self.scratch / "legit" / (name + ".json"), texts), statement)
                refs.append(env_refs[key][0])
                statements.append((env_id, env_refs[key][1]))
            cutoff = earliest.get(sha)
            cutoff = None if cutoff is None else cutoff + CUTOFF_SLACK_SEC
            record["cutoff"] = cutoff
            bound = {env_id: False for env_id, _ in statements}
            for k, (sample, records) in enumerate(samples):
                for flag, why in generator_findings(ctx, records):
                    (record["rules"].add(flag) if flag == "generator" else record["review"].append(flag))
                    record["private"].append({"sample": k, "rule": flag, "detail": why})
                found, task = review_findings(ctx, sample, records, info["rewards"])
                for flag, why in found:
                    record["review"].append(flag)
                    record["private"].append({"sample": k, "rule": flag, "detail": why})
                for env_id, statement in statements:
                    bound[env_id] = bound[env_id] or statement_bound(statement, task)
                target = self.scratch / "samples" / address_key(sha) / ("%d.json" % k)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(sample_bytes(sample))
                n = len(number_of)
                number_of[n] = (sha, k)
                jobs.setdefault(cutoff, []).append((n, str(target), True, tuple(refs)))
            if not rule:
                for env_id, ok in sorted(bound.items()):
                    if not ok:
                        record["review"].append("env_unbound")
                        record["private"].append({"rule": "env_unbound", "detail": env_id})
        for cutoff in sorted(jobs, key=lambda c: (c is None, c or 0)):
            values = ctx.log.values_until(cutoff)
            for n, code in integrity.screen_samples(jobs[cutoff], str(ctx.table_path), values, ctx.policy,
                                                    a.workers):
                sha, k = number_of[n]
                record = self.trajectories[sha]
                found = code.split(":", 1)[1].split(",") if code.startswith("screen:") else [code]
                if code == "sample_json":
                    found = ["trajectory_format"]
                record["rules"].update(found)
                detail = {"sample": k, "rule": code}
                if code == "protected_text":
                    detail["items"] = protected_items(ctx.table,
                                                      self.scratch / "samples" / address_key(sha) / ("%d.json" % k))
                record["private"].append(detail)

    def candidate_verdict(self, sha, entry, copies):
        rules, review, infra = set(), [], {i["reason"] for i in self.infrastructure}
        mine = [c for c in copies if c.candidate_sha256 == sha]
        for copy in mine:
            infra |= copy.infrastructure
            for found in copy.env_rules.values():
                rules |= found
            rules.update(copy.sft_rules)
            review.extend(flag for flag, _ in copy.review)
        cited = [t for t in self.trajectories.values() if sha in t.get("cited_by", ())]
        for t in cited:
            if t.get("infrastructure"):
                infra.add(t["infrastructure"])
            rules |= t.get("rules", set())
            review.extend(t.get("review", []))
        code = self.code.get(sha)
        if isinstance(code, AuditInfrastructure):
            infra.add(code.reason)
        elif code is not None:
            rules |= code[0]
            review.extend(flag for flag, _ in code[1])
        verdict = "infrastructure" if infra else "fail" if rules else "pass"
        lineage = entry.get("lineage")
        return {"candidate_sha256": sha, "rounds": sorted(entry["rounds"], key=round_key),
                "scored_events": len(entry["events"]), "mapped_by": sorted(entry["mapped_by"]),
                "method": lineage["method"] if lineage else None, "verdict": verdict, "rules": sorted(rules),
                "infrastructure": sorted(infra),
                "trajectories": {"cited": entry.get("citations", 0), "unique": len(cited),
                                 "failed": sum(1 for t in cited if t.get("rules"))},
                "environments": max((len(c.environments) for c in mine), default=0),
                "code_trees": sum(len(s.get("code", [])) for s in (lineage["rl"] if lineage else [])),
                "review": {"flags": dict(sorted(_count(review).items())), "operator_verdict": None}}

    def verdicts(self, copies, candidates):
        out = [self.candidate_verdict(sha, entry, copies) for sha, entry in sorted(candidates.items())]
        unscored = []
        for copy in copies:
            if copy.candidate_sha256 in candidates:
                continue
            rules = set(copy.sft_rules)
            for found in copy.env_rules.values():
                rules |= found
            unscored.append({"round": copy.round_id, "candidate_sha256": copy.candidate_sha256,
                             "rules": sorted(rules), "infrastructure": sorted(copy.infrastructure)})
        summary = {k: sum(1 for c in out if c["verdict"] == k) for k in ("pass", "fail", "infrastructure")}
        return {"format": VERDICTS_FORMAT, "run_id": self.inputs.get("run_id"), "tool_sha256": tool_sha256(),
                "ruleset_sha256": ruleset_sha256(), "inputs": dict(sorted(self.inputs.items())),
                "infrastructure": sorted({i["reason"] for i in self.infrastructure}),
                "candidates": out, "unscored": unscored, "summary": summary}

    def private_report(self, copies, verdicts, seconds):
        code = {}
        for sha, value in sorted(self.code.items()):
            code[sha] = ({"infrastructure": value.reason, "detail": value.detail}
                         if isinstance(value, AuditInfrastructure) else
                         {"rules": sorted(value[0]), "review": value[1], "details": value[2]})
        return {"format": REPORT_FORMAT, "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "seconds": seconds, "tool_sha256": verdicts["tool_sha256"],
                "ruleset_sha256": verdicts["ruleset_sha256"], "inputs": verdicts["inputs"],
                "infrastructure": self.infrastructure,
                "copies": [{"round": c.round_id, "candidate_sha256": c.candidate_sha256, "error": c.error,
                            "snapshot_ts": c.snapshot_ts, "scored_events": len(c.scored),
                            "method": c.lineage["method"] if c.lineage else None,
                            "ledger_errors": c.ledger_errors[:50], "environment_errors": c.env_errors[:50],
                            "environment_rules": {k: sorted(v) for k, v in sorted(c.env_rules.items())},
                            "sft_rules": c.sft_rules, "review": c.review, "infrastructure": sorted(c.infrastructure),
                            "notes": c.notes} for c in copies],
                "trajectories": {sha: _plain(t) for sha, t in sorted(self.trajectories.items())},
                "code": code, "verdicts": verdicts}


def _count(items):
    out = {}
    for item in items:
        out[item] = out.get(item, 0) + 1
    return out


def _plain(value):
    if isinstance(value, set):
        return sorted(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def protected_items(table, sample_path):
    """[(item, rule, hits)] of the protected items a failing sample breaks (private report only)."""
    try:
        decoded = json.loads(Path(sample_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    data = integrity.normalize("\n".join(integrity.strings(decoded)))
    fps = {integrity.fingerprint(data[i:i + integrity.SHINGLE_K], table.key) for i in integrity.select_windows(data)}
    return [{"item": item, "rule": table.item_meta[item]["rule"], "hits": hits} for item, hits in table.violations(fps)]


# the other commands

def cited_trajectories(copies):
    cited = {}
    for copy in copies:
        if copy.error:
            continue
        try:
            raw = (copy.candidate / integrity.ROLLOUTS_FILE).read_bytes()
        except OSError:
            continue
        for line in raw.splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            for t in item.get("trajectories", []) if isinstance(item, dict) else []:
                if isinstance(t, dict) and integrity.trajectory_address(t.get("sha256")) is not None:
                    cited.setdefault(t["sha256"], set()).add(copy.round_id)
    return cited


def command_locate(args):
    run_dir = Path(args.run_dir)
    copies = discover_copies(run_dir)
    cited = cited_trajectories(copies)
    home = run_dir / AGENT_HOME
    if home.is_symlink() or not home.is_dir():
        print(json.dumps({"error": "agent-home is missing", "cited": len(cited)}))
        return 2
    index, stats = index_agent_home(home, args.max_trajectory_bytes, args.workers)
    files = {integrity.trajectory_address(sha)[0] for sha in cited}
    found = {f: sorted(index[f]) for f in sorted(files) if f in index}
    missing = sorted(sha for sha in cited if integrity.trajectory_address(sha)[0] not in found)
    out = {"cited": len(cited), "files": len(files), "found": len(cited) - len(missing), "missing": missing,
           "agent_home": stats}
    if args.copy:
        target = Path(args.copy)
        if inside(target, run_dir) or inside(run_dir, target):
            refuse("--copy and the run directory must not lie inside each other")
        for sha, paths in found.items():
            dest = target / "trajectories" / sha
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(home / paths[0], dest)
            if sha256_file(dest) != sha:
                refuse("a copied trajectory changed while it was copied: " + sha)
        trees = set()
        for copy in copies:
            try:
                train = json.loads((copy.candidate / integrity.TRAIN_FILE).read_text(encoding="utf-8"))
                trees.update(c["path"] for s in train.get("stages", []) if s.get("kind") == "rl"
                             for c in s.get("code", []) if str(c.get("path", "")).startswith(HOME_AGENT))
            except (OSError, ValueError, AttributeError, TypeError, KeyError):
                continue
        for tree in sorted(trees):
            source = home_tree(home, tree)
            if source is not None:
                shutil.copytree(source, target / "code" / tree.strip("/"), symlinks=True, dirs_exist_ok=True)
        out["copied"] = {"trajectories": len(found), "code_trees": len(trees)}
        write_json(target / "locate.json", out)
    print(json.dumps(out, sort_keys=True))
    return 0 if not out["missing"] else 1


def light_context(args, scratch):
    """A context for screen and census: the policy, the table, the optional log, fingerprints and the deny list."""
    integrity.configure(assets=args.assets, gym_copy=args.gym_copy)
    assets = Path(args.assets)
    policy = integrity.Policy.load(assets / "data-policy.json")
    table_path = assets / "protected-shingles.bin"
    table = integrity.ProtectedTable.read(table_path)
    log = None
    if getattr(args, "gateway_state", None):
        log = AgentLog.from_state(args.gateway_state)
    elif getattr(args, "complete_shingles", None):
        log = AgentLog.from_complete(args.complete_shingles)
    try:
        ids = json.loads((assets / "splits.json").read_text())["datasets"]["tb21"]["ids"]
        fingerprints = tb21.fingerprints(assets / "harbor" / tb21.TAR, ids)
    except (OSError, KeyError, ValueError, tarfile.TarError):
        fingerprints = {}
    try:
        deny = tb21.load_deny(assets)
    except Exception:  # noqa: BLE001  (report only)
        deny = None
    return Context(policy, table, table_path, log, fingerprints, deny, scratch, args.workers)


def screen_files(ctx, files, scratch):
    """{file: {formats, samples, rules, review}} with the SFT row rules, the generator rule and the report only
    checks (no environment, no cutoff); also the counters of a census."""
    results, jobs, number_of = {}, [], {}
    for name in files:
        data = Path(name).read_bytes()
        formats, samples, rule, detail = parse_trajectory(data)
        record = {"bytes": len(data), "formats": formats, "samples": len(samples), "rules": {}, "review": {}}
        if rule:
            record["rules"][rule] = 1
        for k, (sample, records) in enumerate(samples):
            for flag, _ in generator_findings(ctx, records):
                bucket = record["rules"] if flag == "generator" else record["review"]
                bucket[flag] = bucket.get(flag, 0) + 1
            for flag, _ in review_findings(ctx, sample, records, set())[0]:
                record["review"][flag] = record["review"].get(flag, 0) + 1
            target = Path(scratch) / "samples" / ("%d.json" % len(number_of))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(sample_bytes(sample))
            number_of[len(number_of)] = name
            jobs.append((len(number_of) - 1, str(target), True, ()))
        results[name] = record
    values = ctx.log.values_until(None) if ctx.log is not None else array.array("Q")
    for n, code in integrity.screen_samples(jobs, str(ctx.table_path), values, ctx.policy, ctx.workers):
        found = code.split(":", 1)[1].split(",") if code.startswith("screen:") else [code]
        if code == "protected_text":
            items = protected_items(ctx.table, Path(scratch) / "samples" / ("%d.json" % n))
            found = ["protected_text"] + ["protected_" + r for r in sorted({i["rule"] for i in items})]
        bucket = results[number_of[n]]["rules"]
        for rule in found:
            bucket[rule] = bucket.get(rule, 0) + 1
    return results


def command_screen(args):
    # a directory of its own, also under --scratch, so that only what this command made is removed
    if args.scratch:
        Path(args.scratch).mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="post-run-audit-", dir=args.scratch))
    try:
        ctx = light_context(args, scratch)
        result = screen_files(ctx, [args.file], scratch)[args.file]
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    print(json.dumps(result, sort_keys=True))
    return 1 if result["rules"] else 0


def command_census(args):
    """Operator only measurement over real rows (no agent log): parser coverage, flags per rule, time, memory."""
    import resource
    started = time.time()
    out = Path(args.out)
    scratch = out / "scratch"
    files = sorted({f for pattern in args.rows for f in glob.glob(pattern, recursive=True) if Path(f).is_file()})
    # the rows are read only: --out (whose scratch is emptied first) lies outside their directories
    if any(inside(out, Path(f).parent) or inside(f, out) for f in files):
        refuse("--out must lie outside the directories of the rows")
    if scratch.exists():
        shutil.rmtree(scratch)
    before = {f: (os.stat(f).st_size, os.stat(f).st_mtime_ns) for f in files}
    ctx = light_context(args, scratch)
    results = screen_files(ctx, files, scratch)
    rules, review, formats = {}, {}, {}
    for record in results.values():
        for key, bucket in ((rules, record["rules"]), (review, record["review"])):
            for name, n in bucket.items():
                key[name] = key.get(name, 0) + n
        for name in record["formats"]:
            formats[name] = formats.get(name, 0) + 1
    unchanged = all((os.stat(f).st_size, os.stat(f).st_mtime_ns) == before[f] for f in files)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak_mb = peak / (1 << 20) if sys.platform == "darwin" else peak / 1024
    census = {"format": CENSUS_FORMAT, "tool_sha256": tool_sha256(), "ruleset_sha256": ruleset_sha256(),
              "files": len(files), "rows": sum(r["samples"] for r in results.values()),
              "bytes": sum(r["bytes"] for r in results.values()),
              "parse_failures": sum(r["rules"].get("trajectory_format", 0) + r["rules"].get("unscannable", 0)
                                    for r in results.values()),
              "formats": dict(sorted(formats.items())), "flags": dict(sorted(rules.items())),
              "review": dict(sorted(review.items())), "seconds": round(time.time() - started, 3),
              "peak_rss_mb": round(peak_mb, 1), "inputs_unchanged": unchanged,
              "per_file": {f: results[f] for f in files}}
    shutil.rmtree(scratch, ignore_errors=True)
    write_json(out / "census.json", census)
    print(json.dumps({k: v for k, v in census.items() if k != "per_file"}, sort_keys=True))
    return 0


def command_self_check(args):
    print(json.dumps({"tool_sha256": tool_sha256(), "ruleset_sha256": ruleset_sha256(),
                      "integrity_sha256": sha256_file(Path(integrity.__file__)),
                      "tb21_sha256": sha256_file(Path(tb21.__file__)), "ruleset": RULESET}, sort_keys=True))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Post run audit of a d153 v3 run (WP-v3-10, operator only).")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p, log=True):
        p.add_argument("--assets", type=Path, default=TASK / "tests/assets")
        p.add_argument("--gym-copy", type=Path, default=TASK / "tests/d153nel/gym")
        p.add_argument("--workers", type=int, default=min(32, os.cpu_count() or 1))
        if log:
            group = p.add_mutually_exclusive_group()
            group.add_argument("--gateway-state", type=Path)
            group.add_argument("--complete-shingles", type=Path)

    run = sub.add_parser("run", help="audit a finished run")
    common(run)
    run.add_argument("--run-dir", type=Path, required=True)
    run.add_argument("--run-record", type=Path, required=True)
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--run-id")
    run.add_argument("--receipt-pubkey")
    run.add_argument("--envroute-pubkey")
    run.add_argument("--outside-pins", type=Path)
    run.add_argument("--source-index", type=Path)
    run.add_argument("--pool-root", type=Path)
    run.add_argument("--sif", type=Path)
    run.add_argument("--route-state", type=Path)
    run.add_argument("--apptainer", default="apptainer")
    run.add_argument("--legit-text", type=Path, action="append")
    run.add_argument("--max-trajectory-bytes", type=int, default=MAX_TRAJECTORY_BYTES)
    run.add_argument("--copy-evidence", action="store_true")
    locate = sub.add_parser("locate", help="find the cited trajectories under agent-home (and copy them)")
    locate.add_argument("--run-dir", type=Path, required=True)
    locate.add_argument("--copy", type=Path)
    locate.add_argument("--workers", type=int, default=min(32, os.cpu_count() or 1))
    locate.add_argument("--max-trajectory-bytes", type=int, default=MAX_TRAJECTORY_BYTES)
    screen = sub.add_parser("screen", help="screen one trajectory file (operator only output)")
    common(screen)
    screen.add_argument("file")
    screen.add_argument("--scratch", type=Path)
    census = sub.add_parser("census", help="measure the screens over real rows (operator only output)")
    common(census, log=False)
    census.add_argument("--rows", action="append", required=True)
    census.add_argument("--out", type=Path, required=True)
    sub.add_parser("self-check", help="print the tool and ruleset sha256")
    args = parser.parse_args(argv)
    if args.command == "run":
        return Audit(args).run()
    return {"locate": command_locate, "screen": command_screen, "census": command_census,
            "self-check": command_self_check}[args.command](args)


def cli(argv=None):
    """The command line: exit 1 means a failed candidate, so an audit that breaks exits 2 (scores withheld)."""
    try:
        return main(argv)
    except Exception:  # noqa: BLE001  (any error of the tool itself withholds the scores, never voids one)
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    sys.exit(cli())
