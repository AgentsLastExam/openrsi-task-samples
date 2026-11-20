"""The science Judge library's isolation modes: per-route uids, Landlock,
user namespaces, or fail closed, and the confinement on this kernel.

Mode detection, the filters, the box plans and the box's report run
everywhere with patched probes; the box's own process handling runs for real
with its namespace steps patched out. The real-Landlock cases run when the
kernel offers Landlock (ABI 1 or later), and the real-namespace cases when an
unprivileged user may create user namespaces, as the current user; they are
what a Judge that is not root does. See test_science_judge.py for running
both files as root and as a user that is not root in disposable containers
without network.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import resource
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_science_judge import IS_ROOT, LIBRARY, PY, SUPPORTED, ToyTask, sj  # noqa: E402

ABI = sj.landlock_abi()[0]
needs_landlock = unittest.skipUnless(SUPPORTED and ABI >= 1, "the kernel offers no Landlock")
USERNS = sj.userns_problem(tempfile.gettempdir()) if SUPPORTED and not IS_ROOT else "not tried"
needs_userns = unittest.skipUnless(USERNS is None, f"no unprivileged user namespaces here: {USERNS}")


class TempCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        if IS_ROOT:
            self.tmp.chmod(0o755)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def config(self) -> sj.JudgeConfig:
        return sj.JudgeConfig(science_track="scientific_discovery", workdir=str(self.tmp / "work"), routes=(), audit_seconds=60, review_seconds=60)


# -- mode detection -------------------------------------------------------------------


class DetectionCase(TempCase):
    def test_root_with_capabilities_and_an_id_map_takes_uids(self) -> None:
        with (
            mock.patch.object(sj, "_uid_mode_problem", return_value=None),
            mock.patch.object(sj, "landlock_abi", return_value=(4, "")),
        ):
            plan = sj.detect_isolation(self.config(), {})
        self.assertEqual((plan.mode, plan.operator_fallback), ("uid", False))

    @mock.patch.object(sj, "Landlock")
    def test_not_root_with_landlock_takes_landlock(self, _probe) -> None:
        with (
            mock.patch.object(sj, "_uid_mode_problem", return_value="euid 1000 is not root"),
            mock.patch.object(sj, "landlock_abi", return_value=(4, "")),
        ):
            plan = sj.detect_isolation(self.config(), {})
        self.assertEqual((plan.mode, plan.landlock_abi), ("landlock", 4))

    def test_neither_fails_closed_unless_the_operator_opted_in(self) -> None:
        with (
            mock.patch.object(sj, "_uid_mode_problem", return_value="euid 1000 is not root"),
            mock.patch.object(sj, "landlock_abi", return_value=(0, "ENOSYS")),
            mock.patch.object(sj, "userns_problem", return_value="uid_map: Operation not permitted"),
        ):
            with self.assertRaises(sj.IsolationUnavailable) as caught:
                sj.detect_isolation(self.config(), {})
            self.assertEqual(caught.exception.code, "infrastructure")
            self.assertIn("root with per-route uids, Landlock", caught.exception.error)
            self.assertIn("user, mount, PID and IPC namespaces", caught.exception.error)
            self.assertIn("ENOSYS", caught.exception.detail)
            self.assertIn("euid 1000", caught.exception.detail)
            self.assertIn("uid_map: Operation not permitted", caught.exception.detail)
            # Any other value, or a task's own spelling, is not the opt-in.
            for value in ("1", "same_user", "yes", "none"):
                with self.subTest(value=value), self.assertRaises(sj.IsolationUnavailable):
                    sj.detect_isolation(self.config(), {sj.ISOLATION_FALLBACK_ENV: value})
            plan = sj.detect_isolation(self.config(), {sj.ISOLATION_FALLBACK_ENV: "same-user"})
        self.assertEqual((plan.mode, plan.operator_fallback), ("same_user", True))

    def test_a_required_mode_that_is_unavailable_is_infrastructure(self) -> None:
        with (
            mock.patch.object(sj, "_uid_mode_problem", return_value="euid 1000 is not root"),
            mock.patch.object(sj, "landlock_abi", return_value=(0, "EOPNOTSUPP")),
            mock.patch.object(sj, "userns_problem", return_value="unshare: Operation not permitted"),
        ):
            for isolation in ("uid", "landlock", "userns"):
                with self.subTest(isolation=isolation), self.assertRaises(sj.IsolationUnavailable):
                    sj.detect_isolation(self.config(), {}, isolation=isolation)
            self.assertEqual(sj.detect_isolation(self.config(), {}, isolation="current_user").mode, "current_user")

    def test_id_maps_must_cover_the_route_uid_block(self) -> None:
        whole = self.tmp / "whole"
        whole.write_text("         0          0 4294967295\n")
        rootless = self.tmp / "rootless"
        rootless.write_text("         0       1000          1\n         1     100000      65536\n")
        self.assertTrue(sj._id_map_covers(str(whole), 64000, 4))
        self.assertTrue(sj._id_map_covers(str(rootless), 1, 65536))
        self.assertFalse(sj._id_map_covers(str(rootless), 64000, 65536))
        self.assertFalse(sj._id_map_covers(str(self.tmp / "absent"), 64000, 4))

    @unittest.skipIf(IS_ROOT, "runs as root")
    def test_a_user_without_root_is_not_uid_mode(self) -> None:
        self.assertIn("is not root", sj._uid_mode_problem(64000, 4))

    @mock.patch.object(sj, "Landlock")
    def test_the_mode_order_is_uid_landlock_userns_same_user(self, _probe) -> None:
        not_root = "euid 1000 is not root"
        fallback = {sj.ISOLATION_FALLBACK_ENV: "same-user"}
        for problem, abi, userns, mode in (
            (None, 4, None, "uid"),
            (not_root, 4, None, "landlock"),
            (not_root, 0, None, "userns"),
            (not_root, 0, "unshare: Operation not permitted", "same_user"),
        ):
            # The box probe runs only when neither uid nor Landlock applies.
            probe = mock.Mock(return_value=userns)
            with (
                self.subTest(mode=mode),
                mock.patch.object(sj, "_uid_mode_problem", return_value=problem),
                mock.patch.object(sj, "landlock_abi", return_value=(abi, "" if abi else "EOPNOTSUPP")),
                mock.patch.object(sj, "userns_problem", probe),
            ):
                plan = sj.detect_isolation(self.config(), fallback)
                self.assertEqual(plan.mode, mode)
                self.assertEqual(probe.called, mode in ("userns", "same_user"))
                self.assertEqual(plan.operator_fallback, mode == "same_user")

    def test_userns_can_be_required_and_skips_the_other_probes(self) -> None:
        with (
            mock.patch.object(sj, "_uid_mode_problem", side_effect=AssertionError("uid probed")),
            mock.patch.object(sj, "landlock_abi", side_effect=AssertionError("Landlock probed")),
            mock.patch.object(sj, "userns_problem", return_value=None) as probe,
        ):
            plan = sj.detect_isolation(self.config(), {}, isolation="userns")
        self.assertEqual((plan.mode, plan.landlock_abi), ("userns", 0))
        probe.assert_called_once_with(self.config().tmp_dir)

    def test_the_box_probe_runs_once_per_tmp_dir(self) -> None:
        with mock.patch.object(sj, "_probe_box", return_value="setgroups: Permission denied") as probe:
            for _ in range(3):
                self.assertEqual(sj.userns_problem(self.tmp), "setgroups: Permission denied")
        probe.assert_called_once()
        sj._USERNS.pop(os.path.realpath(self.tmp), None)


# -- ruleset pieces -------------------------------------------------------------------


def run_bpf(program: bytes, nr: int, arch: int, args: tuple[int, ...] = ()) -> int:
    """An interpreter for the instructions the filters use, JA and AND too."""
    values = list(args) + [0] * (6 - len(args))
    data = (
        nr.to_bytes(4, "little", signed=True)
        + arch.to_bytes(4, "little")
        + bytes(8)
        + b"".join(value.to_bytes(8, "little") for value in values)
    )
    insns = [
        (
            int.from_bytes(program[i : i + 2], "little"),
            program[i + 2],
            program[i + 3],
            int.from_bytes(program[i + 4 : i + 8], "little"),
        )
        for i in range(0, len(program), 8)
    ]
    pc, acc = 0, 0
    while True:
        code, jt, jf, k = insns[pc]
        if code == 0x20:
            acc = int.from_bytes(data[k : k + 4], "little")
            pc += 1
        elif code == 0x15:
            pc += 1 + (jt if acc == k else jf)
        elif code == 0x35:
            pc += 1 + (jt if acc >= k else jf)
        elif code == 0x05:
            pc += 1 + k
        elif code == 0x54:
            acc &= k
            pc += 1
        elif code == 0x45:
            pc += 1 + (jt if acc & k else jf)
        elif code == 0x06:
            return k
        else:
            raise AssertionError(f"unexpected BPF code {code:#x}")


class RulesetCase(TempCase):
    def test_handled_rights_by_abi(self) -> None:
        self.assertEqual(sj.landlock_handled_fs(1), (1 << 13) - 1)
        self.assertEqual(sj.landlock_handled_fs(2), (1 << 14) - 1)
        self.assertEqual(sj.landlock_handled_fs(3), (1 << 15) - 1)
        self.assertEqual(sj.landlock_handled_fs(4), (1 << 15) - 1)
        self.assertEqual(sj.landlock_handled_fs(5), (1 << 16) - 1)
        self.assertEqual(sj.landlock_handled_fs(6), (1 << 16) - 1)
        self.assertEqual([name for name, _abi in sj.LANDLOCK_FS_RIGHTS][13:], ["refer", "truncate", "ioctl_dev"])
        self.assertEqual(sj.LANDLOCK_SYSCALLS, {"create_ruleset": 444, "add_rule": 445, "restrict_self": 446})

    def test_struct_sizes_follow_the_abi(self) -> None:
        self.assertEqual([len(sj.landlock_ruleset_attr(abi, 1, 2, 3)) for abi in (1, 3, 4, 5, 6)], [8, 8, 16, 16, 24])
        self.assertEqual(
            sj.landlock_ruleset_attr(6, 1, 2, 3),
            (1).to_bytes(8, "little") + (2).to_bytes(8, "little") + (3).to_bytes(8, "little"),
        )
        rule = sj.landlock_path_beneath(0b101, 7)
        self.assertEqual(rule, (5).to_bytes(8, "little") + (7).to_bytes(4, "little"))

    def test_the_read_walk_skips_hidden_paths_their_ancestors_and_symlinks(self) -> None:
        for path in ("a/secret/x", "a/open/y", "b/z", "c"):
            (self.tmp / path).parent.mkdir(parents=True, exist_ok=True)
            (self.tmp / path).write_text("x")
        (self.tmp / "link").symlink_to(self.tmp / "a" / "secret")
        readable = sj.readable_paths([str(self.tmp / "a" / "secret")], root=str(self.tmp))
        self.assertEqual(sorted(readable), sorted(str(self.tmp / name) for name in ("a/open", "b", "c")))
        self.assertEqual(sj.readable_paths([str(self.tmp)], root=str(self.tmp)), [])
        self.assertEqual(sj.readable_paths(["/"], root=str(self.tmp)), [])

    def test_route_hidden_paths_cover_the_judges_private_places(self) -> None:
        config = self.config()
        hidden = sj._route_hidden(config)
        for path in (
            "/logs/verifier",
            "/logs/agent",
            "/tests",
            "/run/rsi-agent/private/launch.json",
            "/home/agent/.codex/auth.json",
            "/root",
            "/var/tmp",
            "/tmp",
            config.workdir,
        ):
            self.assertTrue(any(path == item or path.startswith(item + "/") for item in hidden), path)

    def test_the_truncate_guard(self) -> None:
        for machine in ("x86_64", "aarch64"):
            with self.subTest(machine=machine):
                spec = sj.SECCOMP_ARCHES[machine]
                arch = spec["arch"]
                allow, eperm = 0x7FFF0000, 0x00050000 | errno.EPERM
                enosys = 0x00050000 | errno.ENOSYS
                plain = sj.seccomp_program(machine, pointer_bytes=8, byteorder="little")
                guard = sj.seccomp_program(machine, pointer_bytes=8, byteorder="little", truncate_guard=True)
                self.assertEqual(run_bpf(plain, spec["truncate"], arch), allow)
                self.assertEqual(run_bpf(guard, spec["truncate"], arch), eperm)
                self.assertEqual(run_bpf(guard, spec["openat2"], arch), enosys)
                trunc, rdonly, wronly, rdwr = os.O_TRUNC, 0, 1, 2
                openat = spec["openat"]
                self.assertEqual(run_bpf(guard, openat, arch, (0, 0, rdonly | trunc)), eperm)
                self.assertEqual(run_bpf(guard, openat, arch, (0, 0, rdonly)), allow)
                self.assertEqual(run_bpf(guard, openat, arch, (0, 0, wronly | trunc)), allow)
                self.assertEqual(run_bpf(guard, openat, arch, (0, 0, rdwr | trunc | os.O_CREAT)), allow)
                if spec["open"] is not None:
                    self.assertEqual(run_bpf(guard, spec["open"], arch, (0, rdonly | trunc)), eperm)
                    self.assertEqual(run_bpf(guard, spec["open"], arch, (0, wronly | trunc)), allow)
                # The guard keeps every other denial.
                for program in (plain, guard):
                    self.assertEqual(run_bpf(program, spec["socket"], arch, (socket.AF_INET,)), eperm)
                    self.assertEqual(run_bpf(program, spec["socket"], arch, (socket.AF_UNIX,)), allow)
                    self.assertEqual(run_bpf(program, spec["io_uring_setup"], arch), eperm)
                    self.assertEqual(run_bpf(program, 0, 0x12345678), 0x80000000)

    def test_the_trace_guard(self) -> None:
        # Routes that keep the Judge's uid may not trace or reach into another
        # process; a root Judge's routes, each with its own uid, keep the
        # filter they always had.
        for machine in ("x86_64", "aarch64"):
            with self.subTest(machine=machine):
                spec = sj.SECCOMP_ARCHES[machine]
                arch = spec["arch"]
                allow, eperm = 0x7FFF0000, 0x00050000 | errno.EPERM
                plain = sj.seccomp_program(machine, pointer_bytes=8, byteorder="little")
                guard = sj.seccomp_program(machine, pointer_bytes=8, byteorder="little", trace_guard=True)
                both = sj.seccomp_program(
                    machine, pointer_bytes=8, byteorder="little", trace_guard=True, truncate_guard=True
                )
                for name in sj.SECCOMP_TRACE_SYSCALLS:
                    self.assertEqual(run_bpf(plain, spec[name], arch), allow, name)
                    self.assertEqual(run_bpf(guard, spec[name], arch), eperm, name)
                    self.assertEqual(run_bpf(both, spec[name], arch), eperm, name)
                for program in (guard, both):
                    self.assertEqual(run_bpf(program, spec["socket"], arch, (socket.AF_INET,)), eperm)
                    self.assertEqual(run_bpf(program, spec["socket"], arch, (socket.AF_UNIX,)), allow)
                self.assertEqual(run_bpf(both, spec["truncate"], arch), eperm)
                self.assertEqual(run_bpf(guard, spec["truncate"], arch), allow)
        self.assertTrue(sj.Isolation(sj.Limits(), uid=None, timeout_sec=5).trace_guard)
        self.assertFalse(sj.Isolation(sj.Limits(), uid=61000, timeout_sec=5).trace_guard)

    def test_sockets_netlink_and_keyrings_in_every_mode(self) -> None:
        allow, eperm = 0x7FFF0000, 0x00050000 | errno.EPERM
        high = 1 << 32
        for machine in ("x86_64", "aarch64"):
            spec = sj.SECCOMP_ARCHES[machine]
            arch, sock, pair = spec["arch"], spec["socket"], spec["socketpair"]
            for options in ({}, {"trace_guard": True}, {"truncate_guard": True}, {"trace_guard": True, "namespace_guard": True}):
                with self.subTest(machine=machine, **options):
                    program = sj.seccomp_program(machine, pointer_bytes=8, byteorder="little", **options)
                    self.assertEqual(run_bpf(program, sock, arch, (socket.AF_UNIX, socket.SOCK_STREAM)), allow)
                    # Netlink: NETLINK_ROUTE only (USERSOCK reaches a paused process).
                    for protocol, verdict in ((0, allow), (high, allow), (2, eperm), (4, eperm), (15, eperm), (high | 2, eperm)):
                        self.assertEqual(run_bpf(program, sock, arch, (socket.AF_NETLINK, 3, protocol)), verdict, protocol)
                    self.assertEqual(run_bpf(program, sock, arch, (high | socket.AF_NETLINK, 3, 0)), allow)
                    # Every other domain: internet, packet, VSOCK, ALG, TIPC.
                    for domain in (socket.AF_INET, socket.AF_INET6, 17, 40, 38, 30, high | socket.AF_INET):
                        self.assertEqual(run_bpf(program, sock, arch, (domain, 1, 0)), eperm, domain)
                    self.assertEqual(run_bpf(program, pair, arch, (socket.AF_UNIX, 1, 0)), allow)
                    self.assertEqual(run_bpf(program, pair, arch, (socket.AF_INET, 1, 0)), eperm)
                    self.assertEqual(run_bpf(program, pair, arch, (socket.AF_NETLINK, 3, 0)), eperm)
                    for name in ("add_key", "keyctl", "request_key"):
                        self.assertEqual(run_bpf(program, spec[name], arch), eperm, name)

    def test_the_unix_socket_rule(self) -> None:
        allow, eperm = 0x7FFF0000, 0x00050000 | errno.EPERM
        for machine in ("x86_64", "aarch64"):
            with self.subTest(machine=machine):
                spec = sj.SECCOMP_ARCHES[machine]
                arch = spec["arch"]
                program = sj.seccomp_program(machine, pointer_bytes=8, byteorder="little", trace_guard=True, deny_unix=True)
                self.assertEqual(run_bpf(program, spec["socket"], arch, (socket.AF_UNIX, 1, 0)), eperm)
                self.assertEqual(run_bpf(program, spec["socket"], arch, ((1 << 32) | socket.AF_UNIX, 1, 0)), eperm)
                # A connected stream or seqpacket pair stays; a datagram end
                # could send to, or bind, any abstract name.
                cloexec = socket.SOCK_NONBLOCK | socket.SOCK_CLOEXEC
                pair = spec["socketpair"]
                for kind, verdict in (
                    (socket.SOCK_STREAM, allow),
                    (socket.SOCK_STREAM | cloexec, allow),
                    ((1 << 32) | socket.SOCK_STREAM, allow),
                    (socket.SOCK_SEQPACKET, allow),
                    (socket.SOCK_DGRAM, eperm),
                    (socket.SOCK_DGRAM | cloexec, eperm),
                    (socket.SOCK_RAW, eperm),
                ):
                    self.assertEqual(run_bpf(program, pair, arch, (socket.AF_UNIX, kind, 0)), verdict, kind)
                self.assertEqual(run_bpf(program, pair, arch, (socket.AF_INET, 1, 0)), eperm)
                plain = sj.seccomp_program(machine, pointer_bytes=8, byteorder="little", trace_guard=True)
                self.assertEqual(run_bpf(plain, pair, arch, (socket.AF_UNIX, socket.SOCK_DGRAM, 0)), allow)
                self.assertEqual(run_bpf(program, spec["socket"], arch, (socket.AF_NETLINK, 3, 0)), allow)
                self.assertEqual(run_bpf(program, spec["socket"], arch, (socket.AF_INET, 1, 0)), eperm)

    def test_routes_lose_unix_sockets_unless_the_judge_has_its_own_netns_or_scoping(self) -> None:
        private = {sj.NETNS_ENV: "private"}
        for environ, mode, abi, denied in (
            ({}, "uid", 0, True),
            (private, "uid", 0, False),
            ({sj.NETNS_ENV: "shared"}, "uid", 0, True),
            ({}, "landlock", 4, True),
            ({}, "landlock", 6, False),
            (private, "landlock", 4, False),
            ({}, "userns", 6, True),
            ({}, "same_user", 6, True),
            (private, "same_user", 0, False),
        ):
            with self.subTest(environ=environ, mode=mode, abi=abi):
                self.assertEqual(sj.unix_denied(environ, mode, abi), denied)

    def test_the_namespace_guard(self) -> None:
        allow, eperm = 0x7FFF0000, 0x00050000 | errno.EPERM
        enosys = 0x00050000 | errno.ENOSYS
        flags = {
            "NEWNS": 0x00020000,
            "NEWCGROUP": 0x02000000,
            "NEWUTS": 0x04000000,
            "NEWIPC": 0x08000000,
            "NEWUSER": 0x10000000,
            "NEWPID": 0x20000000,
            "NEWNET": 0x40000000,
        }
        thread = 0x3D0F00  # what pthread_create passes
        for machine in ("x86_64", "aarch64"):
            with self.subTest(machine=machine):
                spec = sj.SECCOMP_ARCHES[machine]
                arch = spec["arch"]
                plain = sj.seccomp_program(machine, pointer_bytes=8, byteorder="little", trace_guard=True)
                guard = sj.seccomp_program(machine, pointer_bytes=8, byteorder="little", trace_guard=True, namespace_guard=True)
                for name in ("unshare", "setns", "mount", "umount2", "pivot_root", "chroot"):
                    self.assertEqual(run_bpf(plain, spec[name], arch), allow, name)
                    self.assertEqual(run_bpf(guard, spec[name], arch), eperm, name)
                for number in sj._NEW_MOUNT_API:
                    self.assertEqual(run_bpf(guard, number, arch), eperm, number)
                self.assertEqual(run_bpf(plain, spec["clone3"], arch), allow)
                self.assertEqual(run_bpf(guard, spec["clone3"], arch), enosys)
                for name, flag in flags.items():
                    self.assertEqual(run_bpf(plain, spec["clone"], arch, (flag | signal.SIGCHLD,)), allow, name)
                    self.assertEqual(run_bpf(guard, spec["clone"], arch, (flag | signal.SIGCHLD,)), eperm, name)
                for value in (signal.SIGCHLD, thread, 0x01200011):  # fork, a thread, glibc's fork()
                    self.assertEqual(run_bpf(guard, spec["clone"], arch, (value,)), allow, hex(value))
                # The guard keeps the other rules.
                self.assertEqual(run_bpf(guard, spec["socket"], arch, (socket.AF_INET, 1, 0)), eperm)
                self.assertEqual(run_bpf(guard, spec["ptrace"], arch), eperm)
                self.assertEqual(run_bpf(guard, 0, 0x12345678), 0x80000000)

    def test_a_boxed_isolation_carries_its_filter_and_rlimits_in_the_plan(self) -> None:
        plan = sj.route_box([str(self.tmp / "hidden")], writable=self.tmp)
        isolation = sj.Isolation(sj.Limits(open_files=99), uid=None, timeout_sec=5, box=plan, deny_unix=True, contain=True)
        expected = sj.seccomp_program(trace_guard=True, namespace_guard=True, deny_unix=True)
        self.assertEqual(isolation.box["filter"], expected.hex())
        self.assertIn([resource.RLIMIT_NOFILE, 99, 99], isolation.box["rlimits"])
        self.assertIn([resource.RLIMIT_CORE, 0, 0], isolation.box["rlimits"])
        self.assertNotIn("preexec_fn", isolation.popen_kwargs())
        self.assertNotIn("filter", plan)
        with self.assertRaises(ValueError):
            sj.Isolation(sj.Limits(), uid=64001, timeout_sec=5, box=plan)

    def test_the_judge_makes_itself_non_dumpable(self) -> None:
        script = (
            "import sys\n"
            f"sys.path.insert(0, {str(LIBRARY.parent)!r})\n"
            "import science_judge as sj\n"
            "before = sj._dumpable()\n"
            "sj.judge_not_dumpable()\n"
            "print(before, sj._dumpable())\n"
        )
        run = subprocess.run([PY, "-I", "-B", "-c", script], capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.split(), ["1", "0"])


# -- real Landlock --------------------------------------------------------------------

PROBE = textwrap.dedent(
    """
    import json, os, sys
    params = json.loads(sys.argv[1])
    def attempt(action):
        try:
            action()
            return "ok"
        except OSError as error:
            return error.strerror
    def read(path):
        with open(path, "rb") as handle:
            handle.read(1)
    def create(path):
        with open(path, "xb") as handle:
            handle.write(b"x")
    result = {}
    for name, path in params["read"].items():
        result[name] = attempt(lambda path=path: read(path))
    for name, path in params["write"].items():
        result[name] = attempt(lambda path=path: create(path))
    print(json.dumps(result))
    """
)

DAEMON = """
import os, sys, time
if os.fork():
    while not os.path.exists(sys.argv[1]): time.sleep(0.01)
    time.sleep(0.2)
    sys.exit(0)
