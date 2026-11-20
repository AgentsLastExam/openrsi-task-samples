#!/usr/bin/env python3
"""Exact proof grading with the pinned Lean comparator. Standard library only."""
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
PROJECT = HERE / "files" / "lean"
LEAN_ENV = Path("/opt/lean-env")
TOOLCHAIN_BIN = LEAN_ENV / "elan" / "toolchains" / "leanprover--lean4---v4.35.0" / "bin"
PROJECT_FILES = ("lakefile.toml", "lake-manifest.json", "lean-toolchain",
                 "HelicityDefinitions.lean", "Challenge.lean")
MAX_BYTES = 262_144
CHECK_TIMEOUT = 3500
TIMEOUT_FIRST = 1800
TIMEOUT_EACH = 900
MAX_OUTPUT_BYTES = 4_000_000
PERMITTED_AXIOMS = ["propext", "Quot.sound", "Classical.choice"]

BUILTIN_RECORDS = {'schema': 1, 'task': 'lean-taylor-helicity', 'frozen_on': '2026-11-07', 'track': 'known-theorem graded formalization; no new-physics claim', 'published_records': [{'id': 'ideal_limit_conservation', 'value': 'For every bounded simply connected C1,1 source domain and weak ideal limit of viscous-resistive Leray-Hopf MHD solutions, the helicity of every L-infinity-in-time H1 vector potential is a.e. constant in time.', 'match_tol': 0, 'source': 'https://www.crm.cat/wp-content/uploads/2025/07/Taylorconjecture.pdf', 'publication_date': '2020-01', 'published_online': '2019-05-06', 'venue': 'Communications in Mathematical Physics 373, 707-738', 'location': 'Theorem 1.2, Definition 1.1, Definition 2.13; Section 4', 'paper_sha256': '0de38409181c1358f4e6b9f28b9a4db3cebed613cdf6bf06cd5d555e368cfe8a', 'history': []}], 'formal_frontier': {'as_of': '2026-11-07', 'finding': 'No completed public formalization of the main theorem located in the audited corpora. Negative search is not a priority claim.', 'public_target_score': 0, 'curator_incumbent_score': 8, 'incumbent_rungs': ['gauge_stability'], 'match_tol': 0, 'history': []}, 'theorems': {'gauge_stability': 8, 'smooth_balance': 12, 'small_resistivity_bound': 15, 'ball_curl_inverse': 20, 'ball_ideal_compactness': 25, 'taylor_ideal_limit': 20}, 'baseline': 'baseline_zero (unscored)', 'milestones': {'L0': 'compiling source, no scored declaration', 'L1': 'baseline_zero checked, score 0', 'L2': 'score 8, matches private gauge-stability incumbent', 'L3': 'score > 8 and < 100', 'L4': 'all six scored declarations, score 100'}, 'lean': '4.35.0', 'mathlib': '56a005855ea17e0b0958f73ec801ae140b0a1679', 'physlean': '4a0b4acf65e13854b5c99a167749d295f849c958', 'scoring_note': 'Points measure additional checked formalization. Matching the incumbent earns 8, at most 30; later rungs are independent of which other declarations are submitted.'}

THEOREMS = BUILTIN_RECORDS["theorems"]
BASELINE = "TaylorHelicity.baseline_zero"
BUILTIN_RECORD_BYTES = (json.dumps(BUILTIN_RECORDS, indent=2, ensure_ascii=False) + "\n").encode()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate ledger key")
        result[key] = value
    return result


def records():
    ledger = HERE / "private" / "records.json"
    fallback = not ledger.exists()
    raw = BUILTIN_RECORD_BYTES if fallback else ledger.read_bytes()
    data = json.loads(raw, object_pairs_hook=unique_object)
    if data != BUILTIN_RECORDS:
        raise ValueError("ledger differs from frozen checker records")
    return hashlib.sha256(raw).hexdigest()[:12], fallback


