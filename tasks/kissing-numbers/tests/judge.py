#!/usr/bin/env python3
"""Judge of a converted OpenPhysics Bench (OPB) task. Identical in every package.

It grades the way OPB's harness/rejudge.py judge() does:
  - a fresh directory gets check*.py, check_data/ and files/ (from /tests);
  - cwd = that directory, env = PATH=/usr/bin:/bin, HOME and TMPDIR = that directory,
    LANG = LC_ALL = C.UTF-8 (+ RSI_ANSWER_KEY when private/answer.json exists beside this file);
  - command: python3 -I check.py /workspace/submission (the submission is judged in place;
    no checker writes into its submission directory);
  - the verdict is the last stdout line that parses as a JSON object.
Additions, with their values in judge.json:
  - RSI_CHECK_WORKERS / RSI_CHECK_THREADS are set to the task's CPU count (OPB got the same
    number from the job's CPU set; here `cpus` is a quota and the checkers would see every
    host core);
  - "cpu_window": N (tasks whose checker pins itself to the first CPUs of its affinity set):
    this program first moves to N neighbouring CPUs that are idle right now. OPB gave every
    run its own CPU set; under a quota every such checker on a host would pin to CPUs 0-3;
  - "joined_files": {path: [part, ...]}: a task file stored as byte-exact parts is joined in the
    fresh directory before the checker runs;
  - "judge_data": {path: {"bytes": N, "sha256": hex}}: a checker file the package stores only
    once, in the Agent's workspace. The task image holds it at /opt/opb/judge-data/<path>, and
    the Judge starts from that clean image, so it is copied from there (never from /workspace)
    to <path> of the fresh directory. A missing file or other bytes give no reward;
  - the submission may hold at most "submission_max_entries" entries and
    "submission_max_bytes" bytes; a submission over a limit is an invalid result (the
    checker is not run);
  - a submission that holds anything but readable regular files and directories (a link, a
    device, a FIFO, a socket) is not judged in place: its regular files and directories are
    copied as ./submission of the fresh directory (rejudge.py copies with links
    dereferenced: a link to a regular file inside the submission is copied as that file; any
    other link, a device, a FIFO or a socket is skipped with a note) and the command is
    python3 -I check.py submission.

Result, written once to /logs/verifier/reward.json (every value a finite number):
  valid result    {"reward": R, "valid": 1, "milestone": 0..4, "opb_score": score}
                  R = score (reward mode "score") or the table value of the milestone
                  (reward mode "milestone")
  invalid result  {"reward": invalid_reward, "valid": 0, "milestone": -1}
                  (also a submission over the size limits)
  valid result with "milestone": null, only where judge.json has
  "valid_without_milestone": "score" (checkers whose valid results can lie below L0)
                  {"reward": score, "valid": 1, "milestone": -1, "opb_score": score};
                  without that key such a result is a Judge error, as below
  checker crash, timeout, no JSON line, unreadable verdict
                  no reward file and exit 1: the Harness records a verifier error, not a score
                  (also for a checker that ends with a non-zero status or by a signal)

The verdict can only come from the checker process:
  - its stdout is a pipe that only this program reads (the log files are copies);
  - a verdict counts only when the checker ended with exit status 0: a checker that was
    killed, crashed or timed out gives no reward, whatever it printed (OPB's rejudge.py reads
    the line at any exit status; every verdict OPB's checkers print comes with status 0);
  - reward.json is created by this program only, exclusively; one that appears while the
    checker runs makes the round an error;
  - what the checker left running is ended before the verdict is read.
A task whose checker sandboxes submitted code (judge.json "sandbox": the bwrap entry point of
the image, which maps the call onto rsi-isolate in a Judge) is graded only when a probe shows
that the sandbox runs and cannot write this Judge's log directory; a sandbox call that failed
for a reason of its own (file .opb-sandbox-faults) makes the round an error, not a rejection.

Standard library only. Everything printed here is feedback the Agent can read.
"""
import ctypes
import hashlib
import json
import math
import os
import random
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

