"""Selected native chains retain global fail-closed routing checks in one pass."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from research.contracts import ResearchError
from research.store import read_json
from runtime.event_history import EventHistory
from runtime.research_jobs import ResearchJobs
from test_research_runtime import Adapter, intent, profile


class BatchHistoryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve(); (self.root/'config').mkdir()
        (self.root/'config/research_execution.json').write_text(json.dumps(profile()))
        environment = patch.dict('os.environ', GAMBIT_SHARED_INPUTS_DIR=''); environment.start(); self.addCleanup(environment.stop)
        self.jobs = ResearchJobs(self.root, adapter=Adapter()); self.addCleanup(self.jobs.close)
        self.ids = []
        for n in range(14):
            request = intent(mode='TS'); request['feature']['id'] = 'FEATURE_RECIPE_'+format(n, '064x')
            self.jobs.submit(request); self.ids.append(request['request_id'])
        self.directory = self.root/'storage/catalog/attempts'
        self.paths = sorted(self.directory.glob('*/events/RESEVENT_*.json'))
        self.reader = EventHistory(self.directory)

    def test_warm_batch_reads_only_selected_chains_and_matches_full_native_heads(self):
        selected = self.ids[:2]
        expected = self.jobs._event_snapshot()
        with patch('runtime.event_history.read_json', wraps=read_json) as read:
            cold = self.reader.snapshot_many(selected)
            self.assertEqual(read.call_count, len(self.paths))
            self.assertEqual(set(cold), set(selected))
            read.reset_mock()
            warm = self.reader.snapshot_many(selected)
        self.assertEqual(warm, cold)
        self.assertEqual(read.call_count, sum(len(expected[rid]) for rid in selected))
        for rid in selected:
            self.assertEqual(self.jobs._read_job(rid, warm), self.jobs._read_job(rid, expected))
        self.assertEqual(self.reader.snapshot(selected[0]), {selected[0]: warm[selected[0]]})

    def test_unselected_malformed_append_falls_back_without_partial_authority(self):
        selected = self.ids[:2]; self.reader.snapshot_many(selected)
        directory = self.directory/'new-unselected/events'; directory.mkdir(parents=True)
        (directory/('RESEVENT_'+'a'*64+'.json')).write_bytes(b'{broken')
        self.assertIsNone(self.reader.snapshot_many(selected))
        self.assertEqual(self.reader.routes, {})
        with self.assertRaisesRegex(ResearchError, 'Unreadable execution event'):
            self.jobs._read_job(selected[0], self.jobs._event_snapshot())

    def test_same_size_unselected_edit_with_restored_mtime_is_not_cached(self):
        selected = self.ids[:2]; self.reader.snapshot_many(selected)
        path = next(path for path in self.paths if read_json(path)['request_id'] == self.ids[-1])
        old = path.read_bytes(); info = path.stat()
        path.write_bytes(b'!'+old[1:]); os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(path.stat().st_size, len(old))
        self.assertIsNone(self.reader.snapshot_many(selected))
        self.assertEqual(self.reader.routes, {})
        with self.assertRaisesRegex(ResearchError, 'Unreadable execution event'):
            self.jobs._read_job(selected[0], self.jobs._event_snapshot())

    def test_symlinked_event_or_attempt_clears_derived_routes_for_native_fallback(self):
        selected = self.ids[:2]; self.reader.snapshot_many(selected)
        path = next(path for path in self.paths if read_json(path)['request_id'] == self.ids[-1])
        retained = path.with_suffix('.retained'); path.rename(retained); path.symlink_to(retained)
        self.assertIsNone(self.reader.snapshot_many(selected)); self.assertEqual(self.reader.routes, {})
        # The unchanged native reader remains the sole fallback authority. Its
        # selected heads must still match for this exact otherwise valid file.
        full = self.jobs._event_snapshot()
        self.assertEqual(self.jobs._read_job(selected[0], full)['status'], 'queued')
        path.unlink(); retained.rename(path)
        self.reader.snapshot_many(selected)
        alias = self.directory/'alias-attempt'; alias.symlink_to(path.parent.parent, target_is_directory=True)
        self.assertIsNone(self.reader.snapshot_many(selected)); self.assertEqual(self.reader.routes, {})

    def test_selected_deletion_and_changed_owner_are_reflected_exactly(self):
        selected = self.ids[:2]; self.reader.snapshot_many(selected)
        path = next(path for path in self.paths if read_json(path)['request_id'] == selected[0])
        old = path.read_bytes(); value = json.loads(old)
        value['request_id'] = self.ids[-1]
        path.write_text(json.dumps(value))
        changed = self.reader.snapshot_many(selected)
        self.assertEqual(changed[selected[0]], [])
        self.assertEqual(self.jobs._read_job(selected[0], changed),
                         self.jobs._read_job(selected[0], self.jobs._event_snapshot()))
        path.write_bytes(old); self.reader.snapshot_many(selected); path.unlink()
        removed = self.reader.snapshot_many(selected)
        self.assertEqual(removed[selected[0]], [])
        self.assertEqual(self.jobs._read_job(selected[0], removed), None)

    def test_capacity_overflow_and_invalid_request_sets_never_truncate(self):
        self.reader.snapshot_many(self.ids[:2]); self.reader.max_entries = 1
        self.assertIsNone(self.reader.snapshot_many(self.ids[:2])); self.assertEqual(self.reader.routes, {})
        for value in ([], self.ids[0], ['invalid'], [str(uuid4())]*4097):
            with self.subTest(value_type=type(value).__name__), self.assertRaises((ValueError, ResearchError)):
                self.reader.snapshot_many(value)


if __name__ == '__main__': unittest.main()
