"""Publisher maintenance participates in consistent copies and release rollback."""
import fcntl
import importlib.util
from pathlib import Path
import tempfile
from unittest import TestCase

import test_cloud_backup as backup_fixture
from test_release_workflow import FakeMachine, artifact, server

backup = backup_fixture.backup
FakeServices = backup_fixture.FakeServices


class SharedBackupTests(TestCase):
    setUp = backup_fixture.CloudBackupTests.setUp
    def prepare_shared(self):
        shared = self.root.parent / 'shared-inputs'
        (shared / 'state').mkdir(parents=True)
        (shared / 'state/publisher.lock').touch()
        (shared / 'manifest.json').write_text('{"prepared":"immutable"}')
        self.sources['shared_inputs'] = shared
        services = FakeServices()
        services.states[backup.PREPARER_UNIT] = 'active'
        return shared, services

    def test_publisher_drained_and_shared_inputs_copied(self):
        shared, services = self.prepare_shared()
        backup.stage(self.sources, self.output, services)
        self.assertEqual(services.events[0], ('stop', backup.PREPARER_UNIT))
        self.assertEqual(services.events[-1], ('start', backup.PREPARER_UNIT))
        self.assertEqual((self.output / 'shared_inputs/manifest.json').read_bytes(), (shared / 'manifest.json').read_bytes())
        backup.verify(self.output)

    def test_unmanaged_publisher_owner_refuses_consistent_copy(self):
        shared, services = self.prepare_shared()
        with (shared / 'state/publisher.lock').open('rb') as descriptor:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(RuntimeError, 'publisher still owns'):
                backup.stage(self.sources, self.output, services)
        self.assertFalse((self.output / 'backup-manifest.json').exists())
        self.assertTrue(all(s == 'active' for s in services.states.values()))


class SharedReleaseTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.machine = FakeMachine(self.base)
        (self.machine.root / 'src').mkdir()
        (self.machine.root / 'src/example.py').write_bytes(b'old\n')
        self.shared = self.base / 'shared-inputs'
        (self.shared / 'state').mkdir(parents=True)
        (self.shared / 'state/publisher.lock').touch()
        self.unit = 'gambit-input-preparer.service'
        self.machine.states[self.unit] = 'active'
        self.files = {'src/example.py': b'new\n'}
        self.manifest = artifact(self.files)

    def apply(self):
        plan = server.plan(self.machine.root, self.manifest, self.files)
        return server.apply(self.machine, self.manifest, self.files, plan['plan_sha256'])

    def test_publisher_drains_before_code_and_recovers_after_rollback(self):
        receipt = self.apply()
        self.assertEqual(receipt['status'], 'succeeded')
        self.assertEqual(self.machine.events[0], ('stop', self.unit))
        self.assertEqual(self.machine.events[-1], ('start', self.unit))
        self.assertEqual((self.machine.root / 'src/example.py').read_bytes(), b'new\n')
        server.rollback(self.machine, receipt['release_id'])
        self.assertEqual((self.machine.root / 'src/example.py').read_bytes(), b'old\n')
        self.assertEqual(self.machine.states[self.unit], 'active')

    def test_publisher_lock_contention_never_changes_source(self):
        with (self.shared / 'state/publisher.lock').open('rb') as descriptor:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(RuntimeError, 'publisher.lock'):
                self.apply()
        self.assertEqual((self.machine.root / 'src/example.py').read_bytes(), b'old\n')
        self.assertEqual(self.machine.states[self.unit], 'active')

    def test_inactive_publisher_is_not_started_by_release(self):
        self.machine.states[self.unit] = 'inactive'
        self.apply()
        self.assertEqual(self.machine.states[self.unit], 'inactive')

    def test_backup_owned_apply_never_stops_or_restarts_publisher(self):
        with (self.machine.backup / 'backup.lock').open('a+b') as descriptor:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(RuntimeError, 'backup.lock'):
                self.apply()
        self.assertEqual(self.machine.events, [])
        self.assertEqual(self.machine.states[self.unit], 'active')
        self.assertEqual((self.machine.root / 'src/example.py').read_bytes(), b'old\n')

    def test_backup_owned_rollback_never_stops_or_restarts_publisher(self):
        receipt = self.apply()
        self.machine.events.clear()
        with (self.machine.backup / 'backup.lock').open('a+b') as descriptor:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(RuntimeError, 'backup.lock'):
                server.rollback(self.machine, receipt['release_id'])
        self.assertEqual(self.machine.events, [])
        self.assertEqual(self.machine.states[self.unit], 'active')
        self.assertEqual((self.machine.root / 'src/example.py').read_bytes(), b'new\n')

    def test_maintenance_locks_remain_owned_through_publisher_restart(self):
        start = self.machine.start
        restarts = []
        def guarded_start(unit):
            if unit == self.unit:
                for path in (self.machine.state / 'control.lock', self.machine.backup / 'backup.lock'):
                    with path.open('a+b') as descriptor:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                restarts.append(unit)
            start(unit)
        self.machine.start = guarded_start
        receipt = self.apply()
        server.rollback(self.machine, receipt['release_id'])
        self.assertEqual(restarts, [self.unit, self.unit])
