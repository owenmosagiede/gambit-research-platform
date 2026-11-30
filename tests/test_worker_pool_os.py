"""The publication adapter is backed by a kernel write-denial boundary."""
import os
from pathlib import Path
import subprocess
import sys
import threading
from tempfile import TemporaryDirectory
import unittest

from services.worker_pool_os import numeric_environment, worker_environment, process_identity, ContainmentUnavailable


class ProcessContainmentTests(unittest.TestCase):
    def test_numerical_threads_are_fixed_before_child_imports(self):
        value = numeric_environment({'PATH': '/bin', 'OMP_NUM_THREADS': '99'})
        self.assertEqual(value['PATH'], '/bin')
        for key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'BLIS_NUM_THREADS', 'NUMEXPR_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS'):
            self.assertEqual(value[key], '1')

    def test_worker_receives_no_service_credentials_or_ssh_agent(self):
        value = worker_environment({'PATH': '/bin', 'GAMBIT_SHARED_INPUTS_DIR': '/shelf',
            'AWS_SECRET_ACCESS_KEY': 'private', 'SSH_AUTH_SOCK': '/agent',
            'GAMBIT_AUTH_SECRET': 'private'}, source='/source', staging='/stage')
        self.assertEqual(value['GAMBIT_SHARED_INPUTS_DIR'], '/shelf')
        self.assertFalse(set(value) & {'AWS_SECRET_ACCESS_KEY', 'SSH_AUTH_SOCK', 'GAMBIT_AUTH_SECRET'})

    @unittest.skipIf(sys.platform == 'linux', 'Unsupported-host proof')
    def test_unsupported_platform_has_no_unconfined_fallback(self):
        with self.assertRaises(ContainmentUnavailable): process_identity()

    @unittest.skipUnless(sys.platform == 'linux', 'Hosted Linux must exercise real Landlock denial')
    def test_worker_cannot_write_rename_unlink_or_create_authority(self):
        with TemporaryDirectory() as temporary:
            base = Path(temporary).resolve(); private = base/'private'; private.mkdir(mode=0o700)
            authority = base/'authority'; authority.mkdir(); (authority/'record').write_bytes(b'original')
            script = r'''
import os, pathlib, sys, threading, fcntl
from services.worker_pool_os import confine_writes
p,a=map(pathlib.Path,sys.argv[1:]);result=confine_writes(p)
(p/'proposal').write_bytes(b'private')
before=(a/'record').stat()
operations=[lambda:(a/'record').write_bytes(b'changed'),lambda:(a/'new').write_bytes(b'new'),lambda:(a/'record').unlink(),lambda:os.rename(p/'proposal',a/'moved'),lambda:(a/'link').symlink_to(p/'proposal'),lambda:os.chmod(a/'record',0o777),lambda:os.utime(a/'record',ns=(1,1)),lambda:os.chown(a/'record',os.getuid(),os.getgid())]
if hasattr(os,'setxattr'):operations.extend([lambda:os.setxattr(a/'record','user.pool',b'changed'),lambda:os.removexattr(a/'record','user.pool')])
with (a/'record').open('rb') as source:
    try:fcntl.ioctl(source.fileno(),0x40086602,b'\0'*8)
    except PermissionError:pass
    else:raise AssertionError('Filesystem metadata ioctl escaped denial')
for operation in operations:
    try:operation()
    except PermissionError:pass
    else:raise AssertionError('An authoritative mutation escaped containment')
assert (a/'record').read_bytes()==b'original'
after=(a/'record').stat()
assert (before.st_mode,before.st_mtime_ns,before.st_uid,before.st_gid)==(after.st_mode,after.st_mtime_ns,after.st_uid,after.st_gid)
assert (p/'proposal').read_bytes()==b'private'
assert result['syscall_policy']['metadata_mutation_allowed'] is False
outcome=[]
def future_thread():
    try:os.chmod(a/'record',0o777)
    except PermissionError:outcome.append('denied')
t=threading.Thread(target=future_thread);t.start();t.join()
assert outcome==['denied']
print(result['mechanism'])
'''
            completed = subprocess.run([sys.executable, '-B', '-c', script, str(private), str(authority)],
                env=numeric_environment(dict(os.environ)), capture_output=True, text=True, timeout=30)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn('linux_landlock', completed.stdout)

    @unittest.skipUnless(sys.platform == 'linux', 'Hosted Linux must exercise confined RPC and renewal')
    def test_confined_unix_rpc_timeout_and_future_thread_heartbeat_work(self):
        from runtime.worker_pool_broker import RPCServer
        with TemporaryDirectory() as temporary:
            base = Path(temporary).resolve(); private = base/'private'; private.mkdir(mode=0o700)
            received = []; owner = {}; stopped = threading.Event()
            server = RPCServer(base/'broker.sock', allowed_uids={os.geteuid()},
                handler=lambda op, payload, claim: received.append(op) or {'renewed': True},
                peer_validator=lambda pid, uid, gid, claim: pid == owner.get('pid') and claim == {'test': 'claim'})
            server.open(); serving = threading.Thread(target=server.serve, args=(stopped,), daemon=True); serving.start()
            script = r'''
import pathlib,sys,threading
from services.worker_pool_os import confine_writes
confine_writes(pathlib.Path(sys.argv[1]))
from runtime.worker_pool_broker import RPCClient
def renewal():
    result=RPCClient(sys.argv[2],{'test':'claim'},timeout=2).call('renew')
    assert result=={'renewed':True}
renewal()
done=[]
def heartbeat():renewal();done.append(True)
t=threading.Thread(target=heartbeat);t.start();t.join();assert done==[True]
print('confined-rpc-renewal-passed')
'''
            try:
                process = subprocess.Popen([sys.executable, '-B', '-c', script, str(private), str(server.path)],
                    env=numeric_environment(dict(os.environ, TMPDIR=str(private))), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                owner['pid'] = process.pid
                output, error = process.communicate(timeout=30)
                self.assertEqual(process.returncode, 0, error)
                self.assertIn('confined-rpc-renewal-passed', output)
                self.assertEqual(received, ['renew', 'renew'])
            finally:
                stopped.set(); serving.join(timeout=5); server.close()


if __name__ == '__main__': unittest.main()
