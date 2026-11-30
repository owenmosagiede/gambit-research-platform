"""The trusted broker accepts only the unchanged native scientific envelope."""
from copy import deepcopy
from pathlib import Path
import sys
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'tools'))
from worker_pool_fixture import generate, context, bind
from research.store import record_value, read_json
from runtime.research_jobs import ResearchJobs
from runtime.worker_pool_registry import PoolConflict
from services.worker_pool_native import NativeBroker


class NativeScientificEnvelope(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = TemporaryDirectory(prefix='gambit-worker-pool-benchmark-')
        cls.root = Path(cls.temporary.name).resolve()/'template'
        generate(cls.root, jobs=1); bind(cls.root)
        cls.context = context(cls.root); cls.context.__enter__()
        cls.jobs = ResearchJobs(cls.root)
        intent = dict(read_json(cls.root/'worker-pool-fixture.json')['recipes'][0]['intent'], request_id=str(uuid4()))
        cls.jobs.submit(intent); cls.rid = intent['request_id']; cls.jobs._run(cls.rid)
        cls.original = cls.jobs._submission(cls.rid)
        cls.native = NativeBroker(cls.jobs, None, None)
        cls.task = {'kind': 'research', 'request_id': cls.rid, 'phase': 'P1',
                    'attempt_id': cls.jobs._read_job(cls.rid)['attempt_id'],
                    'body': {'submission_sha256': cls.original['record_sha256']}}
        cls.records = {}
        from research.store import FOLDERS
        for kind in ('trial', 'admission', 'validation', 'link', 'relationship'):
            cls.records[kind] = [cls.jobs.store.get(kind,p.stem)
                for p in (cls.root/'storage/catalog'/FOLDERS[kind]).glob('*.json')]

    @classmethod
    def tearDownClass(cls):
        cls.jobs.close(); cls.context.__exit__(None,None,None); cls.temporary.cleanup()

    def test_native_complete_records_are_accepted_for_their_original_phase(self):
        self.assertTrue(self.records['trial'])
        for kind, records in self.records.items():
            for record in records:
                phase = record['body']['stage'] if kind == 'trial' else 'P2' if kind == 'validation' and record['body']['evaluation_trial'] else 'P1'
                self.native._bound_record(kind, record, self.original, dict(self.task,phase=phase))

    def test_trial_cannot_change_accepted_executor_or_period(self):
        original = self.records['trial'][0]
        for field, value in (('implementation', {'id':'FOREIGN'}), ('period', {'start_inclusive':'1900-01-01'})):
            key = deepcopy(original['scientific_key']); key[field] = value
            with self.assertRaisesRegex(PoolConflict,'frozen inputs'):
                self.native._bound_record('trial',record_value('trial',key,original['body']),self.original,self.task)

    def test_admission_cannot_claim_a_different_native_decision(self):
        original = self.records['admission'][0]; body = deepcopy(original['body'])
        body['decision'] = 'admitted' if body['decision'] != 'admitted' else 'rejected'
        with self.assertRaisesRegex(PoolConflict,'own P1 trial'):
            self.native._bound_record('admission',record_value('admission',original['scientific_key'],body),self.original,self.task)

    def test_link_cannot_duplicate_or_drop_its_originating_discovery(self):
        original = self.records['link'][0]
        for field in ('trial_results','admission_results'):
            body = deepcopy(original['body']); body[field] = []
            with self.assertRaisesRegex(PoolConflict,'native result shape'):
                self.native._bound_record('link',record_value('link',body,body),self.original,self.task)
        body = deepcopy(original['body']); body['trial_results'] = [body['trial_results'][0]]*2
        with self.assertRaisesRegex(PoolConflict,'phase order'):
            self.native._bound_record('link',record_value('link',body,body),self.original,self.task)

    def test_orphan_native_event_blocks_new_scientific_publication(self):
        root = self.root.parent/'head-proof'
        shutil.copytree(self.root,root)
        jobs = ResearchJobs(root); self.addCleanup(jobs.close)
        native = NativeBroker(jobs,None,None)
        from runtime.input_preparation import _job_evidence
        _, before = _job_evidence(root,self.rid)
        self.assertTrue(native._authoritative_head(self.rid,before))
        from runtime.research_jobs import install_bytes
        class InterruptedProjection(BaseException): pass
        def install(path,data,**options):
            if path == jobs._job_path(self.rid) and options.get('mutable'):
                raise InterruptedProjection()
            return install_bytes(path,data,**options)
        with patch('runtime.research_jobs.install_bytes',side_effect=install), self.assertRaises(InterruptedProjection):
            jobs._update(self.rid,message='External native event interrupted before projection')
        self.assertEqual(_job_evidence(root,self.rid)[1],before)
        proposal = {'metadata':{'native_kind':'research_record'},'files':[]}
        with self.assertRaisesRegex(PoolConflict,'event head requires reconciliation'):
            native._validate_files(proposal,self.task)


if __name__ == '__main__': unittest.main()