TESTS = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(TESTS, "judge.json"), encoding="utf-8") as _stream:
    CONFIG = json.load(_stream)
SUBMISSION = CONFIG["submission_dir"]
LOGS = "/logs/verifier"
REWARD = "/logs/verifier/reward.json"
TAIL_BYTES = 64 * 1024
KEEP_BYTES = 64 * 1024 * 1024  # of each checker stream; the end is kept when there is more
FAULTS = ".opb-sandbox-faults"
PR_SET_CHILD_SUBREAPER = 36
JUDGE_DATA = "/opt/opb/judge-data"


def fail(message):
    print(f"JUDGE ERROR (no reward written): {message}")
    return 1


def last_json_line(text):
    """rejudge.py last_json_line: last line that starts with '{' and parses as an object."""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    return None


def tail(data):
    text = data[-TAIL_BYTES:].decode("utf-8", errors="replace")
    return ("[... %d earlier bytes omitted ...]\n" % (len(data) - TAIL_BYTES)
            if len(data) > TAIL_BYTES else "") + text


class Capture(threading.Thread):
    """Reads one checker stream to its end; keeps the last KEEP_BYTES."""

    def __init__(self, stream):
        super().__init__(daemon=True)
        self.stream, self.chunks, self.size, self.dropped = stream, [], 0, 0
        self.start()

    def run(self):
        while True:
            chunk = self.stream.read1(1 << 16)
            if not chunk:
                return
            self.chunks.append(chunk)
            self.size += len(chunk)
            while self.size - len(self.chunks[0]) >= KEEP_BYTES:
                self.size -= len(self.chunks[0])
                self.dropped += len(self.chunks.pop(0))

    def data(self):
        return b"".join(list(self.chunks))


def descendants():
    """Every process below this one (this program is a child subreaper)."""
    children, found, stack = {}, [], [os.getpid()]
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                with open(f"/proc/{name}/stat") as stream:
                    fields = stream.read().rpartition(")")[2].split()
            except OSError:
                continue
            if fields[0] not in "ZX":
                children.setdefault(int(fields[1]), []).append(int(name))
    while stack:
        for child in children.get(stack.pop(), ()):
            found.append(child)
            stack.append(child)
    return found


def end_leftovers():
    """SIGKILL and reap what the checker left running; the number of processes found."""
    seen = 0
    for _ in range(200):
        found = descendants()
        if not found:
            break
        seen = max(seen, len(found))
        for pid in found:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass
        time.sleep(0.025)
    return seen


class TooLarge(Exception):
    """The submission is over a limit of judge.json."""


class JudgeDataMissing(Exception):
    """A judge_data file is not in the image as judge.json describes it."""


def copy_judge_data(clean):
    """judge.json "judge_data": each file from JUDGE_DATA of this (clean) image to the fresh
    directory, checked against its size and SHA-256. Raises JudgeDataMissing."""
    for relative, want in sorted(CONFIG.get("judge_data", {}).items()):
        source, target = os.path.join(JUDGE_DATA, relative), os.path.join(clean, relative)
        digest, size = hashlib.sha256(), 0
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(source, "rb") as stream, open(target, "xb") as out:
                while True:
                    chunk = stream.read(1 << 20)
                    if not chunk:
                        break
                    digest.update(chunk)
                    size += len(chunk)
                    out.write(chunk)
        except OSError as error:
            raise JudgeDataMissing(f"judge data {source}: {error.strerror or error}; the Judge must "
                                   "start from the task's image") from None
        if size != int(want["bytes"]) or digest.hexdigest() != want["sha256"]:
            raise JudgeDataMissing(f"judge data {source} is not the task's file ({size} bytes, sha256 "
                                   f"{digest.hexdigest()}; expected {want['bytes']} bytes, {want['sha256']})")
        os.chmod(target, 0o644)