def report(valid, version, message, score=0, accepted=(), timings=None):
    milestone = ("L4" if score == 100 else "L3" if score > 8 else "L2" if score == 8
                 else "L1" if BASELINE in accepted else "L0")
    print(json.dumps({"valid": valid, "level": "A" if valid else None,
                      "milestone": milestone if valid else None,
                      "score": score if valid else 0, "message": message[:4000],
                      "records_version": version, "accepted": list(accepted),
                      "timings_seconds": timings or {}}, ensure_ascii=False))
    return 0


def mask_comments_strings(text):
    """Mask Lean literals/comments without swallowing later declarations.

    In particular, a double quote inside a character or raw-string literal is
    not the start/end of an ordinary string. This scanner schedules comparisons;
    it never decides whether a theorem is correct.
    """
    out = []
    i, depth = 0, 0
    # Iterative states also handle nested terms/literals in s!"...{term}...".
    # No Python recursion is used, even for maximally nested input.
    strings = []
    raw_literal = re.compile(r'r(#*)"')
    char_literal = re.compile(
        r"'(?:[^'\\\r\n]|\\(?:x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|"
        r"u\{[0-9a-fA-F]+\}|[^\r\n]))'")
    while i < len(text):
        if depth:
            if text.startswith("/-", i):
                depth += 1
                i += 2
            elif text.startswith("-/", i):
                depth -= 1
                i += 2
            else:
                i += 1
            out.append(" ")
        elif strings and strings[-1][0] == "string":
            if text[i] == "\\":
                i += 2
            elif text[i] == '"':
                strings.pop()
                i += 1
            elif strings[-1][1] and text[i] == "{":
                if text.startswith("{{", i):
                    i += 2
                else:
                    strings.append(("term", 1))
                    i += 1
            else:
                i += 1
        elif text.startswith("/-", i):
            depth = 1
            i += 2
            out.append(" ")
        elif text.startswith("--", i):
            # Lean ends line comments at LF; a bare CR remains in the comment.
            end = text.find("\n", i)
            i = len(text) if end == -1 else end
            out.append(" ")
        elif text[i] == "r" and (i == 0 or not (text[i-1].isalnum() or text[i-1] in "_'")) and (
                raw_start := raw_literal.match(text, i)):
            terminator = '"' + raw_start.group(1)
            end = text.find(terminator, raw_start.end())
            i = len(text) if end == -1 else end + len(terminator)
            out.append(" ")
        elif text[i] == "'" and (i == 0 or not (text[i-1].isalnum() or text[i-1] in "_'")) and (
                char := char_literal.match(text, i)):
            i = char.end()
            out.append(" ")
        elif text[i] == "«":
            end = text.find("»", i + 1)
            if end == -1:
                if not strings:
                    out.append(" QUOTED_IDENTIFIER ")
                break
            identifier = text[i + 1:end]
            if not strings:
                out.append(identifier if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9.']*", identifier)
                           else " QUOTED_IDENTIFIER ")
            i = end + 1
        elif text[i] == '"':
            strings.append(("string", i > 0 and text[i-1] == "!"))
            i += 1
            out.append(" ")
        else:
            if strings:
                if text[i] == "{":
                    strings[-1] = ("term", strings[-1][1] + 1)
                elif text[i] == "}":
                    if strings[-1][1] == 1:
                        strings.pop()
                    else:
                        strings[-1] = ("term", strings[-1][1] - 1)
            else:
                out.append(text[i])
            i += 1
    return "".join(out)


