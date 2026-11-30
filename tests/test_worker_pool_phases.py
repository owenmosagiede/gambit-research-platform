"""Retained native calculations across explicit request-phase boundaries."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from research.contracts import DISCOVERY_DIRECTION
from runtime.research_jobs import ResearchJobs, implementation
from test_research_runtime import Adapter, KernelSpy, intent, profile


class PairedAdapter(Adapter):
    def resolve_plan(self, root, selection, spec):
        plan = super().resolve_plan(root, selection, spec)
        plan['horizons'] = [1, 7, 21, 63, 252]
        plan['paired_returns'] = {'families': ['price_return', 'total_return'],
            'total_targets': deepcopy(plan['members'][0]['targets']),
            'funding_model': {'id': 'SYNTHETIC_MODEL'}, 'funding_snapshot': {'id': 'SYNTHETIC_RATES'},
            'selection_rule': 'report_both_no_best_target_selection_v1'}
        return plan


class NativePhases(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        actual = implementation()
        for patcher in (patch('runtime.research_jobs.implementation', return_value=actual),
                        patch('data.shared_inputs.configured', return_value=True),
                        patch('runtime.input_preparation.request', side_effect=self.request),
                        patch('runtime.input_preparation.status', side_effect=self.status)):
            patcher.start(); self.addCleanup(patcher.stop)
        self.wait = None

    def request(self, root, plan, actual, *, phase, horizons, **options):
        return {'id': 'fixture_' + phase + '_' + str(horizons), 'phase': phase,
                'horizons': list(horizons)}

    def status(self, root, receipt):
        pending = self.wait and receipt['phase'] == 'P2' and self.wait in receipt['horizons']
        return {'state': 'pending' if pending else 'ready'}

    def jobs(self, name, *, paired=False, kernels=None):
        root = self.base/name; (root/'config').mkdir(parents=True)
        (root/'config/research_execution.json').write_text(json.dumps(profile()))
        adapter = PairedAdapter() if paired else Adapter()
        jobs = ResearchJobs(root, adapter=adapter, kernels=kernels)
        self.addCleanup(jobs.close)
        request = intent(mode='TS', direction=DISCOVERY_DIRECTION if paired else 'POSITIVE')
        if paired: request['target_family'] = 'total_return'
        jobs.submit(request)
        return jobs, adapter, request['request_id']

    def science(self, jobs):
        result = {}
        for folder in ('trial_ledger', 'admission_ledger', 'validation_ledger', 'trial_artifacts',
                       'signal_library/relationships', 'signal_library/research_links'):
            for path in (jobs.root/'storage/catalog'/folder).rglob('*.json'):
                result[str(path.relative_to(jobs.root))] = path.read_bytes()
        return result

    def test_real_ts_kernels_serial_and_split_phase_have_identical_saved_science(self):
        serial, _, first = self.jobs('serial')
        phased, adapter, second = self.jobs('phased')
        serial._run(first)
        result = phased._run(second, phase='P1')
        self.assertEqual(result['phase'], 'P1')
        self.assertTrue(result['pending_p2_horizons'])
        self.assertFalse(any(stage == 'P2' for stage, _ in adapter.loads))
        discovery = [value for value in adapter.loads if value[0] == 'P1']
        phased._run(second, phase='P2')
        self.assertEqual(phased.get(second)['status'], 'succeeded')
        self.assertEqual(discovery, [value for value in adapter.loads if value[0] == 'P1'])
        self.assertEqual(self.science(serial), self.science(phased))

    def test_paired_all_p1_branches_precede_p2_and_no_discovery_reload(self):
        kernels = KernelSpy(); jobs, adapter, rid = self.jobs('paired', paired=True, kernels=kernels)
        with patch('research.paired_returns.branch_data', side_effect=lambda root, plan, data, *a: deepcopy(data)):
            result = jobs._run(rid, phase='P1')
            self.assertIsNotNone(result, jobs.get(rid))
            self.assertEqual(len(result['pending_p2']), 10)
            self.assertEqual(kernels.calls, [('P1', h) for h in (1, 7, 21, 63, 252) for _ in range(2)])
            jobs._run(rid, phase='P2')
        self.assertEqual(jobs.get(rid)['status'], 'succeeded')
        self.assertEqual(kernels.calls[10:], [('P2', h) for h in (1, 7, 21, 63, 252) for _ in range(2)])
        self.assertEqual([v for v in adapter.loads if v[0] == 'P1'], [('P1', h) for h in (1, 7, 21, 63, 252)])

    def test_p2_task_cannot_manufacture_missing_discovery(self):
        kernels = KernelSpy(); jobs, adapter, rid = self.jobs('invalid', kernels=kernels)
        jobs._run(rid, phase='P2')
        self.assertFalse(kernels.calls); self.assertFalse(adapter.loads)
        self.assertEqual(jobs.get(rid)['status'], 'failed')
        self.assertIn('committed P1', jobs.get(rid)['blockers'][0]['message'])

    def test_partial_p2_wait_preserves_checkpoint_and_never_repeats_kernels(self):
        kernels = KernelSpy(); jobs, adapter, rid = self.jobs('resume', paired=True, kernels=kernels)
        with patch('research.paired_returns.branch_data', side_effect=lambda root, plan, data, *a: deepcopy(data)):
            jobs._run(rid, phase='P1')
            self.wait = 7; jobs._run(rid, phase='P2')
            self.assertEqual(jobs.get(rid)['status'], 'waiting_for_inputs')
            self.assertEqual(kernels.calls.count(('P2', 1)), 2)
            self.wait = None; jobs._run(rid, phase='P2')
        job = jobs.get(rid); self.assertEqual(job['status'], 'succeeded')
        self.assertEqual(kernels.calls.count(('P1', 1)), 2)
        self.assertEqual(kernels.calls.count(('P2', 1)), 2)
        self.assertEqual(len(job['results']), len({r['id'] for r in job['results']}))

    def test_fingerprint_includes_pool_scientific_services(self):
        self.assertIn('services/worker_pool_os.py', implementation()['files'])


if __name__ == '__main__': unittest.main()
