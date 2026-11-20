"""Behavioral tests for the optional compute-node diagnostic (no real jobs)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / '.agents/skills/cluster-harbor-task-validator/scripts/site_check.sh'
BASH = shutil.which('bash')
TIMEOUT = shutil.which('timeout')


class SiteCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.image = self.root / 'image.sif'
        self.image.touch()
        self.log = self.root / 'calls.jsonl'

    def executable(self, name, body):
        p = self.bin / name
        p.write_text(f'#!{sys.executable}\n' + body)
        p.chmod(0o755)
        return str(p)

    def run_script(self, args=(), **overrides):
        env = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ.get('PATH', ''),
                   HOME=str(self.root), TMPDIR=str(self.root), LSB_JOBID='diagnostic-test',
                   APPTAINER='', PODMAN='', TEST_CALLS=str(self.log), TEST_BIN=str(self.bin))
        env.pop('SLURM_JOB_ID', None)
        env.update(overrides)
        return subprocess.run([BASH, str(SCRIPT), *args], env=env,
                              capture_output=True, text=True, timeout=15)

    def runtime_stubs(self):
        self.executable('python3', r'''
import os, sys
args=sys.argv[1:]
if args and args[0].endswith('host_probe.py'):
    if args[1] in ('userns', 'landlock') and os.environ.get('TEST_HOST_PROBE_EMPTY'): sys.exit(0)
    if args[1] in ('userns', 'landlock') and os.environ.get('TEST_HOST_PROBE_FAIL'):
        print('RESULT '+('HOST_USERNS' if args[1]=='userns' else 'LANDLOCK')+' OK partial output')
        sys.exit(23)
    if args[1] == 'userns': print('RESULT HOST_USERNS OK mocked host probe')
    elif args[1] == 'landlock': print('RESULT LANDLOCK OK mocked host probe')
    elif args[1] == 'nonet-wrap':
        os.execv(args[2], args[2:])
else:
    os.execv(sys.executable, [sys.executable, *args])
''')
        self.executable('apptainer', r'''
import json, os, signal, sys, time
args=sys.argv[1:]
with open(os.environ['TEST_CALLS'],'a') as f: f.write(json.dumps(['apptainer',*args])+'\n')
if os.environ.get('TEST_HANG') == '1':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(30)
prefix='SINGULARITY' if os.environ.get('TEST_SINGULARITY') else 'APPTAINER'
if args[0]=='--version':
    if os.environ.get('TEST_VERSION_WARNING'): print('DEPRECATED USAGE: Environment variable SINGULARITY_BIND detected',file=sys.stderr)
    print('singularity-ce version 4.1.0' if prefix=='SINGULARITY' else 'apptainer version test')
elif args[0]=='buildcfg':
    if os.environ.get('TEST_CONFIG'): print(prefix+'_CONF_FILE='+os.environ['TEST_CONFIG'])
    print(prefix+'_SUID_INSTALL='+os.environ.get('TEST_SUID','0'))
elif args[0]=='exec':
    if os.environ.get('TEST_EXEC_FAIL') == '1':
        print('unrelated setup failure',file=sys.stderr); sys.exit(23)
    if args[-2:]==['cat','/proc/self/mountinfo']:
        print('1 0 0:1 / / rw - tmpfs tmpfs rw')
    elif '-c' in args and '/proc/self/ns/pid' in args[-1]:
        print(os.readlink('/proc/self/ns/pid') if os.environ.get('TEST_SAME_PID') else 'pid:[999999999999]')
    elif args[-1]=='/rsi_sock_probe.py':
        for n in ['inet','inet6','packet','netlink_usersock']: print('SOCK',n,'DENIED',1)
        for n in ['unix','netlink_route','socketpair_unix']: print('SOCK',n,'ALLOWED')
    elif args[-1]=='/rsi_box_probe.py':
        for n in ['UNSHARE','FRESH_PROC','VISIBLE_PIDS','HIDE_DIR','READONLY','PAUSE_SETSID','NESTED_UNSHARE']: print('RESULT BOX_'+n+' OK')
    elif args[-2]=='-c': print('Seccomp:\t2')
''')
        self.executable('podman', r'''
import json, os, sys
args=sys.argv[1:]
with open(os.environ['TEST_CALLS'],'a') as f: f.write(json.dumps(['podman',*args])+'\n')
mode=os.environ.get('TEST_PODMAN','ok')
if '--version' in args: print('podman version test')
elif 'info' in args:
    if mode=='info-error': print('generic storage unavailable',file=sys.stderr); sys.exit(17)
    if mode=='info-invalid': print('not JSON'); sys.exit(0)
    print(json.dumps({'host': {'conmon': {'path': '/test/conmon'}}}))
elif 'pull' in args:
    if mode=='pull-error': print('a message without registry keywords',file=sys.stderr); sys.exit(19)
elif 'build' in args:
    overlay='--storage-driver=overlay' in args
    hostns='--network=host' in args
    if mode=='build-error' or (mode=='hostns-only' and not hostns) or (mode=='overlay-error' and overlay):
        print('opaque failure without error classifier keywords',file=sys.stderr); sys.exit(21)
''')

    def full_run(self, **env):
        if not TIMEOUT or sys.platform != 'linux': self.skipTest('Linux with GNU timeout required')
        self.runtime_stubs()
        return self.run_script(['--apptainer',str(self.bin/'apptainer'),'--image',str(self.image),
                                '--podman',str(self.bin/'podman')], **env)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_value_options_reject_missing_empty_or_another_option_before_side_effects(self):
        for option in ['--apptainer','--apptainer-config','--image','--podman','--conmon','--runtime','--podman-base','--workdir']:
            for suffix in [[],[''],['--keep'],['-h']]:
                with self.subTest(option=option,suffix=suffix):
                    p=self.run_script([option,*suffix])
                    self.assertEqual(p.returncode,2,p.stderr)
                    self.assertIn('missing value',p.stderr)
                    self.assertEqual(list(self.root.glob('rsi-site-check.*')),[])

    def test_no_timeout_exits_before_runtime_or_temp_files(self):
        # mktemp is available and records attempted side effects. The former
        # unbounded fallback reaches it; missing coreutils must stop earlier.
        marker=self.root/'mktemp-attempted'
        self.executable('mktemp', f"from pathlib import Path\nPath({str(marker)!r}).touch()\nraise SystemExit(1)\n")
        p=self.run_script(PATH=str(self.bin))
        self.assertEqual(p.returncode,2)
        self.assertIn('GNU timeout',p.stderr)
        self.assertEqual(list(self.root.glob('rsi-site-check.*')),[])
        self.assertFalse(self.log.exists())
        self.assertFalse(marker.exists())

    def test_failed_host_probes_do_not_publish_partial_success(self):
        p=self.full_run(TEST_HOST_PROBE_FAIL='1')
        for name in ['HOST_USERNS','LANDLOCK']:
            self.assertIn('RESULT '+name+' WARN probe exit 23',p.stdout)
            self.assertFalse(any(line.startswith('RESULT '+name+' OK') for line in p.stdout.splitlines()))

    def test_empty_host_probes_are_not_silently_omitted(self):
        p=self.full_run(TEST_HOST_PROBE_EMPTY='1')
        for name in ['HOST_USERNS','LANDLOCK']:
            self.assertIn('RESULT '+name+' WARN probe exit 0 or no result',p.stdout)

    def test_podman_info_failure_does_not_report_ok_or_attempt_build(self):
        p=self.full_run(TEST_PODMAN='info-error')
        self.assertIn('RESULT PODMAN_INFO WARN exit 17',p.stdout)
        self.assertNotIn('RESULT PODMAN_INFO OK',p.stdout)
        self.assertNotIn('RESULT PODMAN_CONMON OK',p.stdout)
        self.assertFalse(any('build' in call or 'pull' in call for call in self.calls() if call[0]=='podman'))

    def test_invalid_info_json_cannot_pass(self):
        p=self.full_run(TEST_PODMAN='info-invalid')
        self.assertIn('RESULT PODMAN_INFO WARN',p.stdout)
        self.assertNotIn('RESULT PODMAN_INFO OK',p.stdout)

    def test_unknown_apptainer_config_is_not_assumed_safe(self):
        p=self.full_run()
        self.assertIn('RESULT APPTAINER_PID_NS SKIP',p.stdout)
        self.assertIn('RESULT APPTAINER_SITE_BINDS SKIP site bind configuration unknown',p.stdout)
        self.assertIn('RESULT APPTAINER_PID_VIRTUAL OK',p.stdout)

    def test_failed_exec_without_expected_warning_is_not_a_pid_pass(self):
        p=self.full_run(TEST_EXEC_FAIL='1')
        self.assertIn('RESULT APPTAINER_EXEC FAIL exit 23',p.stdout)
        self.assertIn('RESULT APPTAINER_PID_VIRTUAL SKIP',p.stdout)
        self.assertNotIn('RESULT APPTAINER_PID_VIRTUAL OK',p.stdout)
        self.assertIn('RESULT APPTAINER_SITE_BINDS SKIP',p.stdout)

    def test_measured_shared_pid_namespace_needs_isolation(self):
        p=self.full_run(TEST_SAME_PID='1')
        self.assertIn('RESULT APPTAINER_PID_VIRTUAL NEEDS contained process shares host',p.stdout)

    def test_authoritative_config_and_helper_overrides(self):
        if not TIMEOUT or sys.platform != 'linux': self.skipTest('Linux with GNU timeout required')
        self.runtime_stubs()
        conf=self.root/'apptainer.conf'; conf.write_text('allow pid ns = yes\n')
        p=self.run_script(['--apptainer',str(self.bin/'apptainer'),'--image',str(self.image),
                           '--podman',str(self.bin/'podman'),'--apptainer-config',str(conf),
                           '--conmon','/explicit/conmon','--runtime','/explicit/runtime'])
        self.assertIn('RESULT APPTAINER_PID_NS OK',p.stdout)
        self.assertIn('RESULT APPTAINER_SITE_BINDS OK',p.stdout)
        calls=[c for c in self.calls() if c[0]=='podman' and 'info' in c]
        self.assertIn('/explicit/conmon',calls[0]); self.assertIn('/explicit/runtime',calls[0])

    def test_podman_is_not_guessed_from_home_directories(self):
        if not TIMEOUT or sys.platform != 'linux': self.skipTest('Linux with GNU timeout required')
        self.runtime_stubs()
        hidden=self.root/'another-install/bin'
        hidden.mkdir(parents=True)
        (self.bin/'podman').rename(hidden/'podman')
        # The host's own Podman (e.g. /usr/bin/podman) must not be found either.
        host=self.root/'host-bin'; host.mkdir()
        for d in os.environ.get('PATH','').split(os.pathsep):
            for name in (os.listdir(d) if os.path.isdir(d) else ()):
                if name!='podman' and not os.path.lexists(host/name): (host/name).symlink_to(Path(d)/name)
        p=self.run_script(['--apptainer',str(self.bin/'apptainer'),'--image',str(self.image)],
                          PATH=str(self.bin)+os.pathsep+str(host))
        self.assertIn('RESULT PODMAN SKIP',p.stdout)
        self.assertFalse(any(c[0]=='podman' for c in self.calls()))

    def test_buildcfg_reported_config_is_used_without_directory_search(self):
        conf=self.root/'configured.conf'; conf.write_text('allow pid ns = yes\n')
        p=self.full_run(TEST_CONFIG=str(conf))
        self.assertIn('RESULT APPTAINER_PID_NS OK',p.stdout)
        self.assertIn('RESULT APPTAINER_SITE_BINDS OK',p.stdout)

    def test_singularity_ce_is_supported_and_setuid_mode_is_named(self):
        p=self.full_run(TEST_SINGULARITY='1')
        self.assertIn('RESULT APPTAINER OK',p.stdout)
        self.assertIn('is SingularityCE (container variables are SINGULARITYENV_*)',p.stdout)
        self.assertNotIn('APPTAINER NEEDS',p.stdout)
        self.assertIn('suid_install=0 allow_setuid=unknown conf=unknown (network_isolation = "seccomp" needs non-setuid mode)',p.stdout)
        conf=self.root/'singularity.conf'
        for allowed,setuid in (('yes',True),('no',False),('\tno',False)):
            with self.subTest(allow_setuid=allowed):
                conf.write_text(f'allow setuid ={allowed}\n')
                p=self.full_run(TEST_SINGULARITY='1',TEST_SUID='1',TEST_CONFIG=str(conf))
                info=next(line for line in p.stdout.splitlines() if line.startswith('RESULT APPTAINER_SETUID INFO'))
                self.assertEqual('setuid SingularityCE' in info,setuid,info)
                self.assertNotIn('SUMMARY NEEDS APPTAINER ',p.stdout)
        # An Apptainer setuid install keeps the general note, even when its
        # stderr mentions SINGULARITY: only --version stdout decides.
        conf.write_text('allow setuid = yes\n')
        p=self.full_run(TEST_SUID='1',TEST_CONFIG=str(conf),TEST_VERSION_WARNING='1')
        self.assertIn('RESULT APPTAINER OK /',p.stdout)
        self.assertNotIn('SingularityCE',p.stdout)

    def test_pull_failure_never_infers_namespace_problem(self):
        p=self.full_run(TEST_PODMAN='pull-error')
        self.assertIn('RESULT PODMAN_PULL_VFS WARN',p.stdout)
        self.assertIn('RESULT PODMAN_BUILD_PLAIN SKIP',p.stdout)
        self.assertNotIn('RESULT PODMAN_BUILD_PLAIN NEEDS',p.stdout)
        self.assertFalse(any('build' in c for c in self.calls() if c[0]=='podman'))

    def test_host_namespace_recommendation_requires_measured_success(self):
        p=self.full_run(TEST_PODMAN='hostns-only')
        self.assertIn('RESULT PODMAN_BUILD_PLAIN NEEDS',p.stdout)
        self.assertIn('RESULT PODMAN_BUILD_HOSTNS OK',p.stdout)

    def test_failed_builds_do_not_claim_a_working_alternative(self):
        p=self.full_run(TEST_PODMAN='build-error')
        self.assertIn('RESULT PODMAN_BUILD_PLAIN WARN',p.stdout)
        self.assertIn('RESULT PODMAN_BUILD_OVERLAY WARN',p.stdout)
        self.assertNotIn('RESULT PODMAN_BUILD_OVERLAY NEEDS',p.stdout)

    def test_overlay_recommendation_requires_working_vfs(self):
        p=self.full_run(TEST_PODMAN='overlay-error')
        self.assertIn('RESULT PODMAN_BUILD_PLAIN OK',p.stdout)
        self.assertIn('RESULT PODMAN_BUILD_OVERLAY NEEDS',p.stdout)

    def test_pull_and_build_share_single_uid_storage_options(self):
        p=self.full_run()
        self.assertIn('RESULT PODMAN_BUILD_OVERLAY OK',p.stdout)
        for c in self.calls():
            if c[0]=='podman' and ('build' in c or 'pull' in c):
                option='vfs.ignore_chown_errors=true' if '--storage-driver=vfs' in c else 'ignore_chown_errors=true'
                self.assertIn(option,c)
                if 'build' in c: self.assertIn('--pull=never',c)

    def test_hung_probes_are_killed_after_term_grace(self):
        if not TIMEOUT or sys.platform != 'linux': self.skipTest('Linux with GNU timeout required')
        self.runtime_stubs()
        # Shorten the real timeout, retaining its process-group and hard-kill
        # semantics. The fake runtime ignores TERM, so no unbounded fallback
        # can complete this full-script test before its outer 15 s guard.
        self.executable('timeout', f'''
import os, sys
args=sys.argv[1:]
assert args[0]=='--kill-after=5', args
os.execv({TIMEOUT!r}, [{TIMEOUT!r}, '--kill-after=0.1', '0.1', *args[2:]])
''')
        p=self.run_script(['--apptainer',str(self.bin/'apptainer'),'--image',str(self.image)], TEST_HANG='1')
        self.assertIn('RESULT APPTAINER FAIL --version failed',p.stdout)
        self.assertNotIn('RESULT APPTAINER_EXEC OK',p.stdout)
        self.assertEqual(list(self.root.glob('rsi-site-check.*')),[])


if __name__=='__main__': unittest.main()
