"""Real shared P2 publications retain original skipped-parent discovery authority."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from data.shared_inputs import consumer
from research.contracts import DISCOVERY_DIRECTION, ResearchBlocked, digest, ref
from research.direction import continuation_id
from runtime import input_preparation as prep
from runtime.research_jobs import ResearchJobs, implementation
from test_discovery_direction import Kernel
import test_research_inputs as research_fixture


class SharedFollowupTests(TestCase):
    def setUp(self):
        self.fixture=research_fixture.ResearchInputsTests(methodName='runTest');self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown);self.root=self.fixture.root.resolve()
        (self.root/'config/research_execution.json').write_text(json.dumps(self.fixture.profile))
        for target in ('research.contracts.profile_blockers','runtime.research_jobs.profile_blockers'):
            blocker=patch(target,return_value=[]);blocker.start();self.addCleanup(blocker.stop)
        self.pool=TemporaryDirectory();self.addCleanup(self.pool.cleanup)
        self.shared=Path(self.pool.name).resolve()/'shared'
        self.kernel=Kernel();self.jobs=ResearchJobs(self.root,kernels=self.kernel)
        self.addCleanup(self.jobs.close)
        from uuid import uuid4
        self.parent=dict(self.fixture.intent,request_id=str(uuid4()))
        with patch.dict(os.environ,{'GAMBIT_SHARED_INPUTS_DIR':''}):
            self.jobs.submit(self.parent);self.jobs.run_pending_once()
        parent=self.jobs.get(self.parent['request_id'])
        self.assertEqual(parent['status'],'succeeded',parent)
        self.parent_job=self.jobs._job_path(self.parent['request_id']).read_bytes()
        self.parent_submission=self.jobs._submission_path(self.parent['request_id']).read_bytes()
        self.p1={p:p.read_bytes() for p in (self.root/'storage/catalog/trial_ledger/records').glob('*.json')
                 if json.loads(p.read_bytes())['body']['stage']=='P1'}
        self.skipped={}
        for binding in parent['results']:
            link=self.jobs.store.resolve('link',binding)['body']
            h=self.jobs.store.resolve('relationship',link['relationship'])['body']['horizon']
            if h in (1,21):self.skipped[str(h)]=binding
        self.assertEqual(set(self.skipped),{'1','21'})
        self.child=dict(self.parent,request_id=continuation_id(self.parent['request_id'],followup=True),
                        expected_direction=DISCOVERY_DIRECTION)
        self.env=patch.dict(os.environ,{'GAMBIT_SHARED_INPUTS_DIR':str(self.shared)})
        self.env.start();self.addCleanup(self.env.stop)
        self.jobs.submit(self.child,momentum_parent=self.parent['request_id'],p2_followup=self.skipped)
        self.rid=self.child['request_id'];self.kernel.calls.clear()

    def unchanged_parent(self):
        self.assertEqual(self.jobs._job_path(self.parent['request_id']).read_bytes(),self.parent_job)
        self.assertEqual(self.jobs._submission_path(self.parent['request_id']).read_bytes(),self.parent_submission)
        for path,raw in self.p1.items():self.assertEqual(path.read_bytes(),raw)
        self.assertFalse(any(stage=='P1' for stage,h in self.kernel.calls))

    def prepare(self):
        result=prep.process_pending(self.root,limit=100)
        self.assertTrue(result,result)
        self.assertTrue(all(row['state']=='ready' for row in result),result)

    def test_wait_then_external_prepare_reuses_only_original_p1_and_same_attempt(self):
        initial=self.jobs.get(self.rid);attempt=initial['attempt_id']
        frozen=self.jobs._submission_path(self.rid).read_bytes()
        self.assertEqual(initial['shared_inputs_wait']['phase'],'P2')
        self.jobs.run_pending_once();waiting=self.jobs.get(self.rid)
        self.assertEqual(waiting['status'],'waiting_for_inputs',waiting)
        self.assertFalse(self.kernel.calls)
        requests=[json.loads(p.read_bytes()) for p in (self.shared/'requests').glob('*.json')]
        self.assertEqual({r['phase'] for r in requests},{'P2'})
        self.assertEqual({r['requirement']['inputs']['horizon'] for r in requests},{1,21})
        self.prepare();self.jobs.run_pending_once();done=self.jobs.get(self.rid)
        self.assertEqual(done['status'],'succeeded',done)
        self.assertEqual(done['attempt_id'],attempt)
        self.assertEqual(self.jobs._submission_path(self.rid).read_bytes(),frozen)
        self.assertEqual(self.kernel.calls,[('P2',1),('P2',21)])
        self.unchanged_parent()
        for binding in done['results']:
            link=self.jobs.store.resolve('link',binding)['body']
            h=self.jobs.store.resolve('relationship',link['relationship'])['body']['horizon']
            original=self.jobs.store.resolve('link',self.skipped[str(h)])['body']
            self.assertEqual(link['trial_results'][0],original['trial_results'][0])
            self.assertEqual(link['admission_results'],original['admission_results'])

    def test_fresh_publisher_verifies_original_parent_and_rejects_wrong_direction(self):
        original=self.jobs._submission(self.rid);plan=original['frozen_plan']
        script='''import json,sys\nfrom pathlib import Path\nfrom runtime.input_preparation import validate_admission\nr=Path(sys.argv[1]);s=json.loads((r/'storage/catalog/submissions'/ (sys.argv[2]+'.json')).read_bytes())\nv=validate_admission(r,s['frozen_plan'],1,requirement_kind='spot_target_phase',request_id=sys.argv[2])\nprint(json.dumps(v))\n'''
        result=subprocess.run([sys.executable,'-B','-c',script,str(self.root),self.rid],
                              capture_output=True,text=True,check=True)
        authority=json.loads(result.stdout)
        self.assertEqual(authority['parent_request_id'],self.parent['request_id'])
        self.assertEqual(authority['direction'],'NEGATIVE')
        self.assertEqual(authority['prior_decision'],self.jobs.store.resolve('link',self.skipped['1'])['body']['validation_results'][0])
        with self.assertRaisesRegex(ValueError,'token differs'):
            prep.validate_admission(self.root,plan,1,requirement_kind='spot_target_phase',request_id=self.rid,
                admission={'plan_id':plan['plan_id'],'admitted_horizons':[1],'direction':'POSITIVE'})
        self.unchanged_parent()

    def test_substituted_parent_result_blocks_before_preparation(self):
        self.jobs._update(self.parent['request_id'],results=[])
        self.jobs.run_pending_once();job=self.jobs.get(self.rid)
        self.assertEqual(job['status'],'blocked',job)
        self.assertEqual(job['blockers'][0]['code'],'SHARED_INPUT_REQUEST_FAILED')
        self.assertFalse((self.shared/'requests').exists())
        self.assertFalse(self.kernel.calls)

    def test_changed_executor_needs_exact_approval_then_publishes_current_p2_inputs(self):
        from runtime import execution_compatibility as compatibility
        from runtime.experiment_identity import scientific_key
        from test_execution_compatibility import synthetic_approval,synthetic_implementation
        original=self.jobs._submission(self.rid);old=implementation();new=synthetic_implementation('approved shared followup')
        with patch('runtime.research_jobs.implementation',return_value=new):
            self.jobs.run_pending_once()
        blocked=self.jobs.get(self.rid)
        self.assertEqual(blocked['status'],'blocked',blocked)
        self.assertEqual(blocked['blockers'][0]['code'],'IMPLEMENTATION_CHANGED')
        self.assertFalse((self.shared/'requests').exists())
        proposal=compatibility.make_proposal(manifest_sha256='a'*64,operator_sha256='b'*64,
            from_implementation=old,to_implementation=new,
            cohort=[{'request_id':self.rid,'canonical_request_id':self.rid,
                     'intent_sha256':digest(original['intent']),'scientific_identity':scientific_key(original),
                     'submission_sha256':original['record_sha256'],'committed_trials':[]}],
            evidence={'equivalence_sha256':'c'*64,'tests_sha256':'d'*64},
            source_archive_sha256='e'*64,target_archive_sha256='f'*64)
        compatibility.install_approval(self.root,synthetic_approval(proposal))
        with patch('runtime.research_jobs.implementation',return_value=new):
            self.jobs.resume(self.rid);attempt=self.jobs.get(self.rid)['attempt_id']
            self.jobs.run_pending_once()
            waiting=self.jobs.get(self.rid);self.assertEqual(waiting['status'],'waiting_for_inputs',waiting)
            for path in (self.shared/'requests').glob('*.json'):
                self.assertEqual(json.loads(path.read_bytes())['implementation'],new)
            for _ in range(3):
                if self.jobs.get(self.rid)['status']=='succeeded':break
                self.prepare();self.jobs.run_pending_once()
            done=self.jobs.get(self.rid);self.assertEqual(done['status'],'succeeded',done)
            self.assertEqual(done['attempt_id'],attempt)
        self.assertEqual(self.kernel.calls,[('P2',1),('P2',21)])
        self.unchanged_parent()

    def test_crash_after_access_does_not_reuse_durable_authorization_in_fresh_consumer(self):
        from research import inputs
        self.jobs.run_pending_once();self.prepare()
        with patch.object(inputs,'load_phase',side_effect=RuntimeError('interrupted before P2 commit')):
            self.jobs.run_pending_once()
        job=self.jobs.get(self.rid);self.assertEqual(job['status'],'failed',job)
        self.assertIn('shared_followup_authorization',job)
        original=self.jobs._submission(self.rid);plan=original['frozen_plan']
        # Even the same attempt's persisted precheck is not a fresh-process
        # capability. Only the live worker scope may use it during its own read.
        self.jobs._update(self.rid,status='p2')
        with consumer(self.root,implementation(),plan,request_id=self.rid):
            with self.assertRaises(ResearchBlocked):
                prep.validate_admission(self.root,plan,1,requirement_kind='spot_target_phase',request_id=self.rid)
        self.jobs._update(self.rid,status='failed')
        self.jobs.resume(self.rid);self.jobs.run_pending_once();blocked=self.jobs.get(self.rid)
        self.assertEqual(blocked['status'],'blocked',blocked)
        self.assertEqual(blocked['blockers'][0]['code'],'PRIOR_P2_ACCESS')
        self.assertFalse(self.kernel.calls)
        self.unchanged_parent()
