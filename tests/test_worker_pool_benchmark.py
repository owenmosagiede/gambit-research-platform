"""A benchmark roster must contain distinct native hypotheses, not UUID aliases."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import worker_pool_fixture
import benchmark_worker_pool
from runtime.research_jobs import ResearchJobs


class PoolBenchmarkFixtureTests(unittest.TestCase):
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
            worker_pool_fixture.generate(template, jobs=2)
            report = benchmark_worker_pool._case(template, 'native', 1, base / 'report.json', 60)
            self.assertEqual(report['completed_requests'], 2)
            self.assertEqual(len(report['scientific_closures']), 2)
            self.assertGreater(report['completed_requests_per_hour'], 0)
            self.assertFalse(report['production_capacity_qualified'])
            self.assertFalse(report['production_data_used'])


if __name__ == '__main__':
    unittest.main()