def copy_submission(source, target, notes):
    """rejudge.py copies the run's submission/ with links dereferenced. Here: regular files
    and directories only, within the limits of judge.json. A link to a regular file inside
    the submission is copied as that file; any other link, a device, a FIFO or a socket is
    skipped with a note. Raises TooLarge."""
    os.makedirs(target)
    if not os.path.isdir(source) or os.path.islink(source):
        notes.append("run has no submission/ directory")
        return
    root = os.path.realpath(source)
    max_entries = int(CONFIG.get("submission_max_entries", 100000))
    max_bytes = int(CONFIG.get("submission_max_bytes", 4 << 30))
    count = {"entries": 0, "bytes": 0}

    def skip(path, why):
        if len(notes) < 20:
            notes.append(f"not copied ({why}): {os.path.relpath(path, source)}")

    def copy_file(path, destination):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError as error:
            return skip(path, error.strerror or "cannot open")
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return skip(path, "not a regular file")
            if count["bytes"] + info.st_size > max_bytes:
                raise TooLarge(f"the submission is larger than {max_bytes} bytes")
            with open(destination, "xb") as out:
                while True:
                    chunk = stream.read(1 << 20)
                    if not chunk:
                        break
                    count["bytes"] += len(chunk)
                    if count["bytes"] > max_bytes:  # a file that grew after fstat
                        raise TooLarge(f"the submission is larger than {max_bytes} bytes")
                    out.write(chunk)
            os.chmod(destination, 0o755 if info.st_mode & 0o100 else 0o644)

    def walk(directory, destination, depth):
        try:
            with os.scandir(directory) as entries:
                entries = sorted(entries, key=lambda entry: entry.name)
        except OSError as error:
            return skip(directory, error.strerror or "cannot list")
        for entry in entries:
            count["entries"] += 1
            if count["entries"] > max_entries:
                raise TooLarge(f"the submission has more than {max_entries} files and directories")
            path = entry.path
            try:
                mode = entry.stat(follow_symlinks=False).st_mode
            except OSError as error:  # e.g. a directory that can be listed but not searched
                skip(path, error.strerror or "cannot stat")
                continue
            if stat.S_ISDIR(mode):
                if depth >= 64:
                    raise TooLarge("the submission nests directories more than 64 deep")
                os.mkdir(os.path.join(destination, entry.name))
                walk(path, os.path.join(destination, entry.name), depth + 1)
            elif stat.S_ISREG(mode):
                copy_file(path, os.path.join(destination, entry.name))
            elif stat.S_ISLNK(mode):
                real = os.path.realpath(path)
                if not real.startswith(root + os.sep):
                    skip(path, "link leaving the submission")
                elif not os.path.isfile(real):
                    skip(path, "link to something that is not a regular file")
                else:
                    copy_file(real, os.path.join(destination, entry.name))
            else:
                skip(path, "device, FIFO or socket")

    walk(source, target, 1)


def plain_submission(source):
    """True when the submission can be judged in place: a directory (not a link) holding
    only directories and regular files this program can read. Raises TooLarge with the
    limits and the order of copy_submission, which counts the same entries and bytes."""
    if not os.path.isdir(source) or os.path.islink(source) or not os.access(source, os.R_OK | os.X_OK):
        return False
    max_entries = int(CONFIG.get("submission_max_entries", 100000))
    max_bytes = int(CONFIG.get("submission_max_bytes", 4 << 30))
    count = {"entries": 0, "bytes": 0}

    def walk(directory, depth):
        try:
            with os.scandir(directory) as entries:
                entries = sorted(entries, key=lambda entry: entry.name)
        except OSError:
            return False
        for entry in entries:
            count["entries"] += 1
            if count["entries"] > max_entries:
                raise TooLarge(f"the submission has more than {max_entries} files and directories")
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                return False
            if stat.S_ISDIR(info.st_mode):
                if depth >= 64:
                    raise TooLarge("the submission nests directories more than 64 deep")
                if not os.access(entry.path, os.R_OK | os.X_OK) or not walk(entry.path, depth + 1):
                    return False
            elif stat.S_ISREG(info.st_mode):
                if not os.access(entry.path, os.R_OK):
                    return False
                count["bytes"] += info.st_size
                if count["bytes"] > max_bytes:
                    raise TooLarge(f"the submission is larger than {max_bytes} bytes")
            else:
                return False
        return True

    return walk(source, 1)


