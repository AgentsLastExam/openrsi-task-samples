#!/usr/bin/env python3
"""Keep the judged submission for post-run re-verification. It never affects the verdict.

In a Judge round (no arguments): reads /workspace/submission without following links and
  - writes /logs/verifier/candidate-manifest.jsonl: one JSON line per entry, sorted by path
    (directory; regular file with size, SHA-256 and executable bit; link with its target;
    other or unreadable entry);
  - copies the regular files and directories to /logs/verifier/candidate/ when the submission
    has at most MAX_ENTRIES entries and MAX_BYTES bytes in regular files (links are recorded
    in the manifest, not copied);
  - prints "submission digest: sha256:<hex> ..." where <hex> is the SHA-256 of the manifest.
RSI-Harness keeps each round's /logs/verifier as verifier/agent-N/ of the run.

Operator side: `python3 retain_submission.py --digest DIR` prints the digest of DIR computed the
same way, to compare with the digest printed in the selected round.

Standard library only. Any failure prints one line and exits 0.
"""
import hashlib
import json
import os
import shutil
import signal
import stat
import sys

SUBMISSION = "/workspace/submission"
LOGS = "/logs/verifier"
MAX_ENTRIES = 10000
MAX_BYTES = 64 * 1024 * 1024
TIME_LIMIT = 300  # seconds


def file_sha256(path):
    digest = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        while True:
            chunk = stream.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def manifest(root):
    """Entries of root, depth first in sorted order; links are not followed."""
    entries = []

    def walk(directory, relative):
        try:
            with os.scandir(directory) as found:
                names = sorted(entry.name for entry in found)
        except OSError:
            entries.append({"path": relative or ".", "type": "unreadable"})
            return
        for name in names:
            path = os.path.join(directory, name)
            rel = os.path.join(relative, name) if relative else name
            try:
                info = os.lstat(path)
            except OSError:
                entries.append({"path": rel, "type": "unreadable"})
                continue
            if stat.S_ISDIR(info.st_mode):
                entries.append({"path": rel, "type": "dir"})
                walk(path, rel)
            elif stat.S_ISREG(info.st_mode):
                try:
                    sha = file_sha256(path)
                except OSError:
                    entries.append({"path": rel, "type": "unreadable"})
                    continue
                entries.append({"path": rel, "type": "file", "size": info.st_size, "sha256": sha,
                                "exec": bool(info.st_mode & 0o100)})
            elif stat.S_ISLNK(info.st_mode):
                entries.append({"path": rel, "type": "link", "target": os.readlink(path)})
            else:
                entries.append({"path": rel, "type": "other"})

    walk(root, "")
    return entries


def encode(entries):
    return "".join(json.dumps(entry, sort_keys=True) + "\n" for entry in entries).encode("ascii")


def copy_files(entries, root, target):
    os.makedirs(target)
    for entry in entries:
        source, destination = os.path.join(root, entry["path"]), os.path.join(target, entry["path"])
        if entry["type"] == "dir":
            os.mkdir(destination)
        elif entry["type"] == "file":
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            with os.fdopen(fd, "rb") as stream, open(destination, "xb") as out:
                shutil.copyfileobj(stream, out, 1 << 20)
            os.chmod(destination, 0o755 if entry["exec"] else 0o644)


def judge_round():
    if not os.path.isdir(SUBMISSION) or os.path.islink(SUBMISSION):
        print("submission digest: none (no submission directory)")
        return
    entries = manifest(SUBMISSION)
    data = encode(entries)
    digest = hashlib.sha256(data).hexdigest()
    with open(os.path.join(LOGS, "candidate-manifest.jsonl"), "xb") as stream:
        stream.write(data)
    size = sum(entry.get("size", 0) for entry in entries)
    complete = all(entry["type"] in ("dir", "file") for entry in entries)
    if len(entries) <= MAX_ENTRIES and size <= MAX_BYTES:
        copy_files(entries, SUBMISSION, os.path.join(LOGS, "candidate"))
        kept = "copy kept" if complete else "copy kept (regular files and directories only)"
    else:
        kept = "manifest kept, no copy (larger than the retention limit)"
    print(f"submission digest: sha256:{digest} ({len(entries)} entries, {size} bytes; {kept})")


def main():
    if sys.argv[1:2] == ["--digest"] and len(sys.argv) == 3:
        print("sha256:" + hashlib.sha256(encode(manifest(sys.argv[2]))).hexdigest())
        return 0

    def stop(signum, frame):
        raise TimeoutError(f"retention took longer than {TIME_LIMIT} s")

    signal.signal(signal.SIGALRM, stop)
    signal.alarm(TIME_LIMIT)
    try:
        judge_round()
    except Exception as error:  # never part of the verdict
        print(f"submission digest: unavailable ({type(error).__name__}: {error})")
    finally:
        signal.alarm(0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
