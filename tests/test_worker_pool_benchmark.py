"""A benchmark roster must contain distinct native hypotheses, not UUID aliases."""
import json
from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import sys
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import worker_pool_fixture
import benchmark_worker_pool
from runtime.research_jobs import ResearchJobs
from data.transformations.engine import _parameters
from data.transformations.registry import Registry


class PoolBenchmarkFixtureTests(unittest.TestCase):
    def test_lineage_is_explicit_for_fixture_and_every_case_environment(self):
        with TemporaryDirectory(prefix='gambit-worker-pool-benchmark-') as folder:
            root = Path(folder).resolve(); observed = []
            def generation(destination, *, jobs):
                observed.append(os.environ['GAMBIT_FX_LINEAGE_STORAGE'])
                return {'requests': jobs, 'fixture_sha256': 'a' * 64}
            for mode in ('loose', 'packed_v1'):
                with patch.dict(os.environ, {'GAMBIT_FX_LINEAGE_STORAGE': 'caller-value'}), \
                        patch.object(worker_pool_fixture, 'generate', side_effect=generation):
                    summary = benchmark_worker_pool._generate_fixture(root/'template', jobs=20, lineage=mode)
                    self.assertEqual(os.environ['GAMBIT_FX_LINEAGE_STORAGE'], 'caller-value')
                self.assertEqual(summary['lineage_storage_mode'], mode)
                environment = benchmark_worker_pool._case_environment(root, lineage=mode,
                    environment={'PATH': '/bin', 'GAMBIT_FX_LINEAGE_STORAGE': 'caller-value'})
                self.assertEqual(environment['GAMBIT_FX_LINEAGE_STORAGE'], mode)
            self.assertEqual(observed, ['loose', 'packed_v1'])
        self.assertEqual(benchmark_worker_pool._arguments(['--output', 'report.json']).lineage, 'packed_v1')

    def test_invalid_lineage_is_rejected_before_fixture_or_case_setup(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as rejected:
            benchmark_worker_pool._arguments(['--output', 'report.json', '--lineage', 'unknown'])
        self.assertEqual(rejected.exception.code, 2)
        with patch.object(worker_pool_fixture, 'generate') as generated:
            with self.assertRaises(ValueError):
                benchmark_worker_pool._generate_fixture(Path('/unused'), jobs=20, lineage='unknown')
            generated.assert_not_called()
        with self.assertRaises(ValueError):
            benchmark_worker_pool._case_environment(Path('/unused'), lineage='unknown')

    def assert_approved_roster(self, root, count):
        bundle = json.loads((root / 'worker-pool-fixture.json').read_bytes())
        self.assertEqual(len(bundle['recipes']), count)
        self.assertEqual(len({row['recipe']['id'] for row in bundle['recipes']}), count)
        self.assertEqual(len({row['feature']['id'] for row in bundle['recipes']}), count)
        registry = Registry(root)
        for row in bundle['recipes']:
            step = row['recipe']['body']['steps'][-1]
            entry = registry.resolve(step['operator'])
            self.assertEqual(entry['body']['execution_contract']['certification']['status'], 'approved')
            parameters = _parameters(step, entry)
            self.assertIn(parameters, registry.enumerate_grid(entry, 'daily', step['grid_policy'], max_combinations=10000))
        first = bundle['recipes'][:4]
        self.assertEqual([row['recipe']['body']['steps'][-1]['operator']['id'] for row in first], ['TR_BASE_change_diff'] * 4)
        self.assertEqual([row['recipe']['body']['steps'][-1]['parameters'][0]['value']['value'] for row in first], ['1', '5', '21', '63'])
        return bundle

    def assert_distinct_submissions(self, root, bundle):
        worker_pool_fixture.bind(root)
        with worker_pool_fixture.context(root):
            jobs = ResearchJobs(root)
            try:
                for row in bundle['recipes']:
                    request = dict(row['intent'], request_id=str(uuid4()))
                    result, created = jobs.submit(request)
                    self.assertTrue(created)
                    self.assertEqual(result['submission_receipt']['canonical_request_id'], request['request_id'])
                self.assertEqual(len(list((root / 'storage/catalog/submissions').glob('*.json'))), len(bundle['recipes']))
            finally:
                jobs.close()

    def test_default_twenty_requests_use_approved_grids_and_distinct_native_submissions(self):
        with TemporaryDirectory(prefix='gambit-worker-pool-benchmark-') as folder:
            root = Path(folder).resolve() / 'template'
            summary = worker_pool_fixture.generate(root)
            self.assertEqual(summary['requests'], 20)
            bundle = self.assert_approved_roster(root, 20)
            self.assertGreater(len({row['recipe']['body']['steps'][-1]['operator']['id'] for row in bundle['recipes']}), 3)
            self.assert_distinct_submissions(root, bundle)

    def test_maximum_forty_requests_preserve_original_prefix_and_submit_distinctly(self):
        with TemporaryDirectory(prefix='gambit-worker-pool-benchmark-') as folder:
            base = Path(folder).resolve(); original = base / 'original'; expanded = base / 'expanded'
            worker_pool_fixture.generate(original, jobs=4)
            first = json.loads((original / 'worker-pool-fixture.json').read_bytes())['recipes']
            summary = worker_pool_fixture.generate(expanded, jobs=40)
            self.assertEqual(summary['requests'], 40)
            bundle = self.assert_approved_roster(expanded, 40)
            self.assertEqual(bundle['recipes'][:4], first)
            self.assert_distinct_submissions(expanded, bundle)

    def test_distinct_recipes_freeze_distinct_native_requests(self):
        with TemporaryDirectory(prefix='gambit-worker-pool-benchmark-') as folder:
            root = Path(folder).resolve() / 'template'
            summary = worker_pool_fixture.generate(root, jobs=4)
            boundary = worker_pool_fixture.bind(root)
            bundle = json.loads((root / 'worker-pool-fixture.json').read_bytes())
            self.assertEqual(summary['requests'], 4)
            self.assertEqual(len({row['recipe']['id'] for row in bundle['recipes']}), 4)
            self.assertEqual(boundary['factory'], 'context')
            with worker_pool_fixture.context(root):
                jobs = ResearchJobs(root)
                try:
                    for row in bundle['recipes']:
                        request = dict(row['intent'], request_id=str(uuid4()))
                        result, created = jobs.submit(request)
                        self.assertTrue(created)
                        self.assertEqual(result['submission_receipt']['canonical_request_id'], request['request_id'])
                    self.assertEqual(len(list((root / 'storage/catalog/submissions').glob('*.json'))), 4)
                finally:
                    jobs.close()

    def test_synthetic_boundary_rejects_an_arbitrary_root(self):
        with TemporaryDirectory(prefix='ordinary-source-') as folder:
            with self.assertRaisesRegex(ValueError, 'private benchmark'):
                worker_pool_fixture.generate(Path(folder) / 'source', jobs=1)
            with self.assertRaisesRegex(ValueError, 'production or arbitrary root'):
                with worker_pool_fixture.context(folder):
                    self.fail('Unqualified fixture activated')

    def test_native_reference_case_finishes_and_hashes_saved_scientific_closures(self):
        with TemporaryDirectory(prefix='gambit-worker-pool-benchmark-') as folder:
            base = Path(folder).resolve()
            template = base / 'template'
            benchmark_worker_pool._generate_fixture(template, jobs=2, lineage='packed_v1')
            def stored(root):
                packs = len(list((root/'storage/catalog/lineage_packs').glob('*.json')))
                loose = sum(json.loads(path.read_bytes()).get('record_type') == 'fx_feature_lineage_record'
                    for path in (root/'storage/catalog/lineage').glob('*/manifest.json'))
                return packs, loose
            before_packs, before_loose = stored(template); reports = []
            for mode in ('loose', 'packed_v1'):
                case_base = base/mode; case_template = case_base/'template'
                shutil.copytree(template, case_template)
                report = benchmark_worker_pool._case(case_template, 'native', 1, case_base/'report.json', 60, lineage=mode)
                self.assertEqual(report['completed_requests'], 2)
                self.assertEqual(len(report['scientific_closures']), 2)
                self.assertGreater(report['completed_requests_per_hour'], 0)
                self.assertEqual(report['lineage_storage_mode'], mode)
                self.assertEqual(report['measurement_scope'], 'cold_full_batch')
                self.assertEqual(report['observer_poll_interval_seconds'], 0.5)
                self.assertGreaterEqual(report['observer_thread_cpu_seconds'], 0)
                self.assertLessEqual(report['observer_thread_cpu_seconds'], report['coordinator_cpu_seconds'])
                self.assertFalse(report['production_capacity_qualified'])
                self.assertFalse(report['production_data_used'])
                packs, loose = stored(case_base/'native')
                if mode == 'packed_v1':
                    self.assertGreater(packs, before_packs); self.assertEqual(loose, before_loose)
                else:
                    self.assertEqual(packs, before_packs); self.assertGreater(loose, before_loose)
                reports.append(report)
            self.assertEqual(reports[0]['scientific_closures'], reports[1]['scientific_closures'])


if __name__ == '__main__':
    unittest.main()
