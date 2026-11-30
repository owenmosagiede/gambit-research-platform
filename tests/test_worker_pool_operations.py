"""Pool ownership is part of backup/release consistency, including recovery."""
from contextlib import closing
import fcntl
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import test_cloud_backup as backup_fixture
import test_release_workflow as release_fixture
from runtime.worker_pool_registry import Registry, StaleClaim

from worker_pool_state import quiescent
import worker_pool_state as maintenance_contract


def pool(root):
    registry = Registry(root)
    registry.start_coordinator(host_boot_id='isolated-boot', session_id='isolated-coordinator',
                               process_identity={'pid': 123, 'start': 'isolated'})
    registry.register_worker('worker', 'session', implementation={'fixture': True},
        host_boot_id='isolated-boot', process_identity={'pid': 124, 'start': 'isolated'})
    task = registry.add_task(kind='preparation', artifact_key='isolated-target', attempt_id='attempt')
    registry.set_mode('running')
    claim = registry.claim('worker', 'session', task)
    return registry, task, claim


class PoolBackupTests(unittest.TestCase):
    setUp = backup_fixture.CloudBackupTests.setUp

    def test_maintenance_contract_is_bound_to_reviewed_runtime_schema(self):
        from runtime.worker_pool_registry import SCHEMA_SHA256, SCHEMA_LAYOUT_SHA256
        self.assertEqual(maintenance_contract.SCHEMA_SHA256, SCHEMA_SHA256)
        self.assertEqual(maintenance_contract.SCHEMA_LAYOUT_SHA256, SCHEMA_LAYOUT_SHA256)

    def test_both_shelf_generations_are_explicit_backup_sources(self):
        old = self.base / 'shared-inputs'
        new = self.base / 'shared-inputs-pool-v2'
        private = self.base / 'worker-pool-private'
        old.mkdir(); new.mkdir(); private.mkdir()
        self.assertEqual(backup_fixture.backup.additional_research_sources(self.base),
                         {'shared_inputs': old, 'worker_pool_inputs': new, 'worker_pool_staging': private})
        new.rmdir()
        new.symlink_to(old, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, 'Unsafe shared-input'):
            backup_fixture.backup.additional_research_sources(self.base)

    def test_active_claim_refuses_backup_even_if_service_manager_reports_stopped(self):
        registry, task, claim = pool(self.root)
        registry.set_mode('draining')
        services = backup_fixture.FakeServices()
        with self.assertRaisesRegex(RuntimeError, 'ownership requires reconciliation'):
            backup_fixture.backup.stage(self.sources, self.output, services)
        self.assertFalse((self.output / 'backup-manifest.json').exists())
        self.assertEqual(registry.task(task)['state'], 'running')
        self.assertTrue(all(s == 'active' for s in services.states.values()))

    def test_drained_registry_backup_restores_then_fences_original_claim(self):
        registry, task, claim = pool(self.root)
        registry.release(claim, completed=True)
        registry.set_mode('paused')
        backup_fixture.backup.stage(self.sources, self.output, backup_fixture.FakeServices())
        report = backup_fixture.backup.verify(self.output)
        self.assertIn('research_platform/storage/catalog/operations/worker_pool.sqlite3', report['sqlite_checked'])
        restored = Registry(self.output / 'research_platform')
        previous_epoch = restored.snapshot()['epoch']
        restored.start_coordinator(host_boot_id='restored-boot', session_id='restored-coordinator',
                                   process_identity={'pid': 999, 'start': 'restored'})
        self.assertGreater(restored.snapshot()['epoch'], previous_epoch)
        self.assertEqual(restored.snapshot()['mode'], 'paused')
        self.assertEqual(restored.task(task)['state'], 'completed')
        with self.assertRaises(StaleClaim):
            restored.verify(claim)

    def test_publication_fence_is_held_through_snapshot(self):
        registry, task, claim = pool(self.root)
        registry.release(claim, completed=True)
        registry.set_mode('paused')
        with quiescent(self.root):
            with registry.guard_path.open('rb') as handle:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_lost_claim_table_cannot_be_accepted_as_a_drained_registry(self):
        registry, task, claim = pool(self.root)
        registry.release(claim, completed=True)
        registry.set_mode('paused')
        with closing(sqlite3.connect(registry.path)) as database:
            database.execute('DROP TABLE claims')
            database.commit()
        with self.assertRaisesRegex(RuntimeError, 'tables/indexes/constraints'):
            backup_fixture.backup.stage(self.sources, self.output, backup_fixture.FakeServices())
        with closing(sqlite3.connect(registry.path)) as database:
            self.assertIsNone(database.execute("SELECT name FROM sqlite_master WHERE name='claims'").fetchone())
        self.assertFalse((self.output / 'backup-manifest.json').exists())


class PoolReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.machine = release_fixture.FakeMachine(Path(self.temp.name))
        (self.machine.root / 'src').mkdir()
        (self.machine.root / 'src/example.py').write_bytes(b'old\n')
        self.files = {'src/example.py': b'new\n',
            'tools/run_research_worker.py': b'GAMBIT_WORKER_POOL_ENABLED\n',
            'src/services/worker_pool_config.py': b'require_legacy_ownership\n',
            'src/runtime/worker_pool_registry.py': b'SCHEMA_VERSION = 1\n',
            'src/services/worker_pool.py': b'worker_pool_registry\n'}
        for name, data in self.files.items():
            if name == 'src/example.py':
                continue
            path = self.machine.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.manifest = release_fixture.artifact(self.files)

    def apply(self):
        server = release_fixture.server
        proposal = server.plan(self.machine.root, self.manifest, self.files)
        return server.apply(self.machine, self.manifest, self.files, proposal['plan_sha256'])

    def test_drained_pool_allows_release_and_rollback_preserving_registry(self):
        registry, task, claim = pool(self.machine.root)
        registry.release(claim, completed=True)
        registry.set_mode('paused')
        before = registry.snapshot()
        receipt = self.apply()
        self.assertEqual(receipt['status'], 'succeeded')
        self.assertEqual(registry.snapshot(), before)
        release_fixture.server.rollback(self.machine, receipt['release_id'])
        self.assertEqual((self.machine.root / 'src/example.py').read_bytes(), b'old\n')
        self.assertEqual(registry.snapshot(), before)

    def test_uncertain_claim_blocks_source_replacement(self):
        registry, task, claim = pool(self.machine.root)
        registry.set_mode('draining')
        with self.assertRaisesRegex(RuntimeError, 'ownership requires reconciliation'):
            self.apply()
        self.assertEqual((self.machine.root / 'src/example.py').read_bytes(), b'old\n')
        self.assertEqual(registry.task(task)['state'], 'running')

    def test_unfinished_pool_blocks_downgrade_to_legacy_executor(self):
        registry, task, claim = pool(self.machine.root)
        registry.release(claim)
        registry.set_mode('paused')
        downgraded = dict(self.files, **{'tools/run_research_worker.py': b'legacy_executor\n'})
        proposal = release_fixture.server.plan(self.machine.root,
            release_fixture.artifact(downgraded), downgraded)
        self.assertTrue(any('compatible executor' in row['reason'] for row in proposal['blockers']))
        self.assertEqual((self.machine.root / 'src/example.py').read_bytes(), b'old\n')


if __name__ == '__main__':
    unittest.main()