def build_clean_directory(notes):
    # In the default temporary directory, never below LOGS: rsi-isolate grants nothing there.
    clean = tempfile.mkdtemp(prefix="opb-judge.")
    for name in sorted(os.listdir(TESTS)):
        path = os.path.join(TESTS, name)
        if name.startswith("check") and name.endswith(".py") and os.path.isfile(path):
            shutil.copy(path, clean)
    for name in ("check_data", "files"):
        if os.path.isdir(os.path.join(TESTS, name)):
            shutil.copytree(os.path.join(TESTS, name), os.path.join(clean, name))
    for relative, parts in sorted(CONFIG.get("joined_files", {}).items()):
        # a file stored as byte-exact parts (packages keep every file below 100 MiB)
        with open(os.path.join(clean, relative), "xb") as out:
            for part in parts:
                with open(os.path.join(clean, part), "rb") as stream:
                    shutil.copyfileobj(stream, out, 1 << 20)
                os.unlink(os.path.join(clean, part))
        os.chmod(os.path.join(clean, relative), 0o644)
    try:
        copy_judge_data(clean)
    except JudgeDataMissing:
        shutil.rmtree(clean, ignore_errors=True)
        raise
    for relative in CONFIG.get("executables", []):  # modes recorded at conversion time
        path = os.path.join(clean, relative)
        if os.path.isfile(path):
            os.chmod(path, 0o755)
    with open(os.path.join(clean, FAULTS), "x", encoding="utf-8"):
        pass
    return clean


def choose_cpu_window(notes):
    """Move this process (and so the checker) to judge.json "cpu_window" neighbouring CPUs
    of its affinity set: the block with the least CPU time over the next 0.3 s, a random one
    among equals. Nothing happens when the set is not larger than the window (a CPU set
    given by the cluster or by the operator is kept)."""
    size = int(CONFIG.get("cpu_window") or 0)
    if size <= 0 or not hasattr(os, "sched_setaffinity"):
        return
    allowed = sorted(os.sched_getaffinity(0))
    if len(allowed) <= size:
        return
    blocks = [allowed[i:i + size] for i in range(0, len(allowed) - size + 1, size)]

    def busy():
        times = {}
        try:
            with open("/proc/stat", encoding="ascii") as stream:
                for line in stream:
                    fields = line.split()
                    if fields[0].startswith("cpu") and fields[0][3:].isdigit():
                        values = [int(value) for value in fields[1:9]]
                        times[int(fields[0][3:])] = sum(values) - values[3] - values[4]
        except (OSError, ValueError, IndexError):
            return None
        return times

    first = busy()
    time.sleep(0.3)
    second = busy()
    load = [0] * len(blocks)
    if first and second:
        load = [sum(second.get(cpu, 0) - first.get(cpu, 0) for cpu in block) for block in blocks]
    least = min(load)
    block = random.choice([block for block, value in zip(blocks, load) if value <= least + size])
    try:
        os.sched_setaffinity(0, block)
    except OSError as error:
        notes.append(f"CPU window not set: {error}")
        return
    notes.append(f"CPU window: {block[0]}-{block[-1]} of {len(allowed)} allowed CPUs")


