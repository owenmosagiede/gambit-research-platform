"""Operational authorization proof reuses verified metadata, never worker trust."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from research.contracts import ref, digest
from research.store import read_json
from data.shared_inputs.contracts import descriptor, key_for
from runtime.worker_pool_registry import PoolConflict
from services.worker_pool_authority import publication_authorizer, AuthorityChanged
import test_worker_pool_mutations as mutation_fixtures


class AuthorityTests(unittest.TestCase):
    def setUp(self):
        # Real native request/event records in an isolated source. The injected
        # policy below tests the proof layer; production uses unchanged Planner.
        mutation_fixtures.MutationTests.setUp(self)
        self.jobs.actual = self.jobs._submission(self.rid)['implementation']
        self.desc = descriptor('isolated_authority_proof', {'phase': 'P1'}, self.jobs.actual)
        original = self.jobs._submission(self.rid)
        task_id = self.registry.add_task(kind='preparation', artifact_key=key_for(self.desc), attempt_id='authority-build',
            body={'descriptor': self.desc, 'authorities': [{'request_id': self.rid,
                'submission_sha256': original['record_sha256']}]})
        self.task = self.registry.task(task_id)
        self.path = self.root/'config/isolated_authority.json'; self.path.write_text('{"admitted":true}')
        self.calls = 0

    def authorize(self, proxy, task, desc):
        self.calls += 1
        first = proxy._read_job(self.rid); first['status'] = 'mutated private copy'
        self.assertNotEqual(proxy._read_job(self.rid)['status'], first['status'])
        self.assertEqual(proxy._submission(self.rid)['request_id'], self.rid)
        if not read_json(self.path)['admitted']: raise PoolConflict('Not admitted in isolated policy')
        return ['verified']

    def proof(self):
        return publication_authorizer(self.native, self.task, self.desc, authorize=self.authorize)

    def test_guarded_rechecks_do_not_replay_history_hashes_or_policy(self):
        original = self.jobs._read_job
        with patch.object(self.jobs, '_read_job', wraps=original) as heads:
            checked = self.proof()
            self.assertEqual(heads.call_count, 1)
        with patch.object(self.jobs, '_read_job', side_effect=AssertionError('History replay inside publication fence')), \
             patch('research.store.read_json', side_effect=AssertionError('JSON/hash verification inside publication fence')):
            with self.native._writer(), self.registry.guard():
                self.assertEqual(checked(self.task, self.desc), ['verified'])
                self.assertEqual(checked(self.task, self.desc), ['verified'])
        self.assertEqual(self.calls, 1)
        self.assertLess(checked.witness_count, 20)

    def test_cancel_changed_record_and_another_task_invalidate_the_proof(self):
        checked = self.proof()
        other = deepcopy(self.task); other['attempt_id'] = 'other'
        with self.assertRaisesRegex(PoolConflict, 'another task'): checked(other, self.desc)
        self.path.write_text('{"admitted":false}')
        with self.assertRaisesRegex(PoolConflict, 'authority changed') as changed: checked(self.task, self.desc)
        self.assertNotIsInstance(changed.exception, AuthorityChanged)
        self.path.write_text('{"admitted":true}')
        checked = self.proof(); self.jobs.cancel(self.rid)
        with self.assertRaisesRegex(AuthorityChanged, 'authority changed'): checked(self.task, self.desc)

    def test_existing_orphan_native_head_is_not_blinded_by_projection(self):
        original_install = __import__('runtime.research_jobs', fromlist=['install_bytes']).install_bytes
        class InjectedDeath(BaseException): pass
        def install(path, data, **kw):
            if kw.get('mutable'): raise InjectedDeath()
            return original_install(path, data, **kw)
        with patch('runtime.research_jobs.install_bytes', side_effect=install), self.assertRaises(InjectedDeath):
            self.jobs._update(self.rid, message='Unprojected authoritative change')
        with self.assertRaisesRegex(AuthorityChanged, 'projection trails'):
            self.proof()

    def test_immutable_native_admission_is_witnessed_without_caching_labels(self):
        self.jobs._run(self.rid); finished = self.jobs._read_job(self.rid)
        link = self.jobs.store.resolve('link', finished['results'][0]); binding = link['body']['admission_results'][0]
        def native_policy(proxy, task, desc):
            proxy._read_job(self.rid)
            value = self.jobs.store.resolve('admission', binding)
            self.assertEqual(value['body']['decision'], 'admitted')
            return [ref(value)]
        checked = publication_authorizer(self.native, self.task, self.desc, authorize=native_policy)
        path = self.jobs.store.path('admission', binding['id']); path.write_bytes(path.read_bytes()+b' ')
        with self.assertRaisesRegex(PoolConflict, 'authority changed') as changed: checked(self.task, self.desc)
        self.assertNotIsInstance(changed.exception, AuthorityChanged)

    def test_event_append_invalidates_even_if_job_projection_is_unchanged(self):
        checked = self.proof()
        head = self.jobs._read_job(self.rid)
        events = self.root/'storage/catalog/attempts'/head['attempt_id']/'events'
        (events/'unexpected.json').write_text('{}')
        with self.assertRaises(AuthorityChanged): checked(self.task, self.desc)

    def test_compatible_requesters_share_one_verified_history_snapshot(self):
        request = mutation_fixtures.intent(mode='TS')
        request['feature']['id'] = 'FEATURE_RECIPE_'+'b'*64
        self.jobs.submit(request)
        original = self.jobs._submission(request['request_id'])
        task = deepcopy(self.task)
        task['body']['authorities'].append({'request_id': request['request_id'],
            'submission_sha256': original['record_sha256']})
        with patch.object(self.jobs.event_history, 'snapshot_many', wraps=self.jobs.event_history.snapshot_many) as snapshots, \
             patch.object(self.jobs, '_event_snapshot', side_effect=AssertionError('Reparsed global native JSON history')), \
             patch.object(self.jobs, '_read_job', wraps=self.jobs._read_job) as heads:
            checked = publication_authorizer(self.native, task, self.desc, authorize=self.authorize)
        self.assertEqual(snapshots.call_count, 1)
        self.assertEqual(heads.call_count, 2)
        self.jobs.cancel(request['request_id'])
        with self.assertRaises(AuthorityChanged): checked(task, self.desc)

    def test_router_fallback_retains_full_native_authoritative_reader(self):
        with patch.object(self.jobs.event_history, 'snapshot_many', return_value=None), \
             patch.object(self.jobs, '_event_snapshot', wraps=self.jobs._event_snapshot) as full:
            checked = self.proof()
        self.assertEqual(full.call_count, 1)
        self.assertEqual(checked(self.task, self.desc), ['verified'])

    def test_malformed_unselected_append_is_not_ignored_after_routing_reuse(self):
        from research.contracts import ResearchError
        self.proof()
        directory = self.root/'storage/catalog/attempts/unselected-attempt/events'; directory.mkdir(parents=True)
        (directory/('RESEVENT_'+'c'*64+'.json')).write_bytes(b'{broken')
        with self.assertRaisesRegex(ResearchError, 'Unreadable execution event'): self.proof()

    def test_cancellation_after_routing_scan_invalidates_captured_head(self):
        scan = self.jobs.event_history.snapshot_many
        def cancelled(ids):
            result = scan(ids)
            self.jobs.cancel(self.rid)
            return result
        with patch.object(self.jobs.event_history, 'snapshot_many', side_effect=cancelled):
            with self.assertRaises(AuthorityChanged): self.proof()

    def test_default_policy_rechecks_real_p2_admission_only_before_guard(self):
        from runtime.research_jobs import ResearchJobs
        from data.shared_inputs import series, targets
        from services.worker_pool_native import NativeBroker
        class CompletePlan(mutation_fixtures.NativeAdapter):
            def resolve_plan(self, root, selection, spec):
                plan = super().resolve_plan(root, selection, spec)
                plan['batch_policy'] = {'id': 'ISOLATED_BATCH'}
                plan['knowledge_cutoff'] = {'id': 'ISOLATED_CUTOFF'}
                plan['members'][0]['price_snapshot'] = {'id': 'ISOLATED_PRICE_SNAPSHOT'}
                plan.pop('plan_id'); plan['plan_id'] = 'RESEARCH_PLAN_'+digest(plan)
                return plan
        source = self.root/'p2-proof'; (source/'config').mkdir(parents=True)
        (source/'config/research_execution.json').write_text(json.dumps(mutation_fixtures.profile()))
        jobs = ResearchJobs(source, adapter=CompletePlan()); self.addCleanup(jobs.close)
        request = mutation_fixtures.intent(mode='TS'); jobs.submit(request); jobs._run(request['request_id'])
        original = jobs._submission(request['request_id']); jobs.actual = original['implementation']
        plan = original['frozen_plan']; requirement = targets.requirements(plan, 'P2', [1])[0]
        desc = series.price_descriptor(series._base(requirement), jobs.actual)
        native = NativeBroker(jobs, self.registry, self.broker)
        tid = self.registry.add_task(kind='preparation', artifact_key=key_for(desc), attempt_id='p2-proof',
            body={'descriptor': desc, 'authorities': [{'request_id': request['request_id'],
                'submission_sha256': original['record_sha256'], 'requirement': requirement, 'admission': None}]})
        task = self.registry.task(tid)
        checked = publication_authorizer(native, task, desc)
        with patch('runtime.input_preparation.validate_admission', side_effect=AssertionError('Admission replay inside fence')), \
             patch.object(jobs, '_read_job', side_effect=AssertionError('History replay inside fence')):
            with native._writer(), self.registry.guard():
                self.assertEqual(checked(task, desc)[0]['plan'], plan)
        link = jobs.store.resolve('link', jobs._read_job(request['request_id'])['results'][0])
        binding = link['body']['admission_results'][0]
        path = jobs.store.path('admission', binding['id']); path.write_bytes(path.read_bytes()+b' ')
        with self.assertRaises(PoolConflict) as changed: checked(task, desc)
        self.assertNotIsInstance(changed.exception, AuthorityChanged)


if __name__ == '__main__': unittest.main()