FORBIDDEN = [
    (r"@\s*\[|\battribute\b", "attribute registration in submitted source"),
    (r"\b(?:Lean|System|IO|EIO|BaseIO|ST|EST|unsafeCast|evalConst|evalTerm|evalExpr)\b", "metaprogramming or IO API"),
    (r"\bdebug(?:»)?\s*\.\s*(?:«)?skipKernelTC\b", "kernel-check suppression"),
    (r"#\s*eval\b|\b(?:include_str|include_bytes|run_elab|run_cmd|run_tac|run_meta|meta|syntax|register_option|register_simp_attr|declare_aesop_rule_sets|(?:builtin_)?d?simproc(?:_decl)?|elab_rules|macro_rules|elab|macro|unsafe|initialize|builtin_initialize)\b", "custom code execution or elaborators"),
    (r"\bLean\.Elab\.Command\b|\b(?:command_elab|term_elab|tactic_elab|builtin_command_elab|builtin_term_elab|builtin_tactic|builtin_macro|app_unexpander|delab)\b", "custom elaborators"),
    (r"\bimport\s+(?:Challenge|Solution)\b", "importing a target module"),
    (r"\b(?:implemented_by|extern)\b", "external proof implementation"),
    (r"\b(?:native_decide|ofReduceBool|ofReduceNat)\b|\bdecide\s*\+native", "native computation in proofs"),
]


def run_comparator(cmd, work, env, timeout):
    """Bound output and wall time; terminate the complete process group on failure."""
    start = time.monotonic()
    proc = subprocess.Popen(cmd, cwd=work, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True)
    chunks = bytearray()
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ)
    cause = None
    try:
        while selector.get_map():
            remaining = timeout - (time.monotonic() - start)
            if remaining <= 0:
                cause = "timeout"
                break
            for key, _ in selector.select(min(remaining, 0.25)):
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                else:
                    chunks.extend(chunk)
                    if len(chunks) > MAX_OUTPUT_BYTES:
                        cause = "output limit"
                        break
            if cause:
                break
        if cause is None:
            try:
                proc.wait(timeout=max(0.001, timeout - (time.monotonic() - start)))
            except subprocess.TimeoutExpired:
                cause = "timeout"
    finally:
        # Also kill orphan descendants after a leader has exited.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        selector.close()
        proc.stdout.close()
    return (None if cause else proc.returncode), chunks.decode("utf-8", errors="replace"), \
        time.monotonic() - start, cause


def read_submission(path):
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Solution.lean must be a regular file, not a symlink or device")
        if info.st_size > MAX_BYTES:
            raise ValueError(f"Solution.lean exceeds {MAX_BYTES} bytes")
        raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("Solution.lean grew beyond the size limit")
    text = raw.decode("utf-8", errors="strict")
    if "\x00" in text:
        raise ValueError("NUL byte in source")
    return text


def lean_threads():
    """Stay within the caller's CPU allocation, including small Slurm jobs."""
    available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    try:
        allocated = max(1, int(os.environ.get("SLURM_CPUS_PER_TASK", available)))
    except ValueError:
        allocated = available
    return str(max(1, min(4, available, allocated)))