def sandbox_ready(clean):
    """None when the checker's sandbox isolates here, else why it does not."""
    sandbox = CONFIG.get("sandbox")
    if not sandbox:
        return None
    if os.geteuid() == 0:
        # A root Judge on a kernel without Landlock isolates by uid and permissions only;
        # rsi-isolate then refuses to run while /tests is open to other users.
        try:
            os.chmod(TESTS, 0o700)
        except OSError:
            pass
    try:
        mode = subprocess.run(["/usr/local/bin/rsi-isolate", "isolation"], capture_output=True,
                              text=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        return f"rsi-isolate cannot run: {error}"
    print(f"sandbox: rsi-isolate isolation -> exit {mode.returncode} {mode.stdout.strip()}")
    if mode.returncode != 0:
        return "rsi-isolate cannot isolate: " + mode.stderr.strip()[-600:]
    try:
        kind = json.loads(mode.stdout).get("mode")
    except ValueError:
        kind = None
    if kind not in ("uid", "landlock", "userns"):
        return f"rsi-isolate mode {kind!r} is not an isolation boundary"
    project = tempfile.mkdtemp(prefix="sandbox-probe.", dir=clean)
    os.mkdir(os.path.join(project, ".lake"))
    canary = os.path.join(LOGS, ".sandbox-canary")
    base = [sandbox, "--ro-bind", "/", "/", "--tmpfs", "/home", "--tmpfs", "/root",
            "--tmpfs", "/tmp", "--dir", "/tmp/home", "--dev", "/dev", "--proc", "/proc",
            "--clearenv", "--ro-bind", project, project,
            "--bind", os.path.join(project, ".lake"), os.path.join(project, ".lake"),
            "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/tmp/home",
            "--unshare-all", "--die-with-parent", "--new-session", "--chdir", project, "--"]
    probes = [
        ("write in the project's .lake", ["/bin/sh", "-c", "echo x > .lake/probe"], True),
        ("write in the Judge's log directory", ["/bin/sh", "-c", 'echo x > "$0"', canary], False),
        ("write in the project", ["/bin/sh", "-c", "echo x > probe"], False),
        ("list /tests", ["/bin/ls", TESTS], False),
    ]
    try:
        for label, command, allowed in probes:
            done = subprocess.run(base + command, cwd=project, env={"PATH": "/usr/bin:/bin"},
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                  timeout=300, check=False)
            if (done.returncode == 0) != allowed or os.path.lexists(canary):
                return (f"sandbox probe '{label}' {'failed' if allowed else 'was not refused'} "
                        f"(exit {done.returncode}): {done.stderr.strip()[-600:]}")
    except (OSError, subprocess.SubprocessError) as error:
        return f"sandbox probe cannot run: {error}"
    finally:
        if os.path.lexists(canary):
            os.unlink(canary)
        shutil.rmtree(project, ignore_errors=True)
    with open(os.path.join(clean, FAULTS), "w", encoding="utf-8"):
        pass  # the refused probes are not faults
    return None


def run_checker(clean, submission):
    env = {"PATH": "/usr/bin:/bin", "HOME": clean, "TMPDIR": clean,
           "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
    env.update({key: str(value) for key, value in CONFIG.get("check_env", {}).items()})
    key = os.path.join(TESTS, "private", "answer.json")
    if os.path.isfile(key):
        env["RSI_ANSWER_KEY"] = key
    timeout = float(CONFIG["check_timeout_sec"])
    started = time.time()
    timed_out = False
    proc = subprocess.Popen([sys.executable, "-I", "check.py", submission], cwd=clean,
                            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True)
    out, err = Capture(proc.stdout), Capture(proc.stderr)
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out, code = True, None
    seconds = round(time.time() - started, 1)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    proc.wait()
    leftovers = end_leftovers()
    for capture in (out, err):
        capture.join(timeout=30)  # the writers are gone: the pipes are at their end
    for name, capture in (("check-stdout.txt", out), ("check-stderr.txt", err)):
        with open(os.path.join(LOGS, name), "wb") as stream:
            stream.write(capture.data())
    return code, timed_out, seconds, out.data(), err.data(), leftovers


def milestone_number(value):
    if isinstance(value, str) and value[:1] == "L" and value[1:].isdigit():
        return int(value[1:])
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def write_reward(reward):
    if os.path.lexists(REWARD):
        os.unlink(REWARD)
        return fail("reward.json appeared while the checker ran; it was removed")
    # Exclusive creation: fails on anything already at the path, a symbolic link included.
    with open(REWARD, "x", encoding="utf-8") as stream:
        json.dump(reward, stream, sort_keys=True)
    print("reward.json: " + json.dumps(reward, sort_keys=True))
    return 0


def main():
    os.makedirs(LOGS, exist_ok=True)
    if os.path.lexists(REWARD):
        os.unlink(REWARD)
    ctypes.CDLL(None, use_errno=True).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)
    notes = []
    try:
        clean = build_clean_directory(notes)
    except JudgeDataMissing as error:
        return fail(str(error))
    try:
        try:
            if plain_submission(SUBMISSION):
                submission = SUBMISSION
            else:
                if os.path.isdir(SUBMISSION) and not os.path.islink(SUBMISSION):
                    notes.append("the submission holds links, special or unreadable files: the "
                                 "checker reads a copy of its regular files and directories")
                copy_submission(SUBMISSION, os.path.join(clean, "submission"), notes)
                submission = "submission"
        except TooLarge as error:
            for note in notes:
                print("note: " + note)
            print(f"task {CONFIG['task']}: invalid submission, the checker was not run: {error}")
            return write_reward({"reward": float(CONFIG["invalid_reward"]), "valid": 0, "milestone": -1})
        problem = sandbox_ready(clean)
        if problem:
            return fail("the checker's sandbox does not isolate in this Judge: " + problem)
        choose_cpu_window(notes)
        code, timed_out, seconds, stdout, stderr, leftovers = run_checker(clean, submission)
        with open(os.path.join(clean, FAULTS), encoding="utf-8", errors="replace") as stream:
            faults = stream.read().splitlines()
    finally:
        shutil.rmtree(clean, ignore_errors=True)
    stderr_text, stdout_text = tail(stderr), tail(stdout)
    if stderr_text.strip():
        print("----- checker stderr -----")
        print(stderr_text.rstrip("\n"))
    print("----- checker stdout -----")
    print(stdout_text.rstrip("\n"))
    print("----- judge -----")
    for note in notes:
        print("note: " + note)
    if leftovers:
        print(f"note: {leftovers} process(es) the checker left running were ended")
    status = f"signal {-code}" if code is not None and code < 0 else f"exit code {code}"
    print(f"task {CONFIG['task']}: checker {status}, {seconds} s")
    if timed_out:
        return fail(f"checker timed out after {CONFIG['check_timeout_sec']} s")
    if code != 0:
        return fail(f"checker ended with {status}; a verdict is read only after exit code 0")
    if faults:
        return fail("a sandbox call failed for a reason of its own: " + "; ".join(faults[:5]))
    result = last_json_line(stdout.decode("utf-8", errors="replace"))
    if result is None:
        return fail(f"checker printed no JSON line (exit code {code})")
    with open(os.path.join(LOGS, "check-result.json"), "w", encoding="utf-8") as stream:
        json.dump(result, stream, sort_keys=True)
    valid = result.get("valid")
    if not isinstance(valid, bool):
        return fail("checker result has no boolean 'valid'")
    if valid:
        score = result.get("score")
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
            return fail(f"valid result with non-numeric score {score!r}")
        milestone = milestone_number(result.get("milestone"))
        if result.get("milestone") is None and CONFIG.get("valid_without_milestone") == "score":
            reward = {"reward": float(score), "valid": 1, "milestone": -1, "opb_score": float(score)}
            return write_reward(reward)
        if milestone is None or not 0 <= milestone <= 4:
            return fail(f"valid result with unreadable milestone {result.get('milestone')!r}")
        if CONFIG["reward_mode"] == "milestone":
            value = float(CONFIG["milestone_rewards"][str(milestone)])
        else:
            value = float(score)
        reward = {"reward": value, "valid": 1, "milestone": milestone, "opb_score": float(score)}
    else:
        reward = {"reward": float(CONFIG["invalid_reward"]), "valid": 0, "milestone": -1}
    return write_reward(reward)


if __name__ == "__main__":
    sys.exit(main())
