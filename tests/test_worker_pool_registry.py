"""Operational ownership tests use isolated stores and no statistical kernels."""
import multiprocessing
from contextlib import closing
from pathlib import Path
import tempfile
import threading
import unittest
import sqlite3

from runtime.worker_pool_registry import Registry, PoolConflict, StaleClaim, assert_quiescent


def competing_claim(root, epoch, worker, barrier, queue):
    registry = Registry(root)
    registry.epoch = epoch  # these processes simulate trusted coordinator handlers
    barrier.wait()
    queue.put(registry.claim(worker, worker+'-session'))


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = 100.
        self.registry = Registry(self.tmp.name, clock=lambda: self.now)
        self.registry.start_coordinator(host_boot_id='boot', session_id='coordinator')
        self.registry.set_mode('running')
        for worker in ('a', 'b', 'c', 'd'):
            self.registry.register_worker(worker, worker+'-session', implementation={'id': 'impl'},
                                          host_boot_id='boot', process_identity={'pid': worker, 'start': 1})

    def research(self, request='request', phase='P1', attempt='attempt', **kw):
        return self.registry.add_task(kind='research', request_id=request, phase=phase,
                                      attempt_id=attempt, **kw)

    def test_cross_process_same_key_has_one_owner(self):
        # Real processes, separate connections, one current claim.
        task = self.research()
        context = multiprocessing.get_context('fork')
        barrier, queue = context.Barrier(4), context.Queue()
        processes = [context.Process(target=competing_claim,
                     args=(self.tmp.name, self.registry.epoch, worker, barrier, queue))
                     for worker in ('a', 'b', 'c', 'd')]
        for process in processes: process.start()
        values = [queue.get(timeout=10) for _ in processes]
        for process in processes:
            process.join(10)
            self.assertEqual(process.exitcode, 0)
        winners = [value for value in values if value]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0]['task_id'], task)

    def test_distinct_jobs_concurrent_but_one_heavy_task_per_worker(self):
        one, two = self.research('one'), self.research('two')
        a = self.registry.claim('a', 'a-session', one)
        b = self.registry.claim('b', 'b-session', two)
        self.assertNotEqual(a['token'], b['token'])
        self.assertIsNone(self.registry.claim('a', 'a-session'))
        with self.assertRaises(PoolConflict): self.research('one', attempt='new-attempt')

    def test_artifact_key_exclusive_across_attempts_and_bundles(self):
        bundle = self.registry.add_bundle({'pair': 'AUDUSD'})
        task = self.registry.add_task(kind='preparation', artifact_key='artifact', attempt_id='one', bundle_id=bundle)
        with self.assertRaises(PoolConflict):
            self.registry.add_task(kind='preparation', artifact_key='artifact', attempt_id='two')
        self.assertTrue(self.registry.claim('a', 'a-session', task))
        self.assertIsNone(self.registry.claim('b', 'b-session', task))

    def test_renewal_keeps_token_expiry_requires_explicit_revocation(self):
        task = self.research()
        claim = self.registry.claim('a', 'a-session', task)
        self.now += 30
        renewed = self.registry.renew(claim)
        self.assertEqual(claim['token'], renewed['token'])
        self.now += 61
        self.assertEqual(self.registry.expire(), [task])
        self.assertIsNone(self.registry.claim('b', 'b-session', task))
        with self.assertRaises(StaleClaim): self.registry.renew(claim)
        self.registry.revoke(task, proof='publication_authority_revoked')
        other = self.registry.claim('b', 'b-session', task)
        self.assertGreater(other['token'], claim['token'])
        with self.assertRaises(StaleClaim): self.registry.verify(claim)

    def test_restart_fences_old_coordinator_and_pauses_recovery(self):
        task = self.research()
        claim = self.registry.claim('a', 'a-session', task)
        fresh = Registry(self.tmp.name, clock=lambda: self.now)
        fresh.start_coordinator(host_boot_id='new-boot')
        self.assertEqual(fresh.snapshot()['mode'], 'paused')
        with self.assertRaises(StaleClaim): self.registry.verify(claim)
        self.assertEqual(fresh.task(task)['state'], 'suspect')
        fresh.revoke(task, proof='publication_authority_revoked')
        self.assertTrue(fresh.drained())

    def test_wait_releases_capacity_and_does_not_block_unrelated(self):
        artifact = self.registry.add_task(kind='preparation', artifact_key='key', attempt_id='build')
        request, other = self.research(), self.research('other')
        claim = self.registry.claim('a', 'a-session', request)
        self.registry.release(claim, waiting_for=[artifact], checkpoint={'P1': 'saved'})
        self.assertEqual(self.registry.task(request)['state'], 'waiting')
        self.assertEqual(self.registry.claim('a', 'a-session', other)['task_id'], other)
        producer = self.registry.claim('b', 'b-session', artifact)
        self.registry.release(producer, completed=True)
        self.assertEqual(self.registry.task(request)['state'], 'ready')
        self.assertEqual(self.registry.task(request)['checkpoint'], {'P1': 'saved'})

    def test_cancel_pauses_drain_and_checkpoint_compare(self):
        task = self.research()
        claim = self.registry.claim('a', 'a-session', task)
        with self.registry.guard() as guard: guard.checkpoint(task, {'branch': 1})
        with self.assertRaises(PoolConflict): self.registry.verify(claim, None)
        self.registry.set_mode('draining')
        self.assertFalse(self.registry.drained())
        self.assertIsNone(self.registry.claim('b', 'b-session'))
        self.registry.cancel(task)
        with self.assertRaises(StaleClaim): self.registry.verify(claim)
        with self.assertRaises(PoolConflict): assert_quiescent(self.tmp.name)
        self.registry.revoke(task, proof='process_ended', requeue=False,
                             evidence={'process_identity': {'pid': 1, 'start': 'fixture'}, 'exitcode': 0})
        self.assertTrue(assert_quiescent(self.tmp.name)['quiescent'])

    def test_cycle_rejected_and_failure_does_not_change_claim(self):
        one = self.research('one')
        two = self.research('two', dependencies=[one])
        claim = self.registry.claim('a', 'a-session', one)
        with self.assertRaises(PoolConflict): self.registry.release(claim, waiting_for=[two])
        self.registry.verify(claim)

    def test_oldest_p2_not_starved_by_affinity_forever(self):
        bundle = self.registry.add_bundle({'pair': 'AUDUSD'})
        oldest = self.research('old', phase='P2')
        for n in range(9): self.research('new'+str(n), bundle_id=bundle)
        for _ in range(8):
            claim = self.registry.claim('a', 'a-session', preferred_bundle=bundle)
            self.assertNotEqual(claim['task_id'], oldest)
            self.registry.release(claim, completed=True)
        self.assertEqual(self.registry.claim('a', 'a-session', preferred_bundle=bundle)['task_id'], oldest)

    def test_existing_registry_schema_loss_or_tampering_is_not_repaired(self):
        for change in ('DROP TABLE claims', 'CREATE TABLE unreviewed(extra TEXT)',
                       "UPDATE metadata SET value='\"wrong\"' WHERE key='schema_sha256'",
                       "PRAGMA user_version=0"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as folder:
                registry = Registry(folder)
                with closing(sqlite3.connect(registry.path)) as db:
                    db.execute(change); db.commit()
                with self.assertRaises(PoolConflict): Registry(folder)
                with closing(sqlite3.connect(registry.path)) as db:
                    if change == 'DROP TABLE claims':
                        self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='claims'").fetchone())

    def test_changed_constraint_with_matching_metadata_hash_fails(self):
        with closing(sqlite3.connect(self.registry.path)) as db:
            db.execute('PRAGMA writable_schema=ON')
            db.execute("UPDATE sqlite_master SET sql=replace(sql,'CHECK(token>0)','CHECK(token>=0)') WHERE name='claims'")
            db.execute('PRAGMA writable_schema=OFF')
            db.commit()
        with self.assertRaises(PoolConflict): Registry(self.tmp.name)

    def test_reboot_monotonic_reset_keeps_old_p2_ready_before_new_p1(self):
        self.now = 900000.
        old = self.research('old', phase='P2')
        fresh = Registry(self.tmp.name, clock=lambda: 1.)
        fresh.start_coordinator(host_boot_id='new-boot')
        fresh.register_worker('new', 'new-session', implementation={'id': 'impl'},
            host_boot_id='new-boot', process_identity={'pid': 2, 'start': 1})
        fresh.add_task(kind='research', request_id='new', phase='P1', attempt_id='attempt')
        fresh.set_mode('running')
        self.assertEqual(fresh.claim('new', 'new-session')['task_id'], old)

    def test_failure_retains_checkpoint_and_needs_explicit_attempt_retry(self):
        task = self.research(checkpoint={'branch': 'committed'})
        claim = self.registry.claim('a', 'a-session', task)
        self.registry.fail(claim, {'code': 'IO_ERROR', 'message': 'Disk write failed'})
        self.assertEqual(self.registry.task(task)['state'], 'failed')
        self.assertEqual(self.registry.task(task)['checkpoint'], {'branch': 'committed'})
        self.assertIsNone(self.registry.claim('b', 'b-session', task))
        self.registry.retry(task, attempt_id='explicit-native-new-attempt')
        second = self.registry.claim('b', 'b-session', task)
        self.assertGreater(second['token'], claim['token'])
        self.assertEqual(second['attempt_id'], 'explicit-native-new-attempt')


if __name__ == '__main__': unittest.main()
