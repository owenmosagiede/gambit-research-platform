"""Shared preparation waits preserve request ownership, P1 evidence and phase order."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json,time

from api.research_metrics import observe_counts
from data.shared_inputs import InvalidInput,MissingInput
from research.store import lock,read_json
from runtime.research_jobs import ResearchJobs,implementation
from services.research_worker import ServiceResearchJobs
from test_research_runtime import Adapter,KernelSpy,intent,profile


class SharedInputRuntimeTests(TestCase):
    def setUp(self):
        temporary=TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name).resolve();(self.root/'config').mkdir()
        (self.root/'config/research_execution.json').write_text(json.dumps(profile()))
        self.adapter=Adapter();self.kernels=KernelSpy()
        # Concurrent implementation work is outside this synthetic executor's
        # frozen source identity. All calls in a test use this one exact identity.
        self.actual=implementation()
        stable=patch('runtime.research_jobs.implementation',return_value=self.actual)
        stable.start();self.addCleanup(stable.stop)
        configured=patch('data.shared_inputs.configured',return_value=True)
        configured.start();self.addCleanup(configured.stop)
        self.states={'P1':'ready','P2':'ready'};self.requests=[]
        request=patch('runtime.input_preparation.request',side_effect=self.request)
        request.start();self.addCleanup(request.stop)
        status=patch('runtime.input_preparation.status',side_effect=self.status)
        status.start();self.addCleanup(status.stop)
        self.jobs=ResearchJobs(self.root,adapter=self.adapter,kernels=self.kernels)
        self.addCleanup(self.jobs.close)

    def request(self,root,plan,actual,*,phase,horizons,admission=None,request_id=None):
        self.assertEqual(root,self.root);self.assertEqual(actual,self.actual)
        with lock(root,'research-writer',nonblocking=True) as available:
            self.assertTrue(available,'Preparation requests must not hold the research writer lock')
        if phase=='P2':
            self.assertTrue(admission)
            self.assertTrue(set(horizons)<=set(admission['admitted_horizons']))
        value={'id':'PREP_'+phase+'_'+request_id,'phase':phase,'request_id':request_id,
               'horizons':list(horizons)}
        self.requests.append(value)
        return value

    def status(self,root,receipt):
        value=self.states[receipt['phase']]
        if callable(value):value=value(receipt)
        return {'state':value,'blockers':([{'code':'PREPARATION_FIXTURE_FAILED','message':'Preparation failed'}]
                                         if value in ('failed','invalid') else [])}

    def submit(self):
        request=intent(mode='TS');self.jobs.submit(request)
        return request['request_id']

    def test_acceptance_is_nonrunnable_before_wake_without_performing_preparation(self):
        rid=self.submit();job=self.jobs.get(rid)
        self.assertEqual(job['status'],'waiting_for_inputs')
        self.assertEqual(job['stage'],'checking_input_readiness')
        self.assertIsNone(job['shared_inputs_wait']['receipt'])
        self.assertFalse(self.requests);self.assertFalse(self.adapter.preparations)
        self.assertFalse(self.kernels.calls)
        self.assertEqual(self.jobs._pending(),[rid])
        self.assertEqual(self.jobs.get(rid)['status'],'queued')

    def test_missing_p1_waits_without_preparation_or_calculation_then_same_attempt_continues(self):
        self.states['P1']='pending';rid=self.submit()
        frozen=self.jobs._submission_path(rid).read_bytes();attempt=self.jobs.get(rid)['attempt_id']
        self.jobs.run_pending_once();job=self.jobs.get(rid)
        self.assertEqual(job['status'],'waiting_for_inputs')
        self.assertFalse(self.adapter.preparations);self.assertFalse(self.kernels.calls)
        self.assertEqual(self.jobs._pending(),[])
        counts=observe_counts(self.root)
        self.assertEqual(counts['queued'],0);self.assertEqual(counts['waiting_for_inputs'],1)
        self.states['P1']='ready';self.jobs.run_pending_once()
        job=self.jobs.get(rid);self.assertEqual(job['status'],'succeeded',job)
        self.assertEqual(job['attempt_id'],attempt)
        self.assertEqual(self.jobs._submission_path(rid).read_bytes(),frozen)
        self.assertEqual(len(self.kernels.calls),10)

    def test_p2_wait_reuses_committed_p1_without_reloading_discovery_samples(self):
        self.states['P2']='pending';rid=self.submit();self.jobs.run_pending_once()
        job=self.jobs.get(rid);self.assertEqual(job['status'],'waiting_for_inputs',job)
        attempt=job['attempt_id'];links=deepcopy(job['results'])
        trials={p.name:p.read_bytes() for p in (self.root/'storage/catalog/trial_ledger/records').glob('*.json')}
        self.assertEqual(self.kernels.calls,[('P1',h) for h in (1,7,21,63,252)])
        self.assertEqual(self.adapter.loads,[('P1',h) for h in (1,7,21,63,252)])
        self.assertTrue(links)
        self.states['P2']='ready';self.jobs.run_pending_once()
        job=self.jobs.get(rid);self.assertEqual(job['status'],'succeeded',job)
        self.assertEqual(job['attempt_id'],attempt)
        self.assertEqual(self.kernels.calls,[('P1',h) for h in (1,7,21,63,252)]+[('P2',h) for h in (1,7,21,63,252)])
        self.assertEqual([v for v in self.adapter.loads if v[0]=='P1'],[('P1',h) for h in (1,7,21,63,252)])
        for name,original in trials.items():
            self.assertEqual((self.root/'storage/catalog/trial_ledger/records'/name).read_bytes(),original)

    def test_distinct_p2_horizons_require_inputs_even_when_feature_preparation_period_is_shared(self):
        self.states['P2']=lambda receipt:'ready' if receipt['horizons']==[1] else 'pending'
        rid=self.submit();self.jobs.run_pending_once();job=self.jobs.get(rid)
        self.assertEqual(job['status'],'waiting_for_inputs',job)
        self.assertEqual([v for v in self.kernels.calls if v[0]=='P2'],[('P2',1)])
        self.assertTrue(any(r['phase']=='P2' and r['horizons']==[7] for r in self.requests))
        self.states['P2']='ready';self.jobs.run_pending_once();job=self.jobs.get(rid)
        self.assertEqual(job['status'],'succeeded',job)
        self.assertEqual(self.kernels.calls.count(('P2',1)),1)
        self.assertEqual(self.kernels.calls.count(('P1',1)),1)
        self.assertEqual([v for v in self.kernels.calls if v[0]=='P2'],[('P2',h) for h in (1,7,21,63,252)])

    def test_waiting_job_does_not_occupy_the_worker_slot(self):
        first=self.submit();second=intent(mode='TS')
        second['feature']['id']='FEATURE_RECIPE_'+'b'*64
        self.jobs.submit(second)
        self.states['P1']=lambda receipt:'pending' if receipt['request_id']==first else 'ready'
        self.jobs.run_pending_once()
        self.assertEqual(self.jobs.get(first)['status'],'waiting_for_inputs')
        self.assertEqual(self.jobs.get(second['request_id'])['status'],'succeeded')
        self.assertEqual(len(self.kernels.calls),10)

    def test_cancelled_wait_never_requeues_when_preparation_finishes(self):
        self.states['P1']='pending';rid=self.submit();self.jobs.run_pending_once()
        self.jobs.cancel(rid);self.assertEqual(self.jobs.get(rid)['status'],'cancelled')
        self.states['P1']='ready';self.jobs.run_pending_once()
        self.assertEqual(self.jobs.get(rid)['status'],'cancelled');self.assertFalse(self.kernels.calls)
        self.assertFalse(self.jobs._input_wait_path(rid).exists())

    def test_service_stays_healthy_and_drains_without_claiming_a_waiting_job(self):
        self.states['P1']='pending'
        service=ServiceResearchJobs(self.root,adapter=self.adapter,kernels=self.kernels)
        self.addCleanup(service.close)
        request=intent(mode='TS');service.submit(request);service.start()
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            # get() takes the writer lock; polling it here can make this test's
            # preparation stub mistake the observing thread for a lock owner.
            # Observe the atomic projection, then verify through get() below.
            job=read_json(service._job_path(request['request_id']))
            if service.health()['healthy'] and job['shared_inputs_wait']['receipt'] is not None:break
            time.sleep(.01)
        self.assertTrue(service.health()['healthy'],service.health())
        self.assertEqual(service.activity(),{'request_id':None})
        self.assertEqual(service.get(request['request_id'])['status'],'waiting_for_inputs')
        service.drain();self.assertTrue(service.stop_event.is_set())
        self.assertFalse(self.adapter.preparations);self.assertFalse(self.kernels.calls)

    def test_many_waiters_share_one_history_pass_for_state_publication_and_none_while_unchanged(self):
        self.states['P1']='pending';rids=[]
        for index in range(10):
            request=intent(mode='TS');request['feature']['id']='FEATURE_RECIPE_'+format(index,'064x')
            self.jobs.submit(request);rids.append(request['request_id'])
        with (patch.object(self.jobs,'_event_snapshot',wraps=self.jobs._event_snapshot) as full,
              patch.object(self.jobs.event_history,'snapshot',wraps=self.jobs.event_history.snapshot) as routed):
            self.jobs._poll_shared_inputs()
            self.assertEqual(full.call_count,1);self.assertEqual(routed.call_count,0)
            full.reset_mock();self.jobs._poll_shared_inputs()
            self.assertEqual(full.call_count,0);self.assertEqual(routed.call_count,0)
            self.states['P1']='ready';self.jobs._poll_shared_inputs()
            self.assertEqual(full.call_count,1);self.assertEqual(routed.call_count,0)
        self.assertTrue(all(self.jobs.get(rid)['status']=='queued' for rid in rids))
        self.assertFalse(self.kernels.calls)

    def test_cancellation_racing_ready_status_is_not_overwritten_by_batch_publication(self):
        self.states['P1']='pending';rid=self.submit();self.jobs._poll_shared_inputs()
        def ready(receipt):
            self.jobs.cancel(rid)
            return 'ready'
        self.states['P1']=ready;self.jobs._poll_shared_inputs()
        self.assertEqual(self.jobs.get(rid)['status'],'cancelled')
        self.jobs._poll_shared_inputs()
        self.assertFalse(self.jobs._input_wait_path(rid).exists())
        self.assertFalse(self.kernels.calls)

    def test_failed_preparation_is_operational_blocker_without_a_scientific_result(self):
        self.states['P1']='pending';rid=self.submit();self.jobs.run_pending_once()
        self.states['P1']='failed';self.jobs.run_pending_once();job=self.jobs.get(rid)
        self.assertEqual(job['status'],'blocked')
        self.assertEqual(job['blockers'][0]['code'],'PREPARATION_FIXTURE_FAILED')
        self.assertEqual(job['results'],[]);self.assertFalse(self.kernels.calls)

    def test_input_disappearing_after_readiness_schedules_external_preparation(self):
        original=self.adapter.load_phase
        descriptor={'kind':'fixture_target','inputs':{'phase':'P1'}}
        def missing(*args,**kwargs):
            self.adapter.load_phase=original
            raise MissingInput(descriptor)
        self.adapter.load_phase=missing
        receipt={'id':'fixture-missing','phase':'P1'}
        rid=self.submit()
        with patch('runtime.input_preparation.request_requirement',return_value=receipt) as request:
            self.jobs.run_pending_once()
        job=self.jobs.get(rid);self.assertEqual(job['status'],'waiting_for_inputs',job)
        self.assertEqual(request.call_args.args[1],descriptor)
        self.assertEqual(request.call_args.kwargs['request_id'],rid)
        self.assertFalse(self.kernels.calls)

    def test_invalid_published_input_blocks_without_falling_back_to_calculation(self):
        self.adapter.load_phase=lambda *args,**kwargs:(_ for _ in ()).throw(InvalidInput('Changed published chunk'))
        rid=self.submit();self.jobs.run_pending_once();job=self.jobs.get(rid)
        self.assertEqual(job['status'],'blocked')
        self.assertEqual(job['blockers'][0]['code'],'SHARED_INPUT_INVALID')
        self.assertEqual(job['results'],[]);self.assertFalse(self.kernels.calls)

    def test_restart_recovers_missing_wait_locator_and_retains_same_request(self):
        self.states['P1']='pending';rid=self.submit();self.jobs.run_pending_once()
        attempt=self.jobs.get(rid)['attempt_id'];self.jobs._input_wait_path(rid).unlink()
        replacement=ResearchJobs(self.root,adapter=self.adapter,kernels=self.kernels)
        self.addCleanup(replacement.close)
        self.assertEqual(replacement._pending(),[])
        self.assertTrue(replacement._input_wait_path(rid).is_file())
        self.states['P1']='ready';replacement.run_pending_once()
        self.assertEqual(replacement.get(rid)['status'],'succeeded')
        self.assertEqual(replacement.get(rid)['attempt_id'],attempt)

    def test_no_p2_preparation_request_for_a_rejected_direction(self):
        request=intent(mode='TS',direction='NEGATIVE');self.jobs.submit(request)
        self.jobs.run_pending_once();self.assertEqual(self.jobs.get(request['request_id'])['status'],'succeeded')
        self.assertTrue(all(r['phase']=='P1' for r in self.requests))
        self.assertFalse(any(stage=='P2' for stage,h in self.kernels.calls))

    def test_idle_shortcut_only_caches_empty_queue_and_new_job_forces_full_verification(self):
        first=self.submit();self.jobs.run_pending_once()
        self.assertEqual(self.jobs.get(first)['status'],'succeeded')
        self.assertEqual(self.jobs._pending(),[])
        with patch.object(self.jobs,'_event_snapshot',wraps=self.jobs._event_snapshot) as full:
            self.assertEqual(self.jobs._pending(),[]);self.assertEqual(full.call_count,0)
            request=intent(mode='TS');request['feature']['id']='FEATURE_RECIPE_'+'c'*64
            self.jobs.submit(request)
            self.assertEqual(self.jobs._pending(),[request['request_id']])
            self.assertGreater(full.call_count,0)
            full.reset_mock()
            self.assertEqual(self.jobs._pending(),[request['request_id']])
            self.assertGreater(full.call_count,0)  # runnable work is never cached

    def test_idle_full_check_repeats_after_thirty_seconds_and_detects_in_place_history_edit(self):
        rid=self.submit();self.jobs.run_pending_once()
        clock=[100.]
        with patch('runtime.research_jobs.time.monotonic',side_effect=lambda:clock[0]):
            self.assertEqual(self.jobs._pending(),[])
            job=self.jobs._read_job(rid)
            path=self.root/f"storage/catalog/attempts/{job['attempt_id']}/events/RESEVENT_{job['event_sha256']}.json"
            path.write_bytes(b'{}')
            clock[0]=129.
            with patch.object(self.jobs,'_event_snapshot',wraps=self.jobs._event_snapshot) as full:
                self.assertEqual(self.jobs._pending(),[]);self.assertEqual(full.call_count,0)
                clock[0]=131.
                self.assertEqual(self.jobs._pending(),[]);self.assertGreater(full.call_count,0)
            self.assertTrue(self.jobs._incident_path(self.jobs._submission_path(rid)).is_file())

    def test_new_work_does_not_execute_after_historical_corruption_even_during_idle_shortcut(self):
        rid=self.submit();self.jobs.run_pending_once();self.jobs._pending()
        request=intent(mode='TS');request['feature']['id']='FEATURE_RECIPE_'+'d'*64
        self.jobs.submit(request)
        job=self.jobs._read_job(rid)
        path=self.root/f"storage/catalog/attempts/{job['attempt_id']}/events/RESEVENT_{job['event_sha256']}.json"
        path.write_bytes(b'{}');calls=list(self.kernels.calls)
        self.jobs.run_pending_once()
        self.assertEqual(self.kernels.calls,calls)
        self.assertTrue(self.jobs._incident_path(self.jobs._submission_path(request['request_id'])).is_file())
