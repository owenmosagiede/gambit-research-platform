"""Fenced publication boundaries, real process death and hostile worker aliases."""
import hashlib
import fcntl
import json
import multiprocessing
import os
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from runtime.worker_pool_registry import Registry, PoolConflict, StaleClaim
from runtime.worker_pool_broker import Broker, RPCClient, RPCServer, hash_file, witness, _receive, MAX_FRAME_BYTES


def native_validate(proposal, task):
    return {'request_id': task['request_id'], 'artifact': proposal['metadata'].get('artifact')}


def native_ack(proposal, task, installed):
    # This fixture models an idempotent native index/event operation, not science.
    root = Path(proposal['metadata']['fixture_root'])
    path = root/'index.json'
    value = {'checkpoint': {'record': installed[-1]['sha256']}}
    if path.exists():
        if json.loads(path.read_text()) != value: raise PoolConflict('Index conflict')
    else:
        path.write_text(json.dumps(value))
    return value


def die_while_publishing(root, epoch, claim, files, point):
    registry = Registry(root)
    registry.epoch = epoch
    def crash(at, detail):
        if at == point: os._exit(73)
    broker = Broker(registry, worker_staging={'a': Path(root)/'worker'}, crash_hook=crash)
    broker.publish(claim, files, metadata={'fixture_root': root, 'artifact': 'original'},
                   validate=native_validate, acknowledge=native_ack)


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.worker = self.root/'worker'
        self.worker.mkdir()
        self.registry = Registry(self.root)
        self.registry.start_coordinator(host_boot_id='boot')
        for worker in ('a', 'b'):
            self.registry.register_worker(worker, worker+'-session', implementation={'id': 'impl'},
                host_boot_id='boot', process_identity={'pid': os.getpid(), 'start': worker})
        self.registry.set_mode('running')
        self.task = self.registry.add_task(kind='research', request_id='request', phase='P1', attempt_id='attempt')
        self.claim = self.registry.claim('a', 'a-session', self.task)
        self.broker = Broker(self.registry, worker_staging={'a': self.worker})

    def file(self, name='record', data=b'original', destination='storage/catalog/records/result.json'):
        path = self.worker/name
        path.write_bytes(data)
        return {'source': str(path), 'destination': destination,
                'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)}

    def publish(self, files, **kw):
        return self.broker.publish(self.claim, files,
            metadata={'fixture_root': str(self.root), 'artifact': 'original'},
            validate=native_validate, acknowledge=native_ack, **kw)

    def test_worker_writable_handle_cannot_change_accepted_bytes(self):
        member = self.file()
        source = Path(member['source'])
        with source.open('r+b') as retained:
            def validate(proposal, task):
                retained.seek(0); retained.write(b'hostile!'); retained.flush()
                return native_validate(proposal, task)
            result = self.broker.publish(self.claim, [member],
                metadata={'fixture_root': str(self.root)}, validate=validate, acknowledge=native_ack)
        final = self.root/member['destination']
        self.assertEqual(final.read_bytes(), b'original')
        self.assertNotEqual(final.stat().st_ino, source.stat().st_ino)
        self.assertEqual(result['acknowledgement'], json.loads((self.root/'index.json').read_text()))

    def test_cancellation_during_heavy_validation_rejects_before_install(self):
        member = self.file()
        def validate(proposal, task):
            self.registry.cancel(self.task)
            return native_validate(proposal, task)
        with self.assertRaises(StaleClaim):
            self.broker.publish(self.claim, [member], validate=validate, acknowledge=native_ack)
        self.assertFalse((self.root/member['destination']).exists())
        self.assertEqual(self.registry.snapshot()['commit_intents'], [])

    def test_revocation_and_install_are_same_guard(self):
        member = self.file()
        entered, release, revoked = threading.Event(), threading.Event(), threading.Event()
        errors = []
        def hook(point, detail):
            if point == 'intent_durable':
                entered.set()
                if not release.wait(5): raise RuntimeError('Test failed to release install')
        self.broker.crash_hook = hook
        def publish():
            try: self.publish([member])
            except Exception as exc: errors.append(exc)
        publisher = threading.Thread(target=publish)
        publisher.start(); self.assertTrue(entered.wait(5))
        def revoke():
            self.registry.revoke(self.task, proof='publication_authority_revoked'); revoked.set()
        revoker = threading.Thread(target=revoke)
        revoker.start()
        self.assertFalse(revoked.wait(.05))
        release.set(); publisher.join(5); revoker.join(5)
        self.assertFalse(errors)
        self.assertTrue(revoked.is_set())
        self.assertTrue((self.root/member['destination']).exists())
        with self.assertRaises(StaleClaim): self.publish([member])

    def test_crash_at_each_boundary_reconciles_without_recalculation(self):
        for point in ('intent_durable', 'file_installed', 'files_installed', 'acknowledgement_written'):
            with self.subTest(point=point), tempfile.TemporaryDirectory() as folder:
                root = Path(folder); (root/'worker').mkdir()
                registry = Registry(root); registry.start_coordinator(host_boot_id='boot')
                registry.register_worker('a', 'a-session', implementation={'id': 'impl'},
                    host_boot_id='boot', process_identity={'pid': 1, 'start': 1})
                registry.set_mode('running')
                task = registry.add_task(kind='research', request_id='request', phase='P1', attempt_id='attempt')
                claim = registry.claim('a', 'a-session', task)
                files = []
                for name in ('blob', 'manifest'):
                    source = root/'worker'/name; source.write_bytes(name.encode())
                    files.append({'source': str(source), 'destination': 'storage/output/'+name,
                                  'sha256': hashlib.sha256(name.encode()).hexdigest(), 'bytes': len(name)})
                process = multiprocessing.get_context('fork').Process(target=die_while_publishing,
                    args=(folder, registry.epoch, claim, files, point))
                process.start(); process.join(10)
                self.assertEqual(process.exitcode, 73)
                fresh = Registry(root); fresh.start_coordinator(host_boot_id='new-boot')
                with self.assertRaises(PoolConflict): fresh.set_mode('running')
                with self.assertRaises(PoolConflict): fresh.revoke(task, proof='process_ended')
                broker = Broker(fresh, worker_staging={'a': root/'worker'})
                result = broker.reconcile(validate=native_validate, acknowledge=native_ack)
                self.assertEqual(result[0]['state'], 'committed')
                self.assertEqual((root/'storage/output/blob').read_bytes(), b'blob')
                self.assertEqual((root/'storage/output/manifest').read_bytes(), b'manifest')
                self.assertEqual(len(fresh.snapshot()['commit_intents']), 1)
                self.assertEqual(broker.reconcile(validate=native_validate, acknowledge=native_ack), [])

    def test_conflict_remains_durable_and_blocks_reassignment(self):
        member = self.file()
        final = self.root/member['destination']; final.parent.mkdir(parents=True); final.write_bytes(b'conflict')
        with self.assertRaises(PoolConflict): self.publish([member])
        intent = self.registry.snapshot()['commit_intents'][0]
        self.assertEqual(intent['state'], 'blocked')
        self.assertIn('Conflicting', intent['error'])
        with self.assertRaises(PoolConflict): self.registry.revoke(self.task, proof='publication_authority_revoked')
        self.assertEqual(final.read_bytes(), b'conflict')

    def test_bad_checksum_path_and_worker_root_never_publish(self):
        for update in ({'sha256': '0'*64}, {'destination': '../outside'},
                       {'destination': 'storage//catalog/records/result.json'},
                       {'source': str(self.root/'outside')}):
            with self.subTest(update=update):
                member = self.file(); member.update(update)
                with self.assertRaises((PoolConflict, FileNotFoundError)): self.publish([member])
        self.assertEqual(self.registry.snapshot()['commit_intents'], [])

    def test_sealed_tampering_is_visible_before_intent(self):
        member = self.file()
        def validate(proposal, task):
            Path(proposal['files'][0]['sealed_path']).write_bytes(b'changed!')
            return {}
        with self.assertRaises(PoolConflict):
            self.broker.publish(self.claim, [member], validate=validate, acknowledge=native_ack)
        self.assertEqual(self.registry.snapshot()['commit_intents'], [])

    def test_atomic_tree_reseals_witnesses_and_reconciles_after_rename(self):
        files = [self.file('rows', b'rows', 'artifacts/key/rows'),
                 self.file('manifest', b'{}', 'artifacts/key/manifest.json')]
        def reseal(proposal, task):
            rows, manifest = proposal['files']
            Path(manifest['sealed_path']).write_text(json.dumps({'rows': witness(rows['sealed_path'])}))
        def validate(proposal, task): return {'artifact': 'key'}
        def ack(proposal, task, installed):
            manifest = json.loads((self.root/'artifacts/key/manifest.json').read_text())
            self.assertEqual(manifest['rows'], witness(self.root/'artifacts/key/rows'))
            return {'checkpoint': {'artifact': 'key'}}
        self.broker.publish(self.claim, files, atomic_tree={'area': 'research', 'destination': 'artifacts/key'},
                            reseal=reseal, validate=validate, acknowledge=ack)
        self.assertEqual((self.root/'artifacts/key/rows').read_bytes(), b'rows')

    def test_mutation_intent_deduplicates_and_validates_outside_guard(self):
        calls = []
        def callback(op, payload, task, intent): calls.append(intent); return {'saved': True}
        first = self.broker.execute(self.claim, 'sample_access', {'horizon': 1}, callback=callback)
        second = self.broker.execute(self.claim, 'sample_access', {'horizon': 1}, callback=callback)
        self.assertEqual(first, second); self.assertEqual(len(calls), 1)

    def test_lost_reply_reuses_ack_after_checkpoint_advanced(self):
        member, calls = self.file(), []
        def ack(proposal, task, installed):
            calls.append('published')
            return {'checkpoint': {'sequence': 1}, 'saved': True}
        args = dict(validate=native_validate, acknowledge=ack, metadata={'artifact': 'original'})
        first = self.broker.publish(self.claim, [member], **args)
        Path(member['source']).unlink()  # lost reply need not recreate worker output
        self.assertEqual(self.broker.publish(self.claim, [member], **args), first)
        self.assertEqual(calls, ['published'])
        def callback(op, payload, task, intent):
            calls.append('exposed'); return {'checkpoint': {'sequence': 2}, 'saved': True}
        first = self.broker.execute(self.claim, 'sample_access', {'horizon': 1},
                expected_checkpoint={'sequence': 1}, callback=callback)
        self.assertEqual(self.broker.execute(self.claim, 'sample_access', {'horizon': 1},
                expected_checkpoint={'sequence': 1}, callback=callback), first)
        self.assertEqual(calls, ['published', 'exposed'])

    def test_source_fence_recheck_precedes_intent_and_install(self):
        member = self.file()
        def fenced(proposal, task): raise PoolConflict('Source witness changed')
        with self.assertRaisesRegex(PoolConflict, 'Source witness'):
            self.publish([member], fenced_validate=fenced)
        self.assertFalse((self.root/member['destination']).exists())
        self.assertEqual(self.registry.snapshot()['commit_intents'], [])

    def test_existing_blob_hashing_happens_outside_claim_guard(self):
        member = self.file()
        final = self.root/member['destination']; final.parent.mkdir(parents=True); final.write_bytes(b'original')
        original = hash_file
        def checked(path):
            with self.registry.guard_path.open('a+b') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(stream, fcntl.LOCK_UN)
            return original(path)
        with patch('runtime.worker_pool_broker.hash_file', side_effect=checked):
            self.publish([member])

    def test_tree_recovery_after_atomic_rename_keeps_original_witness(self):
        files = [self.file('rows', b'rows', 'artifacts/key/rows'),
                 self.file('manifest', b'{}', 'artifacts/key/manifest.json')]
        class InjectedDeath(BaseException): pass
        def die(point, detail):
            if point == 'files_installed': raise InjectedDeath()
        self.broker.crash_hook = die
        with self.assertRaises(InjectedDeath):
            self.broker.publish(self.claim, files,
                atomic_tree={'area': 'research', 'destination': 'artifacts/key'},
                validate=lambda proposal, task: {'artifact': 'key'},
                acknowledge=lambda proposal, task, installed: {'checkpoint': {'artifact': 'key'}})
        before = witness(self.root/'artifacts/key/rows')
        fresh = Registry(self.root); fresh.start_coordinator(host_boot_id='new-boot')
        broker = Broker(fresh, worker_staging={'a': self.worker})
        result = broker.reconcile(validate=lambda proposal, task: {'artifact': 'key'},
            acknowledge=lambda proposal, task, installed: {'checkpoint': {'artifact': 'key'}})
        self.assertEqual(result[0]['state'], 'committed')
        self.assertEqual(witness(self.root/'artifacts/key/rows'), before)

    def test_rpc_rejects_oversized_duplicate_and_nonfinite_control_frames(self):
        for body in (b'{"op":"renew","op":"publish_files"}', b'{"number":NaN}'):
            with self.subTest(body=body):
                one, two = socket.socketpair()
                try:
                    one.sendall(struct.pack('!I', len(body))+body)
                    with self.assertRaises(Exception): _receive(two)
                finally: one.close(); two.close()
        one, two = socket.socketpair()
        try:
            one.sendall(struct.pack('!I', MAX_FRAME_BYTES+1))
            with self.assertRaisesRegex(Exception, 'budget'): _receive(two)
        finally: one.close(); two.close()

    @unittest.skipUnless(hasattr(socket, 'SO_PEERCRED'), 'Linux peer credential enforcement')
    def test_rpc_binds_real_peer_pid_and_rejects_wrong_session(self):
        stop = threading.Event()
        server = RPCServer(self.root/'broker.sock', allowed_uids={os.geteuid()},
            peer_validator=lambda pid, uid, gid, claim: pid == os.getpid() and claim == self.claim,
            handler=lambda op, payload, claim: {'operation': op}).open()
        thread = threading.Thread(target=server.serve, args=(stop,)); thread.start()
        try:
            self.assertEqual(RPCClient(server.path, self.claim).call('job_snapshot'), {'operation': 'job_snapshot'})
            with self.assertRaises(StaleClaim): RPCClient(server.path, {**self.claim, 'session_id': 'forged'}).call('job_snapshot')
            with self.assertRaises(Exception): RPCClient(server.path, self.claim).call('arbitrary_write')
        finally:
            stop.set(); thread.join(5); server.close()

    @unittest.skipUnless(hasattr(socket, 'SO_PEERCRED'), 'Linux peer credential enforcement')
    def test_long_rpc_validation_does_not_block_heartbeat_requests(self):
        stop, entered, released = threading.Event(), threading.Event(), threading.Event()
        def handler(op, payload, claim):
            if op == 'checkpoint': entered.set(); released.wait(5)
            return {'operation': op}
        server = RPCServer(self.root/'broker.sock', allowed_uids={os.geteuid()},
            peer_validator=lambda pid, uid, gid, claim: pid == os.getpid() and claim == self.claim,
            handler=handler).open()
        thread = threading.Thread(target=server.serve, args=(stop,)); thread.start()
        publisher = threading.Thread(target=lambda: RPCClient(server.path, self.claim).call('checkpoint'))
        try:
            publisher.start(); self.assertTrue(entered.wait(5))
            self.assertEqual(RPCClient(server.path, self.claim, timeout=1).call('renew'), {'operation': 'renew'})
        finally:
            released.set(); publisher.join(5); stop.set(); thread.join(5); server.close()


if __name__ == '__main__': unittest.main()