def main():
    version = hashlib.sha256(BUILTIN_RECORD_BYTES).hexdigest()[:12]
    try:
        version, fallback = records()
    except (OSError, ValueError) as exc:
        return report(False, version, str(exc))
    note = "; using built-in frozen records (ledger absent)" if fallback else ""
    sub = Path(sys.argv[1] if len(sys.argv) > 1 else "submission")
    try:
        text = read_submission(sub / "Solution.lean")
    except (OSError, ValueError) as exc:
        return report(False, version, str(exc) + note)
    code = mask_comments_strings(text)
    for pattern, what in FORBIDDEN:
        # Raw screening also covers executable interpolated-string antiquotations.
        # Reserved constructs in comments/strings are conservatively rejected too.
        if re.search(pattern, code) or re.search(pattern, text):
            return report(False, version, "forbidden construct: " + what + note)
    # Lean import lists may span lines and include multiple modules.
    tokens = re.findall(r"[A-Za-z_][A-Za-z_0-9.']*|[^\s]", code)
    command_starts = set("import public private protected noncomputable open namespace section end "
                         "theorem lemma def abbrev example set_option variable universe class structure "
                         "inductive instance attribute omit include export local scoped notation infix "
                         "infixl infixr prefix postfix mutual opaque axiom constant deriving module".split())
    for i, token in enumerate(tokens):
        if token != "import":
            continue
        j = i + 1
        while j < len(tokens) and tokens[j] not in command_starts and tokens[j] not in {"#", "@"}:
            mod = tokens[j]
            if mod != "HelicityDefinitions" and mod != "Mathlib" and not re.fullmatch(
                    r"Mathlib\.[A-Za-z_][A-Za-z_0-9.']*", mod):
                return report(False, version, "import outside permitted library surface" + note)
            j += 1
        if j == i + 1:
            return report(False, version, "empty or unsupported import list" + note)
    if not (TOOLCHAIN_BIN / "lake").is_file():
        return report(False, version, "pinned Lean toolchain is unavailable" + note)

    deadline = time.monotonic() + CHECK_TIMEOUT
    passed, failures, timings = [], {}, {}
    try:
        with tempfile.TemporaryDirectory(prefix="helicity-check-", dir=os.environ.get("TMPDIR")) as name:
            work = Path(name)
            for filename in PROJECT_FILES:
                shutil.copyfile(PROJECT / filename, work / filename)
            config_source = (work / "lakefile.toml").read_text()
            (work / "lakefile.toml").write_text(config_source.replace('"-j4"', '"-j' + lean_threads() + '"'))
            (work / "Solution.lean").write_text(text, encoding="utf-8")
            env = {"PATH": f"{TOOLCHAIN_BIN}:{LEAN_ENV}/bin:/usr/bin:/bin", "HOME": name,
                   "TMPDIR": name, "ELAN_HOME": str(LEAN_ENV / "elan"),
                   "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "LEAN_NUM_THREADS": lean_threads()}

            def compare(names, limit, tag):
                # Every trusted challenge is built from source in a fresh local store.
                # A previous solution build may have modified any writable build artifact.
                local_store = work / ".lake"
                if local_store.is_symlink():
                    local_store.unlink()
                elif local_store.exists():
                    shutil.rmtree(local_store)
                config = work / ("comparator_" + tag + ".json")
                config.write_text(json.dumps({"challenge_module": "Challenge", "solution_module": "Solution",
                    "theorem_names": ["TaylorHelicity.environment_guard"] + names, "permitted_axioms": PERMITTED_AXIOMS}))
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None, "", "total checker deadline"
                rc, out, elapsed, cause = run_comparator(
                    [str(TOOLCHAIN_BIN / "lake"), "comparator", "--config=" + str(config)],
                    work, env, min(limit, remaining))
                timings[tag] = round(elapsed, 3)
                errors = [line for line in out.splitlines() if line.lstrip().startswith("error")]
                why = cause or " | ".join(errors[:4]) or out[-700:]
                return rc, out, why

            # Token presence only schedules checks; only comparator exit status awards credit.
            # All definitions, theorem types, transitive axioms and kernel proofs are checked.
            names = ["TaylorHelicity." + key for key in THEOREMS if re.search(
                r"(?<![\w'])" + re.escape(key) + r"(?![\w'])", code)]
            if re.search(r"(?<![\w'])baseline_zero(?![\w'])", code):
                names.append(BASELINE)
            rc, out, why = compare(names, TIMEOUT_FIRST, "all")
            compiled = rc == 0
            if rc == 0:
                passed = names
            elif rc == 2 or len(names) <= 1 or time.monotonic() >= deadline:
                failures["all"] = why
            else:
                for theorem in sorted(names, key=lambda x: THEOREMS.get(x.split(".")[-1], 0), reverse=True):
                    rc, out, why = compare([theorem], TIMEOUT_EACH, theorem.split(".")[-1])
                    if rc == 0:
                        passed.append(theorem)
                    else:
                        failures[theorem] = why
                    if rc == 2 or time.monotonic() >= deadline:
                        break

    except (OSError, ValueError) as exc:
        return report(False, version, "checker error: " + str(exc) + note, timings=timings)

    score = sum(THEOREMS.get(name.split(".")[-1], 0) for name in passed)
    message = "accepted " + repr(passed)
    if failures:
        name, reason = next(iter(failures.items()))
        message += "; first rejection [" + name + "]: " + reason
    return report(bool(passed) or compiled, version, message + note, score, passed, timings)


if __name__ == "__main__":
    sys.exit(main())
