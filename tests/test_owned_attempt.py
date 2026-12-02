"""Owned execution, external controls and event/projection crash boundaries."""
from contextlib import contextmanager
from copy import deepcopy
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import uuid

from research.contracts import canonical, digest
from research.performance import profiling
from research.store import lock, install_bytes
from runtime.attempt_state import OwnedAttempt, OwnershipLost, AttemptCancelled
from runtime.research_jobs import ResearchJobs
from test_research_runtime import Adapter, KernelSpy, intent, profile


class Crash(BaseException):
    pass


class OwnedAttemptTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve(); (self.root/'config').mkdir()
        (self.root/'config/research_execution.json').write_bytes(canonical(profile()))
        self.adapter = Adapter(); self.kernels = KernelSpy()
        self.jobs = ResearchJobs(self.root, adapter=self.adapter, kernels=self.kernels)
        self.other = ResearchJobs(self.root, adapter=Adapter(), kernels=self.kernels)
        self.addCleanup(self.jobs.close); self.addCleanup(self.other.close)
        self.request = intent(mode='TS'); self.rid = self.request['request_id']
        self.jobs.submit(self.request)

    @contextmanager
    def owned(self):
        with lock(self.root, 'research-executor'):
            with lock(self.root, 'research-writer'):
                job = self.jobs._read_job(self.rid)
                state = OwnedAttempt(self.jobs, job, self.jobs._submission(self.rid))
            self.jobs._owned_execution.attempt = state
            try:
                yield state
            finally:
                state.valid = False
                self.jobs._owned_execution.__dict__.clear()

    def running(self):
        self.jobs._update(self.rid, status='p1', stage='P1')

    def events(self):
        return self.jobs._events(self.rid)

    def test_normal_execution_does_not_replay_during_active_bookkeeping(self):
        observed=[]
        def active():
            state=self.jobs._owned_attempt(self.rid); self.assertIsNotNone(state)
            with (patch.object(self.jobs,'_events',side_effect=AssertionError('active replay')),
                  patch.object(self.jobs,'_event_snapshot',side_effect=AssertionError('active discovery'))):
                for _ in range(5): self.assertFalse(self.jobs._cancelled(self.rid))
                self.jobs._update(self.rid,message='Active progress')
                self.jobs._horizon(self.rid,1,p1_status='running')
            observed.append(state)
        self.adapter.on_prepare=active
        self.jobs.run_pending_once()
        self.assertEqual(self.jobs.get(self.rid)['status'],'succeeded')
        self.assertTrue(observed); self.assertTrue(all(not s.valid for s in observed))
        self.assertIsNone(self.jobs._owned_attempt(self.rid))

    def test_unrelated_history_does_not_increase_control_or_transition_work(self):
        with self.owned():
            counts=[]
            for count in (0,500):
                for i in range(count):
                    folder=self.root/'storage/catalog/attempts'/str(uuid.UUID(int=i+1))/'events'
                    folder.mkdir(parents=True,exist_ok=True)
                    # Malformed unrelated history must not be discovered here;
                    # the ordinary full audit is still responsible for it.
                    (folder/('RESEVENT_'+'a'*64+'.json')).write_text('{bad')
                with profiling() as report, patch.object(self.jobs,'_events',side_effect=AssertionError('archive scan')):
                    for _ in range(10): self.jobs._cancelled(self.rid)
                    self.jobs._update(self.rid,message='Fixed active transition')
                counts.append(report.report()['counters']['attempt.head_paths'])
            self.assertEqual(counts[0],counts[1])
        with self.assertRaises(Exception): self.events()

    def test_external_cancellation_is_verified_and_cannot_be_overwritten(self):
        self.running()
        with self.owned() as state:
            self.other.cancel(self.rid)
            with patch.object(self.jobs,'_events',side_effect=AssertionError('cancellation archive replay')):
                self.assertTrue(self.jobs._cancelled(self.rid))
            with self.assertRaises(AttemptCancelled): self.jobs._update(self.rid,status='succeeded')
            self.jobs._update(self.rid,status='cancelled',stage='cancelled')
            self.assertFalse(state.valid)
        self.assertEqual(self.jobs.get(self.rid)['status'],'cancelled')

    def test_cancel_event_before_projection_is_detected(self):
        self.running()
        with self.owned():
            original=self.jobs._job_path(self.rid).read_bytes()
            def fail_projection(path,data,**kwargs):
                if path==self.jobs._job_path(self.rid): raise OSError('after durable event')
                return install_bytes(path,data,**kwargs)
            with patch('runtime.research_jobs.install_bytes',side_effect=fail_projection):
                with self.assertRaises(OSError): self.other.cancel(self.rid)
            self.assertEqual(self.jobs._job_path(self.rid).read_bytes(),original)
            self.assertTrue(self.jobs._cancelled(self.rid))
            projected=json.loads(self.jobs._job_path(self.rid).read_bytes())
            self.assertTrue(projected['cancel_requested'])

    def test_unexpected_progress_is_not_merged_or_overwritten(self):
        self.running()
        with self.owned() as state:
            self.other._update(self.rid,message='Another actor',progress={'completed':1,'total':5})
            before=self.events()
            with self.assertRaises(OwnershipLost): self.jobs._update(self.rid,message='Stale worker')
            self.assertFalse(state.valid)
            self.assertEqual(self.events(),before)

    def test_new_attempt_ends_old_ownership(self):
        with self.owned():
            self.other.cancel(self.rid); self.other.resume(self.rid)
            with self.assertRaises(OwnershipLost): self.jobs._update(self.rid,status='p1')
        self.assertEqual(self.jobs.get(self.rid)['status'],'queued')

    def test_projection_loss_and_rollback_recover_from_authority(self):
        with self.owned() as state:
            old=self.jobs._job_path(self.rid).read_bytes()
            self.jobs._update(self.rid,message='One step ahead')
            self.jobs._job_path(self.rid).write_bytes(old)
            self.assertEqual(state.current()['message'],'One step ahead')
            self.jobs._job_path(self.rid).unlink()
            self.assertEqual(state.current()['message'],'One step ahead')
            self.assertTrue(self.jobs._job_path(self.rid).is_file())

    def test_head_tampering_with_restored_mtime_is_not_accepted(self):
        with self.owned() as state:
            path=state._paths()[-2]; stamp=path.stat()
            raw=path.read_bytes(); path.write_bytes(raw.replace(b'queued',b'failed',1))
            os.utime(path,ns=(stamp.st_atime_ns,stamp.st_mtime_ns))
            with self.assertRaises(OwnershipLost): state.current()

    def test_quarantine_or_submission_change_invalidates_ownership(self):
        with self.owned() as state:
            state.incident_path.parent.mkdir(parents=True,exist_ok=True)
            state.incident_path.write_text('{}')
            with self.assertRaises(OwnershipLost): state.current()

    def test_wait_ends_context_and_same_attempt_requires_new_verification(self):
        with self.owned() as state:
            attempt=state.attempt
            self.jobs._wait_for_inputs(self.rid,{'id':'synthetic','phase':'P1'})
            self.assertFalse(state.valid)
            with self.assertRaises(OwnershipLost): state.current()
        self.other._update(self.rid,status='queued',stage='inputs_ready')
        with self.owned() as next_state:
            self.assertIsNot(next_state,state); self.assertEqual(next_state.attempt,attempt)

    def test_partial_publication_recovers_without_duplicate_event(self):
        with self.owned() as state:
            def crash(path,data,**kwargs):
                if path==self.jobs._job_path(self.rid): raise OSError('projection unavailable')
                return install_bytes(path,data,**kwargs)
            with patch('runtime.research_jobs.install_bytes',side_effect=crash):
                with self.assertRaises(OwnershipLost): self.jobs._update(self.rid,message='Durable event')
            self.assertFalse(state.valid)
        events=self.events(); self.assertEqual(events[-1]['job']['message'],'Durable event')
        with self.owned() as recovered:
            self.assertEqual(recovered.current()['message'],'Durable event')
        self.assertEqual(self.events(),events)

    def test_abrupt_crash_after_projection_before_memory_recovers(self):
        with self.owned() as state:
            original=state._accept
            with patch.object(state,'_accept',side_effect=Crash()):
                with self.assertRaises(Crash): self.jobs._update(self.rid,message='Already published')
        with self.owned() as recovered:
            self.assertEqual(recovered.current()['message'],'Already published')
        self.assertEqual(len(self.events()),2)

    def test_unexpected_head_during_exception_handler_never_appends_failure(self):
        def interrupt():
            self.other._update(self.rid,message='External actor',progress={'completed':2,'total':5})
            raise RuntimeError('Worker failed after losing its head')
        self.adapter.on_prepare=interrupt
        self.jobs.run_pending_once()
        job=self.jobs.get(self.rid)
        self.assertNotEqual(job['status'],'failed'); self.assertEqual(job['message'],'External actor')
        self.assertEqual(job['progress'],{'completed':2,'total':5})

    def test_direct_unowned_invocation_keeps_verified_path(self):
        with patch.object(self.jobs,'_events',wraps=self.jobs._events) as full:
            self.jobs._run(self.rid)
        self.assertGreater(full.call_count,5)
        self.assertEqual(self.jobs.get(self.rid)['status'],'succeeded')

    def test_cancellation_at_final_publication_cannot_be_lost(self):
        original=self.jobs._update
        def update(rid,**changes):
            if changes.get('status')=='succeeded': self.other.cancel(rid)
            return original(rid,**changes)
        with patch.object(self.jobs,'_update',side_effect=update): self.jobs.run_pending_once()
        self.assertEqual(self.jobs.get(self.rid)['status'],'cancelled')

    def test_cancellation_racing_error_handler_is_not_a_worker_failure(self):
        def interrupt():
            self.other.cancel(self.rid)
            raise RuntimeError('Preparation failed while cancellation arrived')
        self.adapter.on_prepare=interrupt
        self.jobs.run_pending_once()
        self.assertEqual(self.jobs.get(self.rid)['status'],'cancelled')

    def test_real_paired_stored_panel_evidence_is_byte_identical(self):
        from test_stored_panel_admission import StoredPanelAdmissionTests
        fixture=StoredPanelAdmissionTests(methodName='runTest');fixture.setUp()
        try:
            for index,feature in enumerate(fixture.features):
                seed=fixture.base/('owned-seed-'+str(index));shutil.copytree(fixture.root,seed)
                request=fixture.request(feature)
                with fixture.approved_fixture(): ResearchJobs(seed).submit(request)
                evidence=[]
                for role in ('ordinary','owned'):
                    root=fixture.base/(role+'-proof-'+str(index));shutil.copytree(seed,root)
                    jobs=ResearchJobs(root)
                    with fixture.approved_fixture(),lock(root,'research-executor'):
                        (jobs._run_owned if role=='owned' else jobs._run)(request['request_id'])
                    self.assertEqual(jobs.get(request['request_id'])['status'],'succeeded')
                    files={}
                    for folder in ('trial_ledger','admission_ledger','validation_ledger',
                                   'signal_library/relationships','signal_library/research_links',
                                   'research_exposure','trial_artifacts'):
                        for p in (root/'storage/catalog'/folder).rglob('*.json'):
                            files[p.relative_to(root).as_posix()]=p.read_bytes()
                    for p in (root/'storage/payloads').rglob('*'):
                        if p.is_file():files[p.relative_to(root).as_posix()]=p.read_bytes()
                    evidence.append(files)
                self.assertTrue(evidence[0]); self.assertEqual(evidence[0],evidence[1])
        finally:fixture.doCleanups()


if __name__=='__main__': unittest.main()
