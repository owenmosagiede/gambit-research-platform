"""Native immutable evidence, strict projection mutations and event crash recovery."""
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from research.contracts import digest, ref, DISCOVERY_DIRECTION
from research.store import lock
from runtime.research_jobs import ResearchJobs, implementation
from runtime.worker_pool_registry import Registry, PoolConflict, canonical
from runtime.worker_pool_broker import Broker, mutation_id
from services.worker_pool_native import NativeBroker
from services import worker_pool_mutations as mutations
from test_research_runtime import Adapter, KernelSpy, intent, profile


class NativeAdapter(Adapter):
    def resolve_plan(self, root, selection, spec):
        plan = super().resolve_plan(root, selection, spec)
        plan['horizons'] = [1, 7]
        if selection['target_family'] == 'total_return':
            plan['paired_returns'] = {'families': ['price_return', 'total_return'],
                'total_targets': deepcopy(plan['members'][0]['targets']),
                'funding_model': {'id': 'ISOLATED_MODEL'}, 'funding_snapshot': {'id': 'ISOLATED_RATES'},
                'selection_rule': 'report_both_no_best_target_selection_v1'}
        plan.pop('plan_id')
        plan['plan_id'] = 'RESEARCH_PLAN_'+digest(plan)
        return plan


class MutationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve(); (self.root/'config').mkdir()
        (self.root/'config/research_execution.json').write_text(json.dumps(profile()))
        actual = implementation()
        for item in (patch('runtime.research_jobs.implementation', return_value=actual),
                     patch.dict('os.environ', GAMBIT_SHARED_INPUTS_DIR='')):
            item.start(); self.addCleanup(item.stop)
        self.jobs = ResearchJobs(self.root, adapter=NativeAdapter()); self.addCleanup(self.jobs.close)
        self.request = intent(mode='TS'); self.jobs.submit(self.request)
        self.rid = self.request['request_id']
        self.registry = Registry(self.root); self.registry.start_coordinator(host_boot_id='fixture-boot')
        self.registry.register_worker('worker', 'session', implementation=actual,
            host_boot_id='fixture-boot', process_identity={'pid': 1, 'start': 'fixture'})
        self.registry.set_mode('running')
        self.broker = Broker(self.registry, worker_staging={})
        self.native = NativeBroker(self.jobs, self.registry, self.broker)

    def task(self, phase='P1'):
        original = self.jobs._submission(self.rid); job = self.jobs._read_job(self.rid)
        task = self.registry.add_task(kind='research', request_id=self.rid, phase=phase,
            attempt_id=job['attempt_id'], body={'submission_sha256': original['record_sha256']})
        return self.registry.task(task)

    def validate(self, operation, payload, task=None, **kw):
        return mutations.validate(self.native, operation, dict(request_id=self.rid, **payload), task or self.task(), **kw)

    def apply(self, operation, payload, task, proof, intent='COMMIT_fixture'):
        with lock(self.root, 'research-writer'), self.registry.guard():
            return mutations.apply(self.native, operation, dict(request_id=self.rid, **payload), task, intent, proof)

    def completed_science(self):
        self.jobs._run(self.rid)
        job = self.jobs._read_job(self.rid)
        self.assertEqual(job['status'], 'succeeded', job)
        return job

    def test_forged_success_without_native_closures_is_rejected(self):
        with self.assertRaisesRegex(PoolConflict, 'complete native phase closure'):
            self.validate('update', {'changes': {'status': 'succeeded', 'stage': 'complete'}})
        self.assertEqual(self.jobs._read_job(self.rid)['status'], 'queued')

    def test_frozen_identity_foreign_phase_and_arbitrary_checkpoint_fields_denied(self):
        for field in ('request_id', 'attempt_id', 'intent', 'implementation', 'cancel_requested', 'sequence', 'pool_commit_intent'):
            with self.subTest(field=field), self.assertRaisesRegex(PoolConflict, 'frozen/native-owned'):
                self.validate('update', {'changes': {field: 'forged'}})
        with self.assertRaisesRegex(PoolConflict, 'P1 task cannot enter P2'):
            self.validate('update', {'changes': {'status': 'p2'}})
        with self.assertRaisesRegex(PoolConflict, 'P1 task cannot enter P2 preparation'):
            self.validate('update', {'changes': {'status': 'preparing', 'stage': 'P2 preparation'}})
        with self.assertRaisesRegex(PoolConflict, 'Unknown native mutation payload'):
            self.validate('checkpoint', {'arbitrary': 'state'})
        with self.assertRaisesRegex(PoolConflict, 'terminal label'):
            self.validate('horizon', {'horizon': 1, 'changes': {'p2_status': 'VALIDATED'}})

    def test_foreign_links_and_frozen_mode_are_not_projection_authority(self):
        foreign = intent(mode='TS'); foreign['feature']['id'] = 'FEATURE_RECIPE_'+'b'*64
        self.jobs.submit(foreign); self.jobs._run(foreign['request_id'])
        links = self.jobs._read_job(foreign['request_id'])['results']
        with self.assertRaises(PoolConflict): self.validate('update', {'changes': {'results': links}})
        with self.assertRaisesRegex(PoolConflict, 'frozen mode'):
            self.validate('update', {'changes': {'mode': 'CS'}})

    def test_native_complete_success_and_lost_ack_preserve_exact_event(self):
        finished = self.completed_science()
        self.jobs._update(self.rid, status='p2', stage='P2')
        task = self.task('P2'); payload = {'changes': {'status': 'succeeded', 'stage': 'complete', 'results': finished['results']}}
        proof = self.validate('update', payload, task, intent_id='COMMIT_success')
        result = self.apply('update', payload, task, proof, 'COMMIT_success')
        head = self.jobs._read_job(self.rid); raw = self.jobs._job_path(self.rid).read_bytes()
        self.assertEqual(head['pool_commit_intent'], 'COMMIT_success')
        recovered = self.validate('update', payload, task, intent_id='COMMIT_success', recovery=True)
        second = self.apply('update', payload, task, recovered, 'COMMIT_success')
        self.assertEqual(self.jobs._job_path(self.rid).read_bytes(), raw)
        self.assertEqual(result, second)

    def test_projection_recovery_reuses_original_orphan_event(self):
        task = self.task(); payload = {'changes': {'status': 'resolving', 'stage': 'preflight', 'message': 'Native metadata'}}
        proof = self.validate('update', payload, task, intent_id='COMMIT_orphan')
        original_install = __import__('runtime.research_jobs', fromlist=['install_bytes']).install_bytes
        class InjectedDeath(BaseException): pass
        def install(path, data, **kw):
            if kw.get('mutable') and path == self.jobs._job_path(self.rid): raise InjectedDeath()
            return original_install(path, data, **kw)
        before = self.jobs._read_job(self.rid)
        with patch('runtime.research_jobs.install_bytes', side_effect=install), self.assertRaises(InjectedDeath):
            self.apply('update', payload, task, proof, 'COMMIT_orphan')
        self.assertEqual(json.loads(self.jobs._job_path(self.rid).read_bytes()), before)
        folder = self.root/'storage/catalog/attempts'/before['attempt_id']/'events'
        events = {p.name: p.read_bytes() for p in folder.iterdir()}
        recovered = self.validate('update', payload, task, intent_id='COMMIT_orphan', recovery=True)
        self.assertIsNotNone(recovered['orphan'])
        self.apply('update', payload, task, recovered, 'COMMIT_orphan')
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, events)
        self.assertEqual(self.jobs._read_job(self.rid)['sequence'], before['sequence']+1)

    def test_cancel_or_terminal_success_cannot_be_rewritten_by_worker(self):
        task = self.task(); self.jobs.cancel(self.rid)
        with self.assertRaisesRegex(PoolConflict, 'Terminal native jobs'):
            self.validate('update', {'changes': {'status': 'succeeded'}}, task)
        proof = self.validate('update', {'changes': {'status': 'cancelled', 'stage': 'cancelled'}}, task)
        raw = self.jobs._job_path(self.rid).read_bytes()
        self.apply('update', {'changes': {'status': 'cancelled', 'stage': 'cancelled'}}, task, proof)
        self.assertEqual(self.jobs._job_path(self.rid).read_bytes(), raw)

    def test_horizon_directions_and_terminal_labels_come_from_native_records(self):
        finished = self.completed_science()
        self.jobs._update(self.rid, status='p2', stage='P2')
        task = self.task('P2')
        with self.assertRaisesRegex(PoolConflict, 'Projected direction'):
            self.validate('horizon', {'horizon': 1, 'changes': {'discovery_direction': 'NEGATIVE'}}, task)
        # Existing terminal labels are preserved when an unpaired replay asks
        # to redisplay pending before finding its saved P2 branch.
        proof = self.validate('horizon', {'horizon': 1, 'changes': {'p2_status': 'pending'}}, task)
        result = self.apply('horizon', {'horizon': 1, 'changes': {'p2_status': 'pending'}}, task, proof)
        self.assertEqual(result['job']['horizons'], finished['horizons'])
        raw = self.jobs._job_path(self.rid).read_bytes()
        proof = self.validate('update', {'changes': {'message': 'changed outside proof'}}, task)
        self.jobs._update(self.rid, message='Concurrent cancellation/projection event')
        with self.assertRaises(PoolConflict):
            self.apply('update', {'changes': {'message': 'changed outside proof'}}, task, proof)
        self.assertNotEqual(self.jobs._job_path(self.rid).read_bytes(), raw)

    def test_committed_own_link_authorizes_horizon_before_results_projection(self):
        finished = self.completed_science()
        # Freeze a discovery-only link from the same original immutable P1.
        full = self.jobs.store.resolve('link', finished['results'][0]); body = full['body']
        first = self.jobs.store.resolve('trial', body['trial_results'][0])
        admission = self.jobs.store.resolve('admission', body['admission_results'][0])
        relation = self.jobs.store.resolve('relationship', body['relationship'])
        first_link = self.jobs._link(relation, first, admission)
        horizons = [{'horizon': h, 'p1_status': 'pending', 'p2_status': 'pending'} for h in (1, 7)]
        self.jobs._update(self.rid, status='p1', results=[], horizons=horizons, progress={'completed': 0, 'total': 2})
        task = self.task('P1')
        acknowledgement = {'native': {'native_kind': 'research_record', 'references': [ref(first_link)]}}
        with self.registry.guard() as guard:
            guard.connection.execute('INSERT INTO commit_intents VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                ('COMMIT_native_link', task['id'], 99, self.registry.epoch, 'publish_files', canonical({'claim': {'attempt_id': task['attempt_id']}}), 'null',
                 'committed', canonical(acknowledgement), None, 1, 1))
        payload = {'horizon': 1, 'changes': {'p1_status': first['body']['admission'], 'p2_status': 'pending'}}
        proof = self.validate('horizon', payload, task)
        result = self.apply('horizon', payload, task, proof)
        self.assertEqual(result['job']['horizons'][0]['p1_status'], first['body']['admission'])
        self.assertEqual(result['job']['results'], [])

    def test_native_broker_guarded_delivery_and_reconciliation_ack_once(self):
        task = self.task(); claim = self.registry.claim('worker', 'session', task['id'])
        payload = {'request_id': self.rid, 'changes': {'status': 'resolving', 'stage': 'preflight'}, 'expected_checkpoint': None}
        first = self.native.handle('update', payload, claim)
        self.assertEqual(self.native.handle('update', payload, claim), first)
        sequence = first['job']['sequence']
        class InjectedDeath(BaseException): pass
        def die(point, detail):
            if point == 'acknowledgement_written': raise InjectedDeath()
        self.broker.crash_hook = die
        payload = {'request_id': self.rid, 'changes': {'message': 'Accepted before restart'}, 'expected_checkpoint': first['checkpoint']}
        with self.assertRaises(InjectedDeath): self.native.handle('update', payload, claim)
        fresh = Registry(self.root); fresh.start_coordinator(host_boot_id='new-boot')
        broker = Broker(fresh, worker_staging={}); native = NativeBroker(self.jobs, fresh, broker)
        recovered = native.reconcile()
        self.assertEqual([row['state'] for row in recovered], ['committed'])
        self.assertEqual(self.jobs._read_job(self.rid)['sequence'], sequence+1)
        self.assertEqual(native.reconcile(), [])

    def test_orphan_other_event_invalidates_proof_even_when_projection_is_unchanged(self):
        task = self.task(); payload = {'changes': {'status': 'resolving', 'stage': 'preflight'}}
        proof = self.validate('update', payload, task, intent_id='COMMIT_ours')
        original_install = __import__('runtime.research_jobs', fromlist=['install_bytes']).install_bytes
        class InjectedDeath(BaseException): pass
        def install(path, data, **kw):
            if kw.get('mutable'): raise InjectedDeath()
            return original_install(path, data, **kw)
        with patch('runtime.research_jobs.install_bytes', side_effect=install), self.assertRaises(InjectedDeath):
            self.jobs._update(self.rid, message='External event interrupted before projection')
        with self.assertRaisesRegex(PoolConflict, 'event generation changed'):
            self.apply('update', payload, task, proof, 'COMMIT_ours')

    def test_sample_access_uses_own_admission_and_is_idempotent(self):
        self.completed_science(); self.jobs._update(self.rid, status='p2', stage='P2')
        task = self.task('P2'); original = self.jobs._submission(self.rid)
        payload = {'phase': 'P2', 'horizon': 1, 'plan': original['frozen_plan'], 'direction_binding': None}
        proof = self.validate('sample_access', payload, task, intent_id='COMMIT_access')
        exposure = Path(proof['exposure']['path']); before = exposure.read_bytes()
        self.apply('sample_access', payload, task, proof, 'COMMIT_access')
        second = self.validate('sample_access', payload, task, intent_id='COMMIT_access', recovery=True)
        self.apply('sample_access', payload, task, second, 'COMMIT_access')
        self.assertEqual(exposure.read_bytes(), before)
        bad = dict(payload, horizon=21)
        with self.assertRaisesRegex(PoolConflict, 'frozen own phase'):
            self.validate('sample_access', bad, task)

    def test_sample_access_before_complete_p1_does_not_call_admission_or_open_values(self):
        task = self.task('P2'); original = self.jobs._submission(self.rid)
        with patch('runtime.input_preparation.validate_admission', side_effect=AssertionError('Admission read before own barrier')):
            with self.assertRaisesRegex(PoolConflict, 'complete own P1 barrier'):
                self.validate('sample_access', {'phase': 'P2', 'horizon': 1,
                    'plan': original['frozen_plan'], 'direction_binding': None}, task)

    def test_paired_initial_projection_and_p2_family_states_preserve_native_p1(self):
        paired = intent(mode='TS', direction=DISCOVERY_DIRECTION); paired['target_family'] = 'total_return'
        self.jobs.submit(paired); self.rid = paired['request_id']
        task = self.task('P1')
        payload = {'changes': {'status': 'resolving', 'stage': 'preflight'}}
        proof = self.validate('update', payload, task)
        result = self.apply('update', payload, task, proof)
        self.assertTrue(all(set(row['paired_targets']) == {'price_return','total_return'} for row in result['job']['horizons']))
        self.jobs.kernels = KernelSpy()
        with patch('data.shared_inputs.configured', return_value=True), \
             patch('runtime.input_preparation.request', side_effect=lambda *a, **kw: {'id': 'isolated', 'phase': kw['phase'], 'horizons': kw['horizons']}), \
             patch('runtime.input_preparation.status', return_value={'state': 'ready'}), \
             patch('research.paired_returns.branch_data', side_effect=lambda root, plan, data, *a: deepcopy(data)):
            self.jobs._run(self.rid, phase='P1')
        current = self.jobs._read_job(self.rid)
        self.assertEqual(current['status'], 'p1', current)
        task = self.task('P2'); horizons = deepcopy(current['horizons'])
        horizons[0]['paired_targets']['price_return']['p2_status'] = 'running'
        horizons[0]['p2_status'] = 'running'
        payload = {'changes': {'status': 'p2', 'horizons': horizons}}
        proof = self.validate('update', payload, task)
        result = self.apply('update', payload, task, proof)
        self.assertEqual(result['job']['horizons'][0]['paired_targets']['price_return']['p1_status'], 'admitted')
        self.assertEqual(result['job']['horizons'][0]['paired_targets']['total_return']['p2_status'], 'pending')

    def link_ack_gap(self):
        finished = self.completed_science(); links = []
        for binding in finished['results']:
            full = self.jobs.store.resolve('link', binding); body = full['body']
            links.append(self.jobs._link(self.jobs.store.resolve('relationship', body['relationship']),
                self.jobs.store.resolve('trial', body['trial_results'][0]),
                self.jobs.store.resolve('admission', body['admission_results'][0])))
        horizons = [{'horizon': h, 'p1_status': 'pending', 'p2_status': 'pending'} for h in (1, 7)]
        self.jobs._update(self.rid, status='p1', stage='P1', results=[], horizons=horizons,
                          progress={'completed': 0, 'total': 2})
        task = self.task('P1')
        acknowledgement = {'native': {'native_kind': 'research_record', 'references': [ref(link) for link in links]}}
        with self.registry.guard() as guard:
            guard.connection.execute('INSERT INTO commit_intents VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                ('COMMIT_gap', task['id'], 99, self.registry.epoch, 'publish_files',
                 canonical({'claim': {'attempt_id': task['attempt_id']}}), 'null', 'committed',
                 canonical(acknowledgement), None, 1, 1))
        return task, links

    def test_recover_link_ack_gap_without_discovery_load_or_kernel(self):
        task, links = self.link_ack_gap(); self.registry.set_mode('paused')
        before = self.jobs._read_job(self.rid)
        science = {link['id']: self.jobs.store.path('link', link['id']).read_bytes() for link in links}
        with patch.object(self.jobs.adapter, 'load_phase', side_effect=AssertionError('Recovery reloaded P1')), \
             patch.object(self.jobs, '_kernel', side_effect=AssertionError('Recovery repeated science')):
            receipts = mutations.recover_native_projections(self.native)
        self.assertEqual(len(receipts), 1)
        current = self.jobs._read_job(self.rid)
        self.assertEqual(current['results'], [ref(link) for link in links])
        self.assertEqual(current['sequence'], before['sequence']+1)
        self.assertEqual(mutations.recover_native_projections(self.native), [])
        self.assertEqual({link['id']: self.jobs.store.path('link', link['id']).read_bytes() for link in links}, science)
        self.assertEqual(self.registry.task(task['id'])['checkpoint']['job']['event_sha256'], current['event_sha256'])

    def test_recovery_never_promotes_other_attempt_or_terminal_failed_job(self):
        task, links = self.link_ack_gap(); self.registry.set_mode('paused')
        with self.registry.guard() as guard:
            guard.connection.execute("UPDATE commit_intents SET proposal=? WHERE id='COMMIT_gap'",
                                     (canonical({'claim': {'attempt_id': 'other-native-attempt'}}),))
        self.assertEqual(mutations.recover_native_projections(self.native), [])
        self.jobs._update(self.rid, status='failed', stage='failed', message='Preserved original failure')
        raw = self.jobs._job_path(self.rid).read_bytes()
        self.assertEqual(mutations.recover_native_projections(self.native), [])
        self.assertEqual(self.jobs._job_path(self.rid).read_bytes(), raw)

    def test_scoped_ended_claim_recovery_preserves_other_live_work(self):
        task, links = self.link_ack_gap(); claim = self.registry.claim('worker', 'session', task['id'])
        other = self.registry.add_task(kind='research', request_id='other', phase='P1', attempt_id='other-attempt')
        identity = self.registry.worker('worker')['body']['process_identity']
        with patch('services.worker_pool_os.same_process', return_value=True):
            with self.assertRaisesRegex(PoolConflict, 'registered ended process'):
                mutations.recover_native_projections(self.native, task_ids=[task['id']], claim=claim, process_identity=identity)
        with patch('services.worker_pool_os.same_process', return_value=False):
            receipts = mutations.recover_native_projections(self.native, task_ids=[task['id']], claim=claim, process_identity=identity)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(self.registry.mode(), 'running')
        self.assertEqual(self.registry.task(other)['state'], 'ready')
        self.assertEqual(self.jobs._read_job(self.rid)['results'], [ref(link) for link in links])

    def test_recovery_job_append_before_registry_commit_repairs_checkpoint_only(self):
        from runtime.worker_pool_registry import Guard
        task, links = self.link_ack_gap(); self.registry.set_mode('paused')
        class InjectedDeath(BaseException): pass
        with patch.object(Guard, 'checkpoint', side_effect=InjectedDeath()), self.assertRaises(InjectedDeath):
            mutations.recover_native_projections(self.native)
        current = self.jobs._read_job(self.rid); raw = self.jobs._job_path(self.rid).read_bytes()
        self.assertIsNone(self.registry.task(task['id'])['checkpoint'])
        receipts = mutations.recover_native_projections(self.native)
        self.assertEqual(len(receipts), 1); self.assertTrue(receipts[0]['reused_original_event'])
        self.assertEqual(self.jobs._job_path(self.rid).read_bytes(), raw)
        self.assertEqual(self.registry.task(task['id'])['checkpoint']['job']['event_sha256'], current['event_sha256'])
        self.assertEqual(mutations.recover_native_projections(self.native), [])

    def test_prior_orphan_head_cannot_be_forked_by_a_new_worker_mutation(self):
        task = self.task(); original_install = __import__('runtime.research_jobs', fromlist=['install_bytes']).install_bytes
        class InjectedDeath(BaseException): pass
        def install(path, data, **kw):
            if kw.get('mutable'): raise InjectedDeath()
            return original_install(path, data, **kw)
        with patch('runtime.research_jobs.install_bytes', side_effect=install), self.assertRaises(InjectedDeath):
            self.jobs._update(self.rid, message='Authoritative event awaiting projection')
        with self.assertRaisesRegex(PoolConflict, 'behind its authoritative event head'):
            self.validate('update', {'changes': {'status': 'resolving'}} , task)


if __name__ == '__main__': unittest.main()
