"""Native metadata parity, reuse, acceptance races and publication coordination."""
from copy import deepcopy
import json
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from research import inputs
from research.contracts import ResearchBlocked, canonical
from research.store import lock
from runtime.research_jobs import ResearchJobs
from runtime.intake_routing import publication_snapshot, recheck
import test_research_inputs as input_fixture


class IntakeRoutingTests(unittest.TestCase):
    def setUp(self):
        self.fixture = input_fixture.ResearchInputsTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.root = self.fixture.root
        (self.root / 'config/research_execution.json').write_text(json.dumps(self.fixture.profile))
        with patch('data.fx_feature_store._price_snapshot', side_effect=self.fixture.price):
            inputs.prepare_phase(self.root, self.fixture.plan(), 'P1')
        self.jobs = ResearchJobs(self.root)
        self.addCleanup(self.jobs.close)

    def request(self):
        return dict(deepcopy(self.fixture.intent), request_id=str(uuid4()))

    def submit(self, value):
        # The short isolated fixture intentionally starts after the installed
        # historical policy. No production approval or policy file is changed.
        with patch('research.contracts.profile_blockers', return_value=[]):
            return self.jobs.submit(value)

    def test_same_native_plan_with_full_resolution_outside_writer(self):
        from runtime import experiment_identity
        expected = self.fixture.plan()
        original = experiment_identity.freeze
        observed = []
        def freeze(*args, **kwargs):
            with lock(self.root, 'research-writer', nonblocking=True) as free:
                observed.append(free)
                self.assertTrue(free, 'Native metadata resolution held the research writer')
            return original(*args, **kwargs)
        value = self.request()
        with patch('runtime.experiment_identity.freeze', side_effect=freeze):
            _, created = self.submit(value)
        self.assertTrue(created)
        self.assertEqual(observed, [True])
        self.assertEqual(self.jobs._submission(value['request_id'])['frozen_plan'], expected)

    def test_other_recipes_reuse_routing_without_reopening_unrelated_manifests(self):
        folder = self.root / 'storage/catalog/feature_store'
        unrelated = set()
        for i in range(16):
            path = folder / ('MATERIALIZATION_unselected_' + str(i)) / 'manifest.json'
            path.parent.mkdir()
            path.write_bytes(canonical({'definition': {'id': 'UNSELECTED_' + str(i)}}))
            unrelated.add(path.resolve())
        original = inputs.stable_read
        reads = []
        def read(path, *args, **kwargs):
            if Path(path) in unrelated:
                reads.append(Path(path))
            return original(path, *args, **kwargs)
        with patch('research.inputs.stable_read', side_effect=read):
            first = self.request()
            self.submit(first)
            self.assertEqual(set(reads), unrelated)
            reads.clear()
            second = self.request()
            job, created = self.submit(second)
        self.assertEqual(reads, [])
        self.assertFalse(created)
        self.assertEqual(job['submission_receipt']['canonical_request_id'], first['request_id'])
        self.assertEqual(self.jobs._submission(first['request_id'])['frozen_plan'], self.fixture.plan())

    def test_changed_selected_metadata_blocks_before_reservation_and_same_id_can_retry(self):
        value = self.request()
        path = self.root / 'config/fx_retrospective_completion.json'
        before = path.read_bytes()
        info = path.stat()
        def changed(read_set):
            path.write_bytes(before.replace(b'2024-05-02', b'2024-05-03'))
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
            recheck(read_set)
        try:
            with patch('runtime.intake_routing.recheck', side_effect=changed):
                with self.assertRaises(ResearchBlocked) as raised:
                    self.submit(value)
            self.assertEqual(raised.exception.blockers[0]['code'], 'INPUT_METADATA_CHANGED')
            self.assertFalse(self.jobs._submission_path(value['request_id']).exists())
        finally:
            path.write_bytes(before)
        _, created = self.submit(value)
        self.assertTrue(created)

    def test_existing_request_receipt_does_not_require_a_new_metadata_preflight(self):
        value = self.request()
        first, created = self.submit(value)
        self.assertTrue(created)
        with patch('runtime.intake_routing.IntakeRouting.prepare', side_effect=AssertionError('Re-resolved original request')):
            second, created = self.submit(value)
        self.assertFalse(created)
        self.assertEqual(first['submission_receipt'], second['submission_receipt'])


class PublicationSnapshotTests(unittest.TestCase):
    def test_feature_publisher_waits_for_snapshot_and_then_proceeds(self):
        from tempfile import TemporaryDirectory
        from data.feature_store import FeatureStore
        with TemporaryDirectory() as folder:
            ready = threading.Event()
            published = threading.Event()
            def publisher():
                ready.set()
                with FeatureStore(folder).writer():
                    published.set()
            with publication_snapshot(folder):
                thread = threading.Thread(target=publisher)
                thread.start()
                self.assertTrue(ready.wait(2))
                self.assertFalse(published.wait(.05))
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertTrue(published.is_set())


if __name__ == '__main__':
    unittest.main()