os.setsid()
if os.fork():
    os._exit(0)
with open(sys.argv[1], "w") as handle:
    handle.write(str(os.getpid()))
time.sleep(120)
"""


def _state(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
    except FileNotFoundError:
        return "gone"


@needs_landlock
class LandlockCase(TempCase):
    def setUp(self) -> None:
        super().setUp()
        self.tree = {name: self.tmp / name for name in ("logs", "work", "scratch", "copy", "sibling", "open")}
        for path in self.tree.values():
            path.mkdir()
        for name in ("logs", "work", "sibling", "open"):
            (self.tree[name] / "file.txt").write_text("private\n")

    def ruleset(self, hidden=(), abi: int = ABI):
        return sj.route_landlock(abi, hidden=list(hidden), writable=self.tree["copy"], read=sj._interpreter_paths())

    def run_route(self, argv: list[str], ruleset, *, contain: bool = True) -> dict:
        capture = self.tmp / f"capture-{time.monotonic_ns()}"
        capture.mkdir()
        copy = self.tree["copy"]
        try:
            return sj.run_isolated(
                argv,
                cwd=copy,
                env={"PATH": sj.ROUTE_PATH, "HOME": str(copy), "TMPDIR": str(copy)},
                isolation=sj.Isolation(sj.Limits(), uid=None, timeout_sec=30, landlock=ruleset, contain=contain),
                capture_dir=capture,
                capture_bytes=1 << 16,
            )
        finally:
            ruleset.close()

    def test_a_route_reads_and_writes_only_what_it_may(self) -> None:
        tree = self.tree
        ruleset = self.ruleset(str(tree[name]) for name in ("logs", "work", "scratch", "sibling"))
        params = {
            "read": {name: str(tree[name] / "file.txt") for name in ("logs", "work", "sibling", "open")},
            "write": {
                "copy": str(tree["copy"] / "new.txt"),
                "open_write": str(tree["open"] / "new.txt"),
                "scratch": str(tree["scratch"] / "new.txt"),
            },
        }
        run = self.run_route([PY, "-I", "-B", "-c", PROBE, json.dumps(params)], ruleset)
        self.assertEqual(run["exit_code"], 0, run["stderr"])
        denied = "Permission denied"
        # Hidden paths are unreadable; everything else is read-only; only its
        # own copy is writable.
        self.assertEqual(
            json.loads(run["stdout"]),
            {
                "logs": denied,
                "work": denied,
                "sibling": denied,
                "open": "ok",
                "copy": "ok",
                "open_write": denied,
                "scratch": denied,
            },
        )
        self.assertEqual(sorted(path.name for path in tree["open"].iterdir()), ["file.txt"])
        self.assertTrue((tree["copy"] / "new.txt").exists())

    def test_a_route_cannot_trace_or_read_the_judge(self) -> None:
        script = textwrap.dedent(
            """
            import ctypes, errno, json, os, sys
            numbers = json.loads(sys.argv[1])
            libc = ctypes.CDLL(None, use_errno=True)
            libc.syscall.restype = ctypes.c_long
            def call(number, *args):
                value = libc.syscall(ctypes.c_long(number), *(ctypes.c_long(a) for a in args))
                return errno.errorcode[ctypes.get_errno()] if value < 0 else "ok"
            parent = os.getppid()
            local = ctypes.create_string_buffer(8)
            iov = (ctypes.c_void_p * 2)(ctypes.addressof(local), 8)
            out = {
                "ptrace": call(numbers["ptrace"], 16, parent, 0, 0),
                "vm_read": call(numbers["process_vm_readv"], parent, ctypes.addressof(iov), 1, ctypes.addressof(iov), 1, 0),
                "vm_write": call(numbers["process_vm_writev"], parent, ctypes.addressof(iov), 1, ctypes.addressof(iov), 1, 0),
                "pidfd_getfd": call(numbers["pidfd_getfd"], 0, 0, 0),
            }
            if out["ptrace"] == "ok":
                call(numbers["ptrace"], 17, parent, 0, 0)
            try:
                open(f"/proc/{parent}/mem", "rb").close(); out["mem"] = "ok"
            except OSError as error:
                out["mem"] = errno.errorcode[error.errno]
            print(json.dumps(out))
            """
        )
        numbers = sj.SECCOMP_ARCHES[os.uname().machine]
        run = self.run_route([PY, "-I", "-B", "-c", script, json.dumps(numbers)], self.ruleset())
        self.assertEqual(run["exit_code"], 0, run["stderr"])
        self.assertEqual(
            json.loads(run["stdout"]),
            {"ptrace": "EPERM", "vm_read": "EPERM", "vm_write": "EPERM", "pidfd_getfd": "EPERM", "mem": "EACCES"},
        )

    def test_a_route_cannot_reach_a_loopback_port(self) -> None:
        # What a cluster Judge's model proxy listens on: the filter refuses
        # internet sockets, and Landlock ABI 4 refuses TCP connect as well.
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        script = (
            "import socket, sys\n"
            "try:\n"
            "    socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=5); print('connected')\n"
            "except OSError as error:\n"
            "    print(error.errno)\n"
        )
        try:
            run = self.run_route([PY, "-I", "-B", "-c", script, str(port)], self.ruleset())
        finally:
            listener.close()
        self.assertEqual(run["stdout"].strip(), str(errno.EPERM), run)
        ruleset = self.ruleset()
        try:
            self.assertEqual(ruleset.describe()["net_tcp_denied"], ABI >= 4)
        finally:
            ruleset.close()

    def test_a_route_cannot_read_the_judges_environment(self) -> None:
        script = (
            "import os\n"
            "try:\n"
            "    open(f'/proc/{os.getppid()}/environ','rb').read(1); print('read')\n"
            "except OSError as error:\n"
            "    print(error.strerror)\n"
        )
        run = self.run_route([PY, "-I", "-B", "-c", script], self.ruleset())
        self.assertEqual(run["stdout"].strip(), "Permission denied", run)

    @unittest.skipUnless(os.path.isdir("/dev/shm"), "no /dev/shm")
    def test_shm_entries_a_route_creates_are_removed(self) -> None:
        name = f"science-judge-test-{os.getpid()}-{time.monotonic_ns()}"
        script = f"open('/dev/shm/{name}','w').write('x'); print('made')"
        run = self.run_route([PY, "-I", "-B", "-c", script], self.ruleset())
        self.assertEqual(run["stdout"].strip(), "made", run)
        self.assertFalse(os.path.exists(f"/dev/shm/{name}"))

    def test_a_double_forked_daemon_is_killed_through_the_subreaper(self) -> None:
        pid_file = self.tree["copy"] / "daemon.pid"
        with sj._Subreaper(True):
            run = self.run_route([PY, "-I", "-B", "-c", DAEMON, str(pid_file)], self.ruleset())
        self.assertEqual(run["exit_code"], 0, run)
        pid = int(pid_file.read_text())
        if _state(pid) not in ("gone", "Z", "X"):
            os.kill(pid, signal.SIGKILL)
            self.fail("the setsid daemon survived the route")

    def test_an_abi_2_ruleset_guards_truncation_with_seccomp(self) -> None:
        target = self.tree["open"] / "file.txt"
        target.chmod(0o666)
        ruleset = self.ruleset(abi=min(ABI, 2))
        script = (
            "import os, sys\n"
            "out = []\n"
            "for action in (lambda: os.truncate(sys.argv[1], 0),\n"
            "               lambda: os.close(os.open(sys.argv[1], os.O_RDONLY | os.O_TRUNC))):\n"
            "    try:\n"
            "        action(); out.append('ok')\n"
            "    except OSError as error:\n"
            "        out.append(error.strerror)\n"
            "print(','.join(out))\n"
        )
        isolation = sj.Isolation(sj.Limits(), uid=None, timeout_sec=30, landlock=ruleset, contain=True)
        self.assertTrue(isolation.truncate_guard)
        capture = self.tmp / "capture"
        capture.mkdir()
        try:
            run = sj.run_isolated(
                [PY, "-I", "-B", "-c", script, str(target)],
                cwd=self.tree["copy"],
                env={"PATH": sj.ROUTE_PATH},
                isolation=isolation,
                capture_dir=capture,
                capture_bytes=1 << 16,
            )
        finally:
            ruleset.close()
        self.assertEqual(run["stdout"].strip(), "Operation not permitted,Operation not permitted", run)
        self.assertEqual(target.read_text(), "private\n")

    def test_the_landlock_self_test_passes(self) -> None:
        for abi in sorted({min(ABI, 2), ABI}):
            with self.subTest(abi=abi):
                work = self.tmp / f"self-test-{abi}"
                work.mkdir()
                report = sj.isolation_self_test(
                    uid=None,
                    work_dir=work,
                    landlock_abi=abi,
                    hidden=["/logs", "/run", "/home", "/root"],
                    read=sj._interpreter_paths(),
                )
                self.assertTrue(report["passed"])
                self.assertEqual(
                    (report["sibling_read"], report["scratch_write"], report["own_write"]), ("EACCES", "EACCES", "ok")
                )
                self.assertEqual(report["sibling_truncate"], "EACCES" if abi >= 3 else "EPERM")
                self.assertEqual((report["ptrace_parent"], report["vm_read_parent"]), ("EPERM", "EPERM"))
                self.assertEqual(list(work.iterdir()), [])

    def test_a_self_test_without_confinement_fails(self) -> None:
        # A ruleset that grants the scratch directory: the probe escapes.
        original = sj.route_landlock

        def leaky(abi, *, hidden, writable, read=(), allow_no_signal=False):
            return original(abi, hidden=[], writable=Path(writable).parent, read=read, allow_no_signal=allow_no_signal)

        work = self.tmp / "leaky"
        work.mkdir()
        with mock.patch.object(sj, "route_landlock", leaky), self.assertRaises(sj.IsolationUnavailable) as caught:
            sj.isolation_self_test(uid=None, work_dir=work, landlock_abi=ABI, read=sj._interpreter_paths())
        self.assertIn("self-test failed", caught.exception.error)


# -- whole rounds ---------------------------------------------------------------------


DAEMON_SECONDS = "117.25"


class RoundCase(TempCase):
    @needs_landlock
    def test_a_round_without_root_confines_routes_with_landlock(self) -> None:
        task = ToyTask(self.tmp / "task")
        (task.work / "secret.txt").write_text("live workspace\n")
        paths = [
            str(task.logs),
            str(task.tests / "rubrics.json"),
            str(task.work / "secret.txt"),
            str(task.agent / "manifest.json"),
        ]
        probe = textwrap.dedent(
            f"""
            import os
            for path in {paths!r}:
                try:
                    open(path, "rb").close() if os.path.isfile(path) else os.listdir(path)
                    print("READ", path)
                except OSError as error:
                    print("DENIED", path, error.errno)
            # A setsid daemon outlives the route's process group: only the
            # route's containment (subreaper and descendant kill) ends it before
            # the checker runs.
            import sys
            sys.stdout.flush()
            daemon = os.fork()
            if daemon == 0:
                os.setsid()
                os.execv("/bin/sleep", ["sleep", "{DAEMON_SECONDS}"])
            print("DAEMON", daemon)
            """
        )
        (task.tests / "toy_checker.py").write_text(
            (task.tests / "toy_checker.py").read_text()
            + textwrap.dedent(
                f"""
                import os
                for pid in filter(str.isdigit, os.listdir("/proc")):
                    try:
                        with open(f"/proc/{{pid}}/cmdline", "rb") as handle:
                            if handle.read() == b"sleep\\x00{DAEMON_SECONDS}\\x00":
                                print("DAEMON ALIVE", pid)
                    except OSError:
                        pass
                """
            )
        )
        (task.candidate / "run.py").write_text(task.candidate.joinpath("run.py").read_text() + probe)
        out = io.StringIO()
        status = sj.run_judge(task.config(), environ=task.environ(), stdout=out, isolation="landlock")
        self.assertEqual(status, 0, out.getvalue())
        bundle = task.read("bundle.json")
        isolation = bundle["execution_isolation"]
        self.assertEqual(isolation["mode"], "landlock")
        self.assertIsNone(isolation["uid_base"])
        self.assertIs(isolation["operator_fallback"], False)
        self.assertEqual(isolation["landlock"]["abi"], min(ABI, 6))
        self.assertEqual(isolation["landlock"]["shm"], "diff-cleanup")
        self.assertIn(str(task.logs), isolation["landlock"]["hidden"])
        self.assertTrue(isolation["self_test"]["passed"])
        stdout = bundle["diagnostics"]["main"]["stdout"]
        self.assertNotIn("READ", stdout)
        self.assertEqual(stdout.count("DENIED"), 4, stdout)
        self.assertNotIn("DAEMON ALIVE", bundle["diagnostics"]["check"]["stdout"])
        daemon = int(stdout.split("DAEMON ", 1)[1].split()[0])
        if _state(daemon) not in ("gone", "Z", "X"):
            os.kill(daemon, signal.SIGKILL)
            self.fail("the route's setsid daemon survived the round")
        self.assertIn(f"inet errno {errno.EPERM}", bundle["diagnostics"]["main"]["stderr"])
        self.assertIn("checked 42 toy notes", bundle["diagnostics"]["check"]["stdout"])
        self.assertEqual(task.read("review.json")["execution_isolation_mode"], "landlock")
        self.assertEqual(task.read("reward.json"), {"reward": 2})

    @unittest.skipUnless(SUPPORTED, "needs Linux x86_64 or aarch64")
    def test_rsi_agent_that_cannot_isolate_fails_the_round_before_any_route(self) -> None:
        task = ToyTask(self.tmp / "task")
        task.plan({"isolation": "exit:3"})
        out = io.StringIO()
        status = sj.run_judge(
            task.config(), environ=task.environ(), stdout=out, isolation="uid" if IS_ROOT else "current_user"
        )
        self.assertEqual(status, 2)
        record = task.read("review-error.json")
        self.assertEqual((record["code"], record["stage"]), ("infrastructure", "validate"))
        self.assertIn("cannot isolate the Agent", record["detail"])
        self.assertFalse((task.logs / "bundle.json").exists())
        self.assertEqual(task.calls(), [])

    @unittest.skipUnless(SUPPORTED, "needs Linux x86_64 or aarch64")
    def test_an_rsi_agent_without_the_isolation_command_needs_a_root_judge(self) -> None:
        # An rsi-agent from before its isolation command gives each call its
        # own uid only when the Judge is root.
        task = ToyTask(self.tmp / "task")
        task.plan({"isolation": "unknown-command"})
        out = io.StringIO()
        with mock.patch.object(sj.os, "geteuid", return_value=1000):
            status = sj.run_judge(task.config(), environ=task.environ(), stdout=out, isolation="current_user")
        self.assertEqual(status, 2, out.getvalue())
        record = task.read("review-error.json")
        self.assertEqual((record["code"], record["stage"]), ("infrastructure", "validate"))
        self.assertIn("predates Agent isolation", record["error"])
        self.assertEqual(task.calls(), [])
        if IS_ROOT:
            task = ToyTask(self.tmp / "root-task")
            task.plan({"isolation": "unknown-command"})
            status = sj.run_judge(task.config(), environ=task.environ(), stdout=io.StringIO(), isolation="uid")
            self.assertEqual(status, 0)
            self.assertEqual(task.read("review.json")["model_isolation"]["mode"], "uid")

    def test_a_judge_without_isolation_fails_closed(self) -> None:
        task = ToyTask(self.tmp / "task")
        out = io.StringIO()
        with (
            mock.patch.object(sj, "_uid_mode_problem", return_value="euid 1000 is not root"),
            mock.patch.object(sj, "landlock_abi", return_value=(0, "EOPNOTSUPP")),
            mock.patch.object(sj, "userns_problem", return_value="unshare: Operation not permitted"),
        ):
            status = sj.run_judge(task.config(), environ=task.environ(), stdout=out)
        self.assertEqual(status, 2)
        record = task.read("review-error.json")
        self.assertEqual((record["code"], record["stage"]), ("infrastructure", "validate"))
        self.assertIn("this Judge has none of them", record["error"])
        self.assertIsNone(record["execution_isolation_mode"])
        self.assertEqual(task.calls(), [])

    @needs_landlock
    def test_the_preview_uses_landlock_and_says_so(self) -> None:
        task = ToyTask(self.tmp / "task")
        out = io.StringIO()
        self.assertEqual(sj.preview(task.config(), task.candidate, stdout=out), 0)
        text = out.getvalue()
        self.assertIn(f"Landlock ABI {ABI}", text)
        self.assertIn("route ran", text)
        denied = os.environ.get(sj.NETNS_ENV) != "private" and ABI < 6
        self.assertEqual("Unix sockets were denied" in text, denied)


# -- userns: box plans and mount aliases ----------------------------------------------

MOUNTINFO = "\n".join(
    [
        "22 1 8:1 / / rw,relatime - ext4 /dev/sda1 rw",
        "30 22 8:2 /srv/task/tests /tests rw - ext4 /dev/sdb rw",
        "31 22 8:2 /srv/task /data rw - ext4 /dev/sdb rw",
        "32 22 8:2 /srv/task/tests/sub /opt/sub ro - ext4 /dev/sdb ro",
        "33 22 8:2 /srv/other /other rw - ext4 /dev/sdb rw",
        "34 22 0:40 / /logs rw - tmpfs tmpfs rw",
        "35 22 8:3 /x /judge\\040data rw - ext4 /dev/sdc rw",
        "36 22 8:3 /x /mirror rw - ext4 /dev/sdc rw",
    ]
)


class BoxPlanCase(TempCase):
    def test_mount_aliases_from_mountinfo(self) -> None:
        # /data shows /tests below it; /opt/sub shows a part of /tests.
        self.assertEqual(sj.mount_aliases(["/tests"], MOUNTINFO), ["/data/tests", "/opt/sub"])
        # The same device and root at two places: each hides the other.
        self.assertEqual(sj.mount_aliases(["/judge data"], MOUNTINFO), ["/mirror"])
        self.assertEqual(sj.mount_aliases(["/mirror"], MOUNTINFO), ["/judge data"])
        # A path on the root mount, a tmpfs, or a place already hidden has none.
        self.assertEqual(sj.mount_aliases(["/logs", "/var/tmp"], MOUNTINFO), [])
        self.assertEqual(sj.mount_aliases(["/tests", "/data", "/opt"], MOUNTINFO), [])

    def test_mounts_below_a_hidden_path_have_their_aliases_hidden_too(self) -> None:
        mountinfo = "\n".join(
            [
                "22 1 8:1 / / rw - ext4 /dev/sda1 rw",
                "40 22 0:49 / /logs rw - tmpfs tmpfs rw",
                "41 40 0:50 /job/agent /logs/agent rw - lustre fs rw",
                "42 22 0:50 / /scratch rw - lustre fs rw",
                "43 40 0:51 /job/artifacts /logs/artifacts rw - lustre fs2 rw",
                "44 22 0:51 / /oak rw - lustre fs2 rw",
                "45 22 0:52 /users/me /home/me rw - nfs home rw",
                "46 22 0:52 / /home-all rw - nfs home rw",
                "47 22 0:53 /x /run/rsi-harness/torchrun rw - ext4 /dev/sdd rw",
                "48 22 0:53 / /srv rw - ext4 /dev/sdd rw",
            ]
        )
        self.assertEqual(
            sj.mount_aliases(["/logs", "/logs/agent", "/home", "/run"], mountinfo),
            ["/home-all/users/me", "/oak/job/artifacts", "/scratch/job/agent", "/srv/x"],
        )
        with self.assertRaises(sj.IsolationUnavailable):
            sj.hidden_aliases(["/logs"], ["/oak"], mountinfo)

    def test_an_alias_that_overlaps_a_grant_is_refused(self) -> None:
        self.assertEqual(sj.hidden_aliases(["/tests"], ["/usr", "/srv"], MOUNTINFO), ["/data/tests", "/opt/sub"])
        for grant in ("/data", "/data/tests/x", "/opt"):
            with self.subTest(grant=grant), self.assertRaises(sj.IsolationUnavailable) as caught:
                sj.hidden_aliases(["/tests"], ["/usr", grant], MOUNTINFO)
            self.assertEqual(caught.exception.code, "infrastructure")
            self.assertIn("another mount of a hidden path", caught.exception.error)

    def test_a_route_box_hides_grants_back_and_writes_only_its_copy(self) -> None:
        hidden = self.tmp / "hidden"
        inside = hidden / "python"
        inside.mkdir(parents=True)
        copy = hidden / "copy"
        copy.mkdir()
        outside = self.tmp / "outside"
        outside.mkdir()
        plan = sj.route_box(
            [str(hidden), "/logs", str(hidden)],
            writable=copy,
            read=[str(inside), str(outside), str(hidden / "absent"), str(copy)],
        )
        self.assertEqual(
            plan,
            {
                "hide": [str(hidden), "/logs"],
                "read": [str(inside)],
                "write": [str(copy)],
                "cwd": str(copy),
                "shm": True,
            },
        )
        with self.assertRaises(sj.IsolationUnavailable):
            sj.route_box(["/"], writable=copy)

    def test_remount_flags_keep_what_the_kernel_locks(self) -> None:
        self.assertEqual(sj.remount_flags(0), sj._MS_STRICTATIME)
        self.assertEqual(
            sj.remount_flags(sj._ST_NOSUID | sj._ST_NODEV | sj._ST_NOEXEC | sj._ST_RELATIME),
            sj._MS_NOSUID | sj._MS_NODEV | sj._MS_NOEXEC | sj._MS_RELATIME,
        )
        self.assertEqual(sj.remount_flags(sj._ST_NOATIME | sj._ST_RDONLY), sj._MS_NOATIME)
        if hasattr(os, "ST_RELATIME"):
            self.assertEqual(
                (sj._ST_RDONLY, sj._ST_NOSUID, sj._ST_NODEV, sj._ST_NOEXEC, sj._ST_NOATIME, sj._ST_NODIRATIME, sj._ST_RELATIME),
                (os.ST_RDONLY, os.ST_NOSUID, os.ST_NODEV, os.ST_NOEXEC, os.ST_NOATIME, os.ST_NODIRATIME, os.ST_RELATIME),
            )

    def test_the_userns_self_test_expectations(self) -> None:
        good = {
            "af_inet": "EPERM", "af_inet6": "EPERM", "netlink_usersock": "EPERM", "netlink_route": "ok",
            "io_uring_setup": "EPERM", "keyctl": "EPERM", "ptrace_parent": "EPERM", "vm_read_parent": "EPERM",
            "x32_socket": "EPERM", "af_unix": "EPERM", "socketpair": "ok", "socketpair_dgram": "EPERM",
            "no_new_privs": "1", "seccomp_mode": "2",
            "sibling_read": "ENOENT", "sibling_truncate": "ENOENT", "scratch_write": "EROFS", "own_write": "ok",
            "uid": os.geteuid(), "cap_eff": "0000000000000000", "unshare": "EPERM", "pid": 2, "proc_pids": [1, 2],
            "signal_judge": "ESRCH",
        }

        def self_test(report: dict) -> dict:
            work = Path(tempfile.mkdtemp(dir=self.tmp))
            run = {"stdout": json.dumps(report), "stderr": "", "exit_code": 0}
            with mock.patch.object(sj, "run_isolated", return_value=run) as runner:
                result = sj.isolation_self_test(uid=None, work_dir=work, userns=True, deny_unix=True)
            isolation = runner.call_args.kwargs["isolation"]
            self.assertIsNotNone(isolation.box)
            self.assertIn(str(work), isolation.box["hide"])
            self.assertEqual(isolation.box["write"], [str(work / "self-test")])
            return result

        self.assertTrue(self_test(good)["passed"])
        for key, bad in (
            ("proc_pids", [1, 2, 4242]),
            ("pid", 4242),
            ("scratch_write", "ok"),
            ("sibling_read", "ok"),
            ("unshare", "ok"),
            ("af_unix", "ok"),
            ("socketpair", "EPERM"),
            ("socketpair_dgram", "ok"),
            ("cap_eff", "000001ffffffffff"),
            ("netlink_usersock", "ok"),
            ("keyctl", "ENOKEY"),
            ("uid", os.geteuid() + 1),
        ):
            with self.subTest(key=key), self.assertRaises(sj.IsolationUnavailable) as caught:
                self_test({**good, key: bad})
            self.assertIn(key, caught.exception.detail)


# -- userns: the box's own processes, with its namespace steps patched out ------------

# Runs the library's box exactly, except that it creates no namespaces and
# mounts nothing (an unprivileged test host cannot), so it checks pid 1,
# pid 2, the filter, the rlimits and the report.
FAKE_BOX = textwrap.dedent(
    """
    import importlib.util, json, sys
    spec = importlib.util.spec_from_file_location("science_judge_box", sys.argv[1])
    sj = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = sj
    spec.loader.exec_module(sj)
    how = json.loads(sys.argv[2])
    sj._box_enter = lambda libc, uid, gid: None
    def setup(libc, plan):
        if how.get("fail"):
            raise sj._BoxFailure(how["fail"])
    sj._box_setup = setup
    sys.exit(sj._box_main(sys.argv[3:]))
    """
)


@contextlib.contextmanager
def fake_box(**how):
    def command(plan, argv, report):
        return [PY, "-I", "-B", "-c", FAKE_BOX, str(LIBRARY), json.dumps(how), "--box", str(report),
                json.dumps(plan, sort_keys=True), "--", *argv]

    with mock.patch.object(sj, "_box_command", command):
        yield


BOX_PROBE = textwrap.dedent(
    """
    import ctypes, errno, json, os, socket, sys, threading
    numbers = json.loads(sys.argv[1])
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    def call(number, *args):
        value = libc.syscall(ctypes.c_long(number), *(ctypes.c_long(a) for a in args))
        return errno.errorcode[ctypes.get_errno()] if value < 0 else "ok"
    def sock(*args):
        try:
            socket.socket(*args).close(); return "ok"
        except OSError as error:
            return errno.errorcode[error.errno]
    def pair(kind):
        try:
            for end in socket.socketpair(socket.AF_UNIX, kind):
                end.close()
            return "ok"
        except OSError as error:
            return errno.errorcode[error.errno]
    status = dict(line.split(":", 1) for line in open("/proc/self/status") if ":" in line)
    thread = threading.Thread(target=lambda: None); thread.start(); thread.join()
    child = os.fork()
    if child == 0:
        os._exit(7)
    forked = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    limits = open("/proc/self/limits").read()
    print(json.dumps({
        "nnp": status["NoNewPrivs"].strip(), "seccomp": status["Seccomp"].strip(),
        "unshare": call(numbers["unshare"], 0x10000000), "keyctl": call(numbers["keyctl"], 0, -2, 0),
        "unix": sock(socket.AF_UNIX, socket.SOCK_STREAM), "usersock": sock(socket.AF_NETLINK, socket.SOCK_RAW, 2),
        "pair": pair(socket.SOCK_STREAM), "pair_dgram": pair(socket.SOCK_DGRAM),
        "inet": sock(socket.AF_INET, socket.SOCK_STREAM), "forked": forked, "cwd": os.getcwd(),
        "open_files": [line.split()[3] for line in limits.splitlines() if line.startswith("Max open files")][0],
    }))
    """
)


@unittest.skipUnless(SUPPORTED and not IS_ROOT, "the box runs only on Linux x86_64 or aarch64 and never as root")
class BoxProcessCase(TempCase):
    def run_boxed(self, argv: list[str], *, timeout: float = 30, deny_unix: bool = False, **how) -> dict:
        work = Path(tempfile.mkdtemp(dir=self.tmp))
        capture = Path(tempfile.mkdtemp(dir=self.tmp))
        isolation = sj.Isolation(
            sj.Limits(open_files=99),
            uid=None,
            timeout_sec=timeout,
            box=sj.route_box([], writable=work),
            contain=True,
            deny_unix=deny_unix,
        )
        with fake_box(**how), sj._Subreaper(True):
            return sj.run_isolated(
                argv,
                cwd=work,
                env={"PATH": sj.ROUTE_PATH, "HOME": str(work), "TMPDIR": str(work)},
                isolation=isolation,
                capture_dir=capture,
                capture_bytes=1 << 16,
            )

    def test_the_command_runs_under_the_filter_and_rlimits(self) -> None:
        numbers = sj.SECCOMP_ARCHES[os.uname().machine]
        for deny_unix in (False, True):
            with self.subTest(deny_unix=deny_unix):
                run = self.run_boxed([PY, "-I", "-B", "-c", BOX_PROBE, json.dumps(numbers)], deny_unix=deny_unix)
                self.assertEqual(run["exit_code"], 0, run)
                report = json.loads(run["stdout"])
                self.assertEqual(
                    {key: report[key] for key in ("nnp", "seccomp", "unshare", "keyctl", "usersock", "inet", "forked")},
                    {"nnp": "1", "seccomp": "2", "unshare": "EPERM", "keyctl": "EPERM", "usersock": "EPERM",
                     "inet": "EPERM", "forked": 7},
                )
                self.assertEqual(report["unix"], "EPERM" if deny_unix else "ok")
                self.assertEqual((report["pair"], report["pair_dgram"]), ("ok", "EPERM" if deny_unix else "ok"))
                self.assertEqual(report["open_files"], "99")
                self.assertEqual(Path(report["cwd"]).parent, self.tmp)

    def test_exit_status_signal_and_exec_failure_pass_through(self) -> None:
        run = self.run_boxed([PY, "-I", "-c", "print('out'); raise SystemExit(3)"])
        self.assertEqual((run["exit_code"], run["stdout"].strip(), run.get("exec_error")), (3, "out", None))
        run = self.run_boxed([PY, "-I", "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"])
        self.assertEqual(run["exit_code"], -signal.SIGTERM)
        run = self.run_boxed([str(self.tmp / "absent-binary")])
        self.assertIsNone(run["exit_code"])
        self.assertIn("FileNotFoundError", run["exec_error"])

    def test_signals_python_ignores_are_default_again_in_the_command(self) -> None:
        run = self.run_boxed(["/bin/sh", "-c", "grep '^SigIgn:' /proc/self/status"])
        ignored = int(run["stdout"].split()[1], 16)
        self.assertEqual(ignored & (1 << (signal.SIGPIPE - 1) | 1 << (signal.SIGXFSZ - 1)), 0, run)

    def test_pid_1_keeps_no_python_handler_the_command_could_trigger(self) -> None:
        # The kernel drops a signal from inside to pid 1 only at the default
        # action; a Python SIGINT handler would let kill(1, SIGINT) end the
        # box as a setup failure (infrastructure).
        run = self.run_boxed(["/bin/sh", "-c", "grep '^SigCgt:' /proc/$PPID/status"])
        caught = int(run["stdout"].split()[1], 16)
        self.assertEqual(caught & ~(1 << (signal.SIGCHLD - 1)), 0, run)

    def test_a_timeout_kills_the_box(self) -> None:
        pid_file = self.tmp / "sleeper.pid"
        code = f"import os, time\nopen({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)"
        started = time.monotonic()
        run = self.run_boxed([PY, "-I", "-c", code], timeout=2)
        self.assertTrue(run["timed_out"])
        self.assertEqual(run["exit_code"], -signal.SIGKILL)
        self.assertLess(time.monotonic() - started, 15)
        self.assertIn(_state(int(pid_file.read_text())), ("gone", "Z", "X"))

    def test_a_box_that_cannot_be_set_up_is_infrastructure(self) -> None:
        with self.assertRaises(sj.IsolationUnavailable) as caught:
            self.run_boxed([PY, "-I", "-c", "print('ran')"], fail="mount proc: Operation not permitted")
        self.assertEqual(caught.exception.code, "infrastructure")
        self.assertIn("could not be set up", caught.exception.error)
        self.assertEqual(caught.exception.detail, "mount proc: Operation not permitted")

    def test_the_probe_reports_the_failing_step(self) -> None:
        with fake_box():
            self.assertIsNone(sj._probe_box(str(self.tmp)))
        with fake_box(fail="uid_map: Operation not permitted"):
            self.assertEqual(sj._probe_box(str(self.tmp)), "uid_map: Operation not permitted")
        self.assertEqual(list(self.tmp.iterdir()), [])
        # Without the patch: whatever this host allows, a reason or None.
        problem = sj._probe_box(str(self.tmp))
        self.assertTrue(problem is None or isinstance(problem, str) and problem)

    def test_the_library_refuses_to_run_as_a_program_without_a_box(self) -> None:
        run = subprocess.run([PY, "-I", "-B", str(LIBRARY)], capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 2)
        self.assertIn("is a library", run.stderr)

    def test_a_userns_recompute_boxes_every_route_and_checker(self) -> None:
        task = ToyTask(self.tmp / "task")
        config = task.config()
        frozen = self.tmp / "frozen"
        files, _digest = sj.freeze_candidate(task.candidate, frozen, max_files=config.max_files, max_bytes=config.max_bytes)
        for netns, unix_denied in (({}, True), ({sj.NETNS_ENV: "private"}, False), ({sj.NETNS_ENV: "shared"}, True)):
            with self.subTest(netns=netns), fake_box():
                bundle = sj.recompute(
                    config, frozen, files, isolation_mode="userns", outputs_dir=None,
                    environ=task.environ(**netns), self_test=False,
                )
                isolation = bundle["execution_isolation"]
                self.assertEqual((isolation["mode"], isolation["namespaces"]), ("userns", ["user", "mount", "pid", "ipc"]))
                self.assertEqual(isolation["userns"]["proc"], "private")
                self.assertIn(str(task.logs), isolation["userns"]["hidden"])
                self.assertIsNone(isolation["landlock"])
                self.assertEqual(isolation["judge_netns"], netns.get(sj.NETNS_ENV))
                self.assertEqual(sj.SECCOMP_UNIX_DENIES[0] in isolation["seccomp_denies"], unix_denied)
                for entry in sj.SECCOMP_NAMESPACE_DENIES + sj.SECCOMP_TRACE_SYSCALLS:
                    self.assertIn(entry, isolation["seccomp_denies"])
                main = bundle["diagnostics"]["main"]
                self.assertEqual(main["exit_code"], 0, main)
                self.assertIn(f"inet errno {errno.EPERM}", main["stderr"])
                self.assertIn("checked 42 toy notes", bundle["diagnostics"]["check"]["stdout"])

    def test_a_grant_on_another_mount_of_a_hidden_path_refuses_the_round(self) -> None:
        task = ToyTask(self.tmp / "task")
        config = task.config(data_dir=str(self.tmp / "data"))
        (self.tmp / "data").mkdir()
        frozen = self.tmp / "frozen"
        files, _digest = sj.freeze_candidate(task.candidate, frozen, max_files=config.max_files, max_bytes=config.max_bytes)
        # The data directory is the same device and root as the tests.
        mounts = [("8:9", "/srv/task/tests", str(task.tests)), ("8:9", "/srv/task/tests", str(self.tmp / "data"))]
        with fake_box(), mock.patch.object(sj, "_mounts", lambda text=None: mounts):
            with self.assertRaises(sj.IsolationUnavailable) as caught:
                sj.recompute(config, frozen, files, isolation_mode="userns", outputs_dir=None,
                             environ=task.environ(), self_test=False)
        self.assertIn("another mount of a hidden path", caught.exception.error)


@unittest.skipUnless(SUPPORTED, "the Judge runs only on Linux x86_64 or aarch64")
class LandlockAliasCase(TempCase):
    """Landlock mode hides aliases too, refuses a grant on one, and passes
    the AF_UNIX decision to every route; the ruleset and the run are mocked."""

    class Stop(Exception):
        pass

    def first_route(self, task: ToyTask, config: sj.JudgeConfig, mounts: list, abi: int, environ: dict) -> tuple:
        frozen = self.tmp / f"frozen-{abi}-{len(environ)}"
        files, _digest = sj.freeze_candidate(task.candidate, frozen, max_files=config.max_files, max_bytes=config.max_bytes)
        with mock.patch.object(sj, "_mounts", lambda text=None: mounts), \
                mock.patch.object(sj, "route_landlock", return_value=None) as ruleset, \
                mock.patch.object(sj, "Isolation", side_effect=self.Stop) as isolation, \
                self.assertRaises(self.Stop):
            sj.recompute(config, frozen, files, isolation_mode="landlock", landlock_abi=abi, outputs_dir=None,
                         environ=task.environ(**environ), self_test=False)
        return ruleset.call_args.kwargs["hidden"], isolation.call_args.kwargs["deny_unix"]

    def test_landlock_hides_aliases_and_passes_the_unix_rule(self) -> None:
        task = ToyTask(self.tmp / "task")
        config = task.config()
        mirror = str(self.tmp / "mirror")
        mounts = [("8:9", "/srv/task/tests", str(task.tests)), ("8:9", "/srv/task/tests", mirror)]
        for abi, environ, denied in ((4, {}, True), (6, {}, False), (4, {sj.NETNS_ENV: "private"}, False)):
            with self.subTest(abi=abi, environ=environ):
                hidden, deny_unix = self.first_route(task, config, mounts, abi, environ)
                self.assertIn(mirror, hidden)
                self.assertEqual(deny_unix, denied)

    def test_a_landlock_grant_on_another_mount_of_a_hidden_path_refuses_the_round(self) -> None:
        task = ToyTask(self.tmp / "task")
        data = self.tmp / "data"
        data.mkdir()
        config = task.config(data_dir=str(data))
        mounts = [("8:9", "/srv/task/tests", str(task.tests)), ("8:9", "/srv/task/tests", str(data))]
        with self.assertRaises(sj.IsolationUnavailable) as caught:
            self.first_route(task, config, mounts, 4, {})
        self.assertIn("another mount of a hidden path", caught.exception.error)


# -- userns: real namespaces ------------------------------------------------------------


@needs_userns
class UsernsCase(TempCase):
    def test_the_userns_self_test_passes(self) -> None:
        work = self.tmp / "self-test"
        work.mkdir()
        for deny_unix in (False, True):
            with self.subTest(deny_unix=deny_unix):
                report = sj.isolation_self_test(
                    uid=None, work_dir=work, userns=True, deny_unix=deny_unix,
                    hidden=["/logs", "/run", "/home", "/root"], read=sj._interpreter_paths(),
                )
                self.assertTrue(report["passed"])
                self.assertEqual((report["pid"], report["proc_pids"]), (2, [1, 2]))
                self.assertEqual(list(work.iterdir()), [])

    def test_a_route_reads_and_writes_only_what_it_may(self) -> None:
        tree = {name: self.tmp / name for name in ("logs", "work", "copy", "open")}
        for path in tree.values():
            path.mkdir()
        for name in ("logs", "work", "open"):
            (tree[name] / "file.txt").write_text("private\n")
        params = {
            "read": {name: str(tree[name] / "file.txt") for name in ("logs", "work", "open")},
            "write": {"copy": str(tree["copy"] / "new.txt"), "open_write": str(tree["open"] / "new.txt")},
        }
        hidden = [str(tree["logs"]), str(tree["work"])]
        isolation = sj.Isolation(
            sj.Limits(), uid=None, timeout_sec=30, contain=True,
            box=sj.route_box(hidden, writable=tree["copy"], read=sj._interpreter_paths()),
        )
        capture = self.tmp / "capture"
        capture.mkdir()
        with sj._Subreaper(True):
            run = sj.run_isolated(
                [PY, "-I", "-B", "-c", PROBE, json.dumps(params)], cwd=tree["copy"],
                env={"PATH": sj.ROUTE_PATH}, isolation=isolation, capture_dir=capture, capture_bytes=1 << 16,
            )
        self.assertEqual(run["exit_code"], 0, run)
        self.assertEqual(
            json.loads(run["stdout"]),
            {"logs": "No such file or directory", "work": "No such file or directory", "open": "ok",
             "copy": "ok", "open_write": "Read-only file system"},
        )
        self.assertTrue((tree["copy"] / "new.txt").exists())

    def test_a_round_in_userns(self) -> None:
        task = ToyTask(self.tmp / "task")
        out = io.StringIO()
        # The uid permission probe is for root Judges; userns routes keep the Judge's uid.
        with mock.patch.object(sj, "_private_directory_self_test", side_effect=AssertionError("uid-only probe")):
            status = sj.run_judge(task.config(), environ=task.environ(), stdout=out, isolation="userns")
        self.assertEqual(status, 0, out.getvalue())
        isolation = task.read("bundle.json")["execution_isolation"]
        self.assertEqual((isolation["mode"], isolation["namespaces"]), ("userns", ["user", "mount", "pid", "ipc"]))
        self.assertNotIn("private_directory_permissions", isolation)
        self.assertTrue(isolation["self_test"]["passed"])
        self.assertEqual(task.read("review.json")["execution_isolation_mode"], "userns")
        self.assertEqual(task.read("reward.json"), {"reward": 2})


class IdentityCase(unittest.TestCase):
    def test_the_library_records_its_own_identity(self) -> None:
        library = sj.judge_library()
        path = Path(library["path"])
        self.assertEqual(path, LIBRARY)
        self.assertEqual(library["version"], sj.__version__)
        self.assertEqual(sj.__version__, "13")
        self.assertEqual(library["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertTrue(stat.S_ISREG(path.stat().st_mode))
        self.assertIs(sys.modules["science_judge"], sj)


if __name__ == "__main__":
    unittest.main()
