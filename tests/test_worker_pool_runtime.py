"""Pool phase planning, retained resource limits and explicit recovery controls."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import os
import threading
import time
import unittest
from unittest.mock import patch

from runtime.worker_pool_registry import Registry, PoolConflict
from services.worker_pool_config import PoolConfig, require_legacy_ownership
from services.worker_pool_budget import PrivateBudget, StageBudgetExceeded, StageCredits
from services.worker_pool import PoolResearchJobs


class OperationalPoolTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve(); self.registry = Registry(self.root)
        self.registry.start_coordinator(host_boot_id='host', session_id='old', process_identity={'pid': 1})

    def test_default_is_opt_in_and_persistent_resume_flag_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'disabled'): PoolConfig.from_environment({})
        self.assertEqual(PoolConfig.from_environment({'GAMBIT_WORKER_POOL_ENABLED': '1'}).workers, 1)
        with self.assertRaisesRegex(ValueError, 'one-shot'):
            PoolConfig.from_environment({'GAMBIT_WORKER_POOL_ENABLED': '1', 'GAMBIT_WORKER_POOL_RESUME_RECONCILED': '1'})
        for count in (-1, 21):
            with self.assertRaises(ValueError): PoolConfig(workers=count)

    def test_disabling_pool_does_not_handoff_unfinished_native_phase(self):
        task = self.registry.add_task(kind='research', request_id='request', phase='P1', attempt_id='attempt')
        with self.assertRaisesRegex(RuntimeError, 'Unfinished pool'): require_legacy_ownership(self.root)
        self.registry.cancel(task)
        require_legacy_ownership(self.root)

    def test_private_budget_reserves_before_write_and_never_truncates(self):
        budget = PrivateBudget(100); budget.reserve(60)
        with self.assertRaises(StageBudgetExceeded): budget.reserve(41)
        self.assertEqual(budget.used, 60)
        budget.release(60); self.assertEqual(budget.used, 0)

    def test_global_staging_capacity_keeps_failed_evidence_charged(self):
        workers = self.root/'private'; broker = self.root/'broker'; workers.mkdir(); broker.mkdir()
        session = workers/'session'; session.mkdir(); first = session/'one'; first.mkdir()
        credits = StageCredits(workers, broker, self.registry, maximum=100, workers=2)
        self.assertEqual(credits.reserve('first', first), 16)
        second = session/'two'; second.mkdir(); self.assertEqual(credits.reserve('second', second), 16)
        failed = first/'failed'; failed.write_bytes(b'x' * 12)
        credits.release('first')
        third = session/'three'; third.mkdir()
        self.assertEqual(credits.reserve('third', third), 13)
        self.assertEqual(failed.read_bytes(), b'x' * 12)
        self.assertEqual(credits.snapshot()['retained_uncommitted_bytes'], 12)
        self.assertLessEqual(credits.snapshot()['reserved_bytes'] + 12, 100)

    def test_successful_diagnostic_does_not_permanently_consume_the_only_slot(self):
        workers = self.root/'private'; broker = self.root/'broker'; workers.mkdir(); broker.mkdir()
        session = workers/'session'; session.mkdir(); first = session/'first'; first.mkdir()
        credits = StageCredits(workers, broker, self.registry, maximum=120, workers=1)
        self.assertEqual(credits.reserve('slot', first), 40)
        (first/'performance-diagnostic').write_bytes(b'x' * 12)
        credits.release('slot')
        next_stage = session/'next'; next_stage.mkdir()
        self.assertEqual(credits.reserve('slot', next_stage), 36)
        snapshot = credits.snapshot()
        self.assertEqual(snapshot['retained_uncommitted_bytes'], 12)
        self.assertEqual(snapshot['reserved_bytes'] + snapshot['retained_uncommitted_bytes'], 120)

    def test_failed_seal_from_old_session_of_same_slot_remains_charged(self):
        workers = self.root/'private'; broker = self.root/'broker'; workers.mkdir(); broker.mkdir()
        session = workers/'coordinator'; session.mkdir(); current = session/'new-session'; current.mkdir()
        seal = broker/'SEALED_old'; seal.mkdir(); (seal/'proposal').write_bytes(b'x' * 20)
        credits = StageCredits(workers, broker, self.registry, maximum=100, workers=2)
        with patch.object(self.registry, 'sealed_states', return_value={'SEALED_old': {
                'state': 'blocked', 'worker_id': 'slot', 'session_id': 'old-session'}}):
            self.assertEqual(credits.reserve('slot', current), 16)
            self.assertEqual(credits.snapshot()['retained_uncommitted_bytes'], 20)
            self.assertEqual(credits.snapshot()['available_bytes'], 32)

    def coordinator(self):
        self.registry.register_worker('old-worker', 'old-session', implementation={'pin': 'old'},
            host_boot_id='host', process_identity={'pid': 123, 'start_ticks': 1, 'host_boot_id': 'host'})
        self.registry.set_mode('running')
        task = self.registry.add_task(kind='research', request_id='request', phase='P1', attempt_id='attempt')
        self.registry.claim('old-worker', 'old-session', task)
        fresh = Registry(self.root); epoch = fresh.start_coordinator(host_boot_id='host', session_id='fresh')
        jobs = PoolResearchJobs.__new__(PoolResearchJobs)
        jobs.root = self.root; jobs.registry = fresh; jobs.epoch = epoch; jobs.coordinator_session = 'fresh'
        jobs._control_lock = threading.RLock(); jobs._active_pool = {}; jobs._draining = False
        jobs._reconciliation = None; jobs._execution_lease = None; jobs._paused_reason = 'restart'
        jobs.config = PoolConfig(workers=1); jobs.wake = threading.Event()
        jobs.native = SimpleNamespace(reconcile=lambda: [])
        self.addCleanup(jobs._release_execution)
        return jobs, task

    def test_live_old_process_blocks_reconciliation_and_capacity_reuse(self):
        jobs, task = self.coordinator()
        with patch('services.worker_pool.same_process', return_value=True):
            with self.assertRaisesRegex(PoolConflict, 'still alive'):
                jobs.reconcile_pool(epoch=jobs.epoch, session_id='fresh')
        self.assertEqual(jobs.registry.task(task)['state'], 'suspect')
        self.assertEqual(jobs.registry.snapshot()['mode'], 'paused')

    def test_resume_requires_current_dead_process_proof_and_one_shot_receipt(self):
        jobs, task = self.coordinator()
        with patch('services.worker_pool.same_process', return_value=False):
            receipt = jobs.reconcile_pool(epoch=jobs.epoch, session_id='fresh')
        self.assertEqual(jobs.registry.task(task)['state'], 'ready')
        with self.assertRaises(PoolConflict): jobs.resume_pool(epoch=jobs.epoch - 1, session_id='fresh', reconciliation_sha256=receipt['sha256'])
        result = jobs.resume_pool(epoch=jobs.epoch, session_id='fresh', reconciliation_sha256=receipt['sha256'])
        self.assertEqual(result['mode'], 'running')
        with self.assertRaises(PoolConflict): jobs.resume_pool(epoch=jobs.epoch, session_id='fresh', reconciliation_sha256=receipt['sha256'])

    def test_changed_registry_invalidates_reviewed_resume_receipt(self):
        jobs, _ = self.coordinator()
        with patch('services.worker_pool.same_process', return_value=False):
            receipt = jobs.reconcile_pool(epoch=jobs.epoch, session_id='fresh')
        jobs.registry.add_task(kind='research', request_id='new-request', phase='P1', attempt_id='new-attempt')
        with self.assertRaisesRegex(PoolConflict, 'changed after'):
            jobs.resume_pool(epoch=jobs.epoch, session_id='fresh', reconciliation_sha256=receipt['sha256'])

    def test_empty_restarted_registry_still_requires_explicit_session_resume(self):
        # Metadata construction only; no process/containment activation is
        # substituted on an unsupported test host.
        root = self.root/'empty-source'; root.mkdir()
        identity = {'pid': os.getpid(), 'start_ticks': 1, 'host_boot_id': 'isolated'}
        with patch.dict(os.environ, GAMBIT_SHARED_INPUTS_DIR=str(self.root/'shelf')), \
                patch('services.worker_pool.process_identity', return_value=identity):
            first = PoolResearchJobs(root, config=PoolConfig(workers=0))
            self.assertTrue(first._fresh); first.close()
            second = PoolResearchJobs(root, config=PoolConfig(workers=0))
            try:
                self.assertFalse(second._fresh)
                self.assertEqual(second.registry.mode(), 'paused')
            finally: second.close()

    def test_zero_capacity_keeps_control_loop_available_until_drain(self):
        jobs = PoolResearchJobs.__new__(PoolResearchJobs)
        jobs.registry = self.registry; jobs.config = PoolConfig(workers=0); jobs._fresh = True
        jobs._stop_rpc = threading.Event(); jobs.stop_event = threading.Event(); jobs.wake = threading.Event()
        jobs._active_pool = {}; jobs._draining = False; jobs._execution_lease = None
        jobs._collect = lambda: None; jobs._controls = lambda: None
        jobs._last_renew = time.monotonic(); jobs._last_refresh = 0
        jobs.rpc = SimpleNamespace(open=lambda: None, serve=lambda stopped: stopped.wait(), close=lambda: None)
        cycles = []
        def observed(state):
            cycles.append(state)
            if len(cycles) == 2: jobs.stop_event.set()
        jobs._worker_ready = observed
        jobs._loop()
        self.assertEqual(cycles, ['idle', 'idle'])
        self.assertEqual(self.registry.mode(), 'paused')

    def test_large_roster_uses_fifo_planning_window_without_losing_unselected_jobs(self):
        folder = self.root/'storage/catalog/operations/jobs'; folder.mkdir(parents=True)
        jobs = PoolResearchJobs.__new__(PoolResearchJobs)
        jobs.root = self.root; jobs.registry = self.registry; jobs.actual = {'fingerprint': 'isolated'}
        jobs._job_generations = {}; jobs._repair_pending = set(); jobs._withdrawn_ids = set(); jobs._active_pool = {}
        commands = []; jobs._update = lambda rid, **values: commands.append((rid, values))
        cancel = {'request_id': 'cancel-newest', 'status': 'waiting_for_inputs', 'cancel_requested': True,
                  'created_at': '2026-01-01T00:00:00+00:00'}
        jobs._read_job = lambda rid: cancel
        jobs._submission = lambda rid: (_ for _ in ()).throw(AssertionError('Unselected frozen plan decoded'))
        for i in range(5000):
            # UUID/file lexical order is intentionally the reverse of FIFO.
            rid = 'job-' + format(5000 - i, '05d')
            at = (datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=i)).isoformat()
            (folder/(rid + '.json')).write_text(json.dumps({'request_id': rid, 'status': 'waiting_for_inputs',
                'created_at': at, 'queued_at': at, 'cancel_requested': False}))
        (folder/'cancel-newest.json').write_text(json.dumps(cancel))
        window = jobs._planning_window([])
        self.assertEqual(len(window), 128)
        self.assertEqual([v['projection']['request_id'] for v in window], ['job-' + format(5000 - i, '05d') for i in range(128)])
        self.assertEqual(commands, [('cancel-newest', {'status': 'cancelled', 'stage': 'cancelled'})])
        for value in window: jobs._job_generations[value['path'].name] = value['stamp']
        second = jobs._planning_window([])
        self.assertEqual([v['projection']['request_id'] for v in second], ['job-' + format(4872 - i, '05d') for i in range(128)])
        self.assertEqual(len(list(folder.glob('*.json'))), 5001)
        self.assertNotIn('job-00001.json', jobs._job_generations)


class PoolPlanningTests(unittest.TestCase):
    def setUp(self):
        from test_research_inputs import ResearchInputsTests
        self.fixture = ResearchInputsTests(methodName='runTest'); self.fixture.setUp(); self.addCleanup(self.fixture.tearDown)
        self.root, self.plan = self.fixture.root, self.fixture.plan()
        self.shared = TemporaryDirectory(); self.addCleanup(self.shared.cleanup)
        env = patch.dict(os.environ, GAMBIT_SHARED_INPUTS_DIR=str(Path(self.shared.name).resolve()/'inputs'))
        env.start(); self.addCleanup(env.stop)
        actual = {'profile': 'isolated-planner', 'files': {'source.py': 'a' * 64}, 'fingerprint': 'b' * 64}
        registry = Registry(self.root); registry.start_coordinator(host_boot_id='isolated')
        self.originals = {rid: {'request_id': rid, 'record_sha256': rid + '-sha', 'implementation': actual, 'frozen_plan': self.plan}
                          for rid in ('one', 'two')}
        self.states = {rid: {'status': 'waiting_for_inputs', 'attempt_id': rid + '-attempt'} for rid in ('one', 'two')}
        self.jobs = SimpleNamespace(root=self.root, actual=actual, registry=registry,
            config=PoolConfig(), _pending_count=0, _submission=lambda rid: self.originals[rid],
            _read_job=lambda rid: self.states[rid])

    def test_exact_job_views_share_one_source_and_feature_producer(self):
        from services.worker_pool_planning import Planner, origins
        candidates = [{'original': self.originals[rid], 'job': self.jobs._read_job(rid), 'phase': 'P1',
                       'origins': origins(self.jobs, self.originals[rid], 'P1', [])} for rid in ('one', 'two')]
        Planner(self.jobs).phases(candidates)
        tasks = self.jobs.registry.snapshot()['tasks']
        kinds = [t['body']['descriptor']['kind'] for t in tasks if t['kind'] == 'preparation']
        self.assertEqual(kinds.count('price_source_foundation_v2'), 1)
        self.assertEqual(kinds.count('request_feature_phase_v1'), 1)
        self.assertEqual(kinds.count('job_target_view_v2'), 2 * len(self.plan['horizons']))
        research = [t for t in tasks if t['kind'] == 'research']; self.assertEqual(len(research), 2)
        for task in tasks:
            if task['kind'] == 'preparation' and task['body']['descriptor']['kind'] == 'job_target_view_v2':
                rid = task['body']['descriptor']['inputs']['request_id']
                self.assertEqual({v['request_id'] for v in task['body']['authorities']}, {rid})

    def test_canceling_one_identical_request_keeps_shared_producer_authorized(self):
        from services.worker_pool_planning import Planner, origins, authorize
        candidates = [{'original': self.originals[rid], 'job': self.jobs._read_job(rid), 'phase': 'P1',
                       'origins': origins(self.jobs, self.originals[rid], 'P1', [])} for rid in ('one', 'two')]
        Planner(self.jobs).phases(candidates); self.states['one']['status'] = 'cancelled'
        tasks = self.jobs.registry.snapshot()['tasks']
        with patch('runtime.input_preparation._job_evidence', side_effect=lambda root, rid: (self.originals[rid], self.states[rid])):
            for task in tasks:
                if task['kind'] != 'preparation': continue
                desc = task['body']['descriptor']
                if desc['kind'] == 'job_target_view_v2' and desc['inputs']['request_id'] == 'one': continue
                active = authorize(self.jobs, task, desc)
                self.assertTrue(active); self.assertEqual({v['request_id'] for v in active}, {'two'})

    def test_canceling_unique_union_window_replans_remaining_exact_own_phase(self):
        from services.worker_pool_planning import Planner, origins
        from research.inputs import _plan_id
        other = deepcopy(self.plan); other['periods']['P1']['start_inclusive'] = '2024-01-03'
        for periods in other.get('horizon_periods', {}).values():
            periods['P1']['start_inclusive'] = '2024-01-03'
        other['plan_id'] = _plan_id(other); self.originals['two']['frozen_plan'] = other
        candidates = [{'original': self.originals[rid], 'job': self.jobs._read_job(rid), 'phase': 'P1',
                       'origins': origins(self.jobs, self.originals[rid], 'P1', [])} for rid in ('one', 'two')]
        Planner(self.jobs).phases(candidates)
        tasks = self.jobs.registry.snapshot()['tasks']; original_phase = next(t for t in tasks if t.get('request_id') == 'two')
        self.states['one']['status'] = 'cancelled'
        coordinator = PoolResearchJobs.__new__(PoolResearchJobs)
        coordinator.__dict__.update(self.jobs.__dict__)
        coordinator._withdrawn_ids = {'one'}; coordinator._repair_pending = set()
        with patch('runtime.input_preparation._job_evidence', side_effect=lambda root, rid: (self.originals[rid], self.states[rid])):
            coordinator._repair_shared(tasks)
            self.assertIn('two', coordinator._repair_pending)
            own = coordinator._repair_origins(self.originals['two'], original_phase)
            Planner(self.jobs).phases([{'original': self.originals['two'], 'job': self.states['two'],
                'phase': 'P1', 'origins': own, 'replan': original_phase}])
        revised = self.jobs.registry.task(original_phase['id'])
        self.assertEqual(revised['attempt_id'], original_phase['attempt_id'])
        self.assertEqual(revised['checkpoint'], original_phase['checkpoint'])
        self.assertEqual(revised['eligible_at'], original_phase['eligible_at'])
        self.assertEqual([v['inputs']['requirement'] for v in revised['body']['views']],
                         [v['inputs']['requirement'] for v in original_phase['body']['views']])
        self.assertNotEqual(revised['body']['views'], original_phase['body']['views'])
        self.assertTrue(all(v['inputs']['series']['inputs']['windows'] == [other['periods']['P1']] for v in revised['body']['views']))

    def test_canceling_original_source_owners_repairs_later_alias_request(self):
        from services.worker_pool_planning import Planner, origins
        initial = [{'original': self.originals[rid], 'job': self.states[rid], 'phase': 'P1',
                    'origins': origins(self.jobs, self.originals[rid], 'P1', [])} for rid in ('one', 'two')]
        Planner(self.jobs).phases(initial)
        self.originals['later'] = dict(self.originals['one'], request_id='later', record_sha256='later-sha')
        self.states['later'] = {'status': 'waiting_for_inputs', 'attempt_id': 'later-attempt'}
        Planner(self.jobs).phases([{'original': self.originals['later'], 'job': self.states['later'], 'phase': 'P1',
            'origins': origins(self.jobs, self.originals['later'], 'P1', [])}])
        tasks = self.jobs.registry.tasks(); source = next(t for t in tasks if t['kind'] == 'preparation'
            and t['body']['descriptor']['kind'] == 'price_source_foundation_v2')
        self.assertNotIn('later', {v['request_id'] for v in source['body']['authorities']})
        self.states['one']['status'] = 'cancelled'; self.states['two']['status'] = 'cancelled'
        coordinator = PoolResearchJobs.__new__(PoolResearchJobs); coordinator.__dict__.update(self.jobs.__dict__)
        coordinator._withdrawn_ids = {'one', 'two'}; coordinator._repair_pending = set()
        with patch('runtime.input_preparation._job_evidence', side_effect=lambda root, rid: (self.originals[rid], self.states[rid])):
            coordinator._repair_shared(tasks)
            self.assertIn('later', coordinator._repair_pending)
            phase = next(t for t in tasks if t.get('request_id') == 'later')
            Planner(self.jobs).phases([{'original': self.originals['later'], 'job': self.states['later'], 'phase': 'P1',
                'origins': coordinator._repair_origins(self.originals['later'], phase), 'replan': phase}])
        revised = self.jobs.registry.artifact_task(source['artifact_key'])
        self.assertEqual(revised['state'], 'ready')
        self.assertNotEqual(revised['attempt_id'], source['attempt_id'])
        self.assertEqual(revised['body']['descriptor'], source['body']['descriptor'])
        self.assertEqual({v['request_id'] for v in revised['body']['authorities']}, {'later'})

    def test_ended_preparer_refreshes_only_typed_mutable_authority_race(self):
        from data.shared_inputs import series, targets
        from data.shared_inputs.contracts import key_for
        requirement = targets.requirements(self.plan, 'P1', [1])[0]
        desc = series.price_descriptor(series._base(requirement), self.jobs.actual)
        origin = {'request_id': 'one', 'submission_sha256': 'one-sha', 'requirement': requirement, 'horizon': 1, 'admission': None}
        registry = self.jobs.registry
        registry.register_worker('worker', 'session', implementation=self.jobs.actual, host_boot_id='isolated', process_identity={'pid': 1})
        registry.set_mode('running')
        task_id = registry.add_task(kind='preparation', artifact_key=key_for(desc), attempt_id='same-preparation-attempt',
            body={'descriptor': desc, 'authorities': [origin]})
        claim = registry.claim('worker', 'session', task_id); task = registry.task(task_id)
        private = self.root.parent/('ended-private-' + self.root.name); private.mkdir(mode=0o700); self.addCleanup(lambda: private.rmdir() if private.exists() else None)
        coordinator = PoolResearchJobs.__new__(PoolResearchJobs); coordinator.__dict__.update(self.jobs.__dict__)
        coordinator._active_pool = {'worker': {'process': SimpleNamespace(poll=lambda: 0, returncode=0),
            'identity': {'pid': 1}, 'claim': claim, 'task': task, 'stage': private, 'slot': 0, 'readers': [],
            'output': {'stdout': json.dumps({'state': 'authority_changed', 'error': {'type': 'AuthorityChanged', 'message': 'Mutable head advanced'}}).encode()}}}
        coordinator.worker_staging = {('worker', 'session'): private}; coordinator._slots = {}
        released = []; coordinator.credits = SimpleNamespace(release=released.append)
        events = []; coordinator._diagnostic = lambda code, **values: events.append((code, values))
        with patch('data.shared_inputs.series.build', side_effect=AssertionError('No arithmetic during authority refresh')):
            coordinator._collect()
        current = registry.task(task_id)
        self.assertEqual(current['state'], 'ready'); self.assertEqual(current['attempt_id'], task['attempt_id'])
        self.assertEqual(current['checkpoint'], task['checkpoint']); self.assertFalse(coordinator._active_pool)
        self.assertEqual(released, ['worker']); self.assertEqual(events[0][0], 'POOL_AUTHORITY_PROOF_REFRESH_REQUIRED')

    def test_fixed_direction_p2_origin_satisfies_native_phase_policy(self):
        from services.worker_pool_planning import origins
        from research.inputs import _phase
        from research.schedule import period_for
        with patch('runtime.input_preparation.validate_admission', return_value={'verified': 'original-own-P1'}):
            values = origins(self.jobs, self.originals['one'], 'P2', [
                {'horizon': 1, 'target_family': 'price_return', 'direction': 'POSITIVE'}])
        token = values[0]['admission']
        self.assertEqual(token['direction'], 'POSITIVE')
        self.assertEqual(_phase(self.plan, 'P2', token, 1), period_for(self.plan, 'P2', 1))

    def test_replan_cannot_change_outer_view_executor_or_series_target(self):
        from services.worker_pool_planning import Planner, origins
        candidate = {'original': self.originals['one'], 'job': self.states['one'], 'phase': 'P1',
                     'origins': origins(self.jobs, self.originals['one'], 'P1', [])}
        Planner(self.jobs).phases([candidate])
        task = next(t for t in self.jobs.registry.tasks() if t['kind'] == 'research')
        changed = deepcopy(task['body']); changed['views'][0]['implementation']['profile'] = 'other'
        with self.assertRaisesRegex(PoolConflict, 'frozen phase inputs'):
            self.jobs.registry.replan(task['id'], body=changed, dependencies=[])
        changed = deepcopy(task['body']); changed['views'][0]['inputs']['series']['inputs']['base']['inputs']['horizon'] = 999
        with self.assertRaisesRegex(PoolConflict, 'frozen phase inputs'):
            self.jobs.registry.replan(task['id'], body=changed, dependencies=[])

    def test_later_chunk_planning_passes_only_verified_compatible_previous_bytes(self):
        from data.shared_inputs import series, targets, store
        from data.shared_inputs.contracts import key_for
        from services.worker_pool_planning import Planner
        requirement = targets.requirements(self.plan, 'P1', [1])[0]
        base = series._base(requirement); actual = self.jobs.actual
        prior = series.chunk_descriptor(base, ['2024-01-03', '2024-01-04'], actual)
        registry = self.jobs.registry
        registry.register_worker('builder', 'session', implementation=actual, host_boot_id='isolated', process_identity={'pid': 1})
        registry.set_mode('running')
        task = registry.add_task(kind='preparation', artifact_key=key_for(prior), attempt_id='old-build', body={'descriptor': prior})
        claim = registry.claim('builder', 'session', task); registry.release(claim, completed=True)
        later = series.chunk_descriptor(base, ['2024-01-04', '2024-01-05'], actual)
        with patch.object(store, 'open_artifact', return_value={'descriptor': prior}) as opened:
            previous = Planner(self.jobs).previous(later)
        self.assertEqual(previous, [{'kind': prior['kind'], 'inputs': prior['inputs']}])
        self.assertEqual(opened.call_args.args, (self.root, prior))
        changed = dict(actual, profile='other-runtime')
        self.assertEqual(Planner(self.jobs).previous(series.chunk_descriptor(base, later['inputs']['anchors'], changed)), [])

    def test_failed_feature_dependency_is_visible_and_independent_phase_is_planned(self):
        from services.worker_pool_planning import Planner, origins
        from services import worker_pool_features as features
        from data.shared_inputs.contracts import key_for
        from research.inputs import _plan_id
        other = deepcopy(self.plan); other['periods']['P1']['start_inclusive'] = '2024-01-03'
        for periods in other.get('horizon_periods', {}).values(): periods['P1']['start_inclusive'] = '2024-01-03'
        other['plan_id'] = _plan_id(other); self.originals['two']['frozen_plan'] = other
        desc = features.requirement(self.root, self.plan, 'P1', 1, self.jobs.actual, request_id='one')
        registry = self.jobs.registry
        registry.register_worker('old-builder', 'old-session', implementation=self.jobs.actual,
            host_boot_id='isolated', process_identity={'pid': 1})
        registry.set_mode('running')
        task_id = registry.add_task(kind='preparation', artifact_key=key_for(desc), attempt_id='original-failed-attempt', body={'descriptor': desc})
        claim = registry.claim('old-builder', 'old-session', task_id)
        registry.fail(claim, {'type': 'ControlledFixtureFailure', 'message': 'Original failure retained'})
        failures = []
        def blocked(rid, blocker):
            failures.append((rid, blocker)); self.states[rid]['status'] = 'blocked'
        candidates = [{'original': self.originals[rid], 'job': self.jobs._read_job(rid), 'phase': 'P1',
                       'origins': origins(self.jobs, self.originals[rid], 'P1', [])} for rid in ('one', 'two')]
        Planner(self.jobs).phases(candidates, on_block=blocked)
        self.assertEqual([rid for rid, _ in failures], ['one'])
        blocker = failures[0][1]
        self.assertEqual(blocker['code'], 'POOL_INPUT_PREPARATION_FAILED')
        self.assertEqual(blocker['task_id'], task_id)
        self.assertEqual(blocker['artifact_key'], key_for(desc))
        self.assertEqual(blocker['diagnostic_reference']['event_sequence'], registry.task_failure(task_id)['event_sequence'])
        self.assertEqual(registry.task(task_id)['attempt_id'], 'original-failed-attempt')
        self.assertEqual(registry.task(task_id)['state'], 'failed')
        self.assertEqual([t['request_id'] for t in registry.tasks() if t['kind'] == 'research'], ['two'])


if __name__ == '__main__': unittest.main()
