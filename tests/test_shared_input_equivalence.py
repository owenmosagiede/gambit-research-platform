"""Full stored paired evidence comparison using the actual scientific engines."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'tools'))
from benchmark_shared_inputs import run_fixture


class SharedInputEquivalenceTests(unittest.TestCase):
    def test_real_paired_p1_p2_saved_evidence_matches_legacy_with_no_worker_replay(self):
        report=run_fixture()
        self.assertTrue(report['comparison']['exact_saved_scientific_equality'])
        legacy,shared=report['cases']['legacy'],report['cases']['shared']
        self.assertEqual(legacy['sample_bindings'],shared['sample_bindings'])
        self.assertEqual(shared['paired_horizons'],[1,7,21,63])
        self.assertEqual(shared['relationship_count'],8)
        self.assertEqual(legacy['operation_counts']['worker']['real_p1_kernel'],8)
        self.assertGreater(legacy['operation_counts']['worker']['real_p2_kernel'],0)
        self.assertEqual(legacy['operation_counts']['worker']['real_p1_kernel'],shared['operation_counts']['worker']['real_p1_kernel'])
        self.assertEqual(legacy['operation_counts']['worker']['real_p2_kernel'],shared['operation_counts']['worker']['real_p2_kernel'])
        self.assertGreater(legacy['operation_counts']['worker']['funding_full_verifier'],0)
        self.assertEqual(shared['operation_counts']['worker'].get('funding_full_verifier',0),0)
        self.assertEqual(shared['operation_counts']['worker'].get('spot_full_verifier',0),0)
        self.assertEqual(shared['operation_counts']['worker'].get('total_return_reconstruction',0),0)
        self.assertEqual(shared['operation_counts']['preparer']['funding_full_verifier'],1)


if __name__=='__main__':unittest.main()
