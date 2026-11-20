import ctypes
import errno
import os
import struct
import unittest
from unittest import mock
from test_science_judge import sj


class Compatibility(unittest.TestCase):
    def test_scope_probe_preserves_all_other_rights_and_closes_fds(self):
        for allow in (False, True):
            for supported in (3, 1, 0):
                with self.subTest(allow=allow, supported=supported):
                    calls, fds = [], []
                    def syscall(_self, _name, address, size, _flags):
                        fs, net, scope = struct.unpack('<QQQ', ctypes.string_at(address, size))
                        calls.append((fs, net, scope))
                        if scope & ~supported:
                            ctypes.set_errno(errno.EINVAL); return -1
                        fd = os.open(os.devnull, os.O_RDONLY); fds.append(fd); return fd
                    with mock.patch.object(sj.Landlock, '_syscall', syscall):
                        if supported == 3 or (supported == 1 and allow):
                            rules = sj.Landlock(6, net_tcp=True, scoped=True, allow_no_signal=allow)
                            self.assertEqual(rules.describe()['signal_scoping'], supported == 3)
                            self.assertEqual(rules.describe()['operator_fallback'], supported == 1)
                            rules.close()
                        else:
                            with self.assertRaises(sj.IsolationUnavailable):
                                sj.Landlock(6, net_tcp=True, scoped=True, allow_no_signal=allow)
                    self.assertTrue(all(fs == 65535 and net == 3 for fs, net, _ in calls))
                    self.assertEqual([c[2] for c in calls], [3] if supported == 3 or not allow else [3, 1])
                    for fd in fds:
                        with self.assertRaises(OSError): os.fstat(fd)

    def test_permission_errors_are_not_downgraded(self):
        def denied(*_args): ctypes.set_errno(errno.EPERM); return -1
        with mock.patch.object(sj.Landlock, '_syscall', side_effect=denied) as syscall:
            with self.assertRaises(sj.IsolationUnavailable):
                sj.Landlock(6, net_tcp=True, scoped=True, allow_no_signal=True)
            self.assertEqual(syscall.call_count, 1)

    def test_newer_abi_is_not_downgraded(self):
        def rejected(*_args):
            ctypes.set_errno(errno.EINVAL)
            return -1
        with mock.patch.object(sj.Landlock, '_syscall', side_effect=rejected) as syscall:
            with self.assertRaises(sj.IsolationUnavailable):
                sj.Landlock(7, net_tcp=True, scoped=True, allow_no_signal=True)
            self.assertEqual(syscall.call_count, 1)

    def test_general_operator_setting_reaches_science_probe(self):
        for environ, allowed in (
            ({}, False),
            ({sj.ALLOW_MISSING_SIGNAL_ENV: "0"}, False),
            ({sj.ALLOW_MISSING_SIGNAL_ENV: "1"}, True),
            ({sj.ISOLATION_FALLBACK_ENV: "landlock-no-signal"}, False),
        ):
            with self.subTest(environ=environ):
                with mock.patch.object(sj, 'landlock_abi', return_value=(6, "")), mock.patch.object(sj, 'Landlock') as rules:
                    rules.return_value.scoped = 1 if allowed else 3
                    sj.detect_isolation(sj.JudgeConfig(science_track="scientific_discovery", workdir="/workspace", routes=(), audit_seconds=40, review_seconds=40), isolation="landlock", environ=environ)
                    self.assertEqual(rules.call_args.kwargs['allow_no_signal'], allowed)
