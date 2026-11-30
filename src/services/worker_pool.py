"""Opt-in local request-phase pool; one coordinator owns every authoritative write."""
from copy import deepcopy
import hashlib
import heapq
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from research.store import lock, read_json, install_bytes
from research.contracts import canonical, digest
from runtime.research_jobs import ACTIVE, TERMINAL, implementation
from runtime.worker_pool_registry import Registry, PoolConflict
from runtime.worker_pool_broker import Broker, RPCServer
from services.research_worker import ServiceResearchJobs
from services.worker_pool_config import PoolConfig
from services.worker_pool_native import NativeBroker
from services.worker_pool_os import process_identity, same_process, worker_environment
from services.worker_pool_budget import StageCredits


class PoolResearchJobs(ServiceResearchJobs):
    """Concurrent consumers/producers, with durable claims and fenced RPC commits.

    A subprocess executes one phase/build and exits. That makes per-job Python,
    numerical/random and admission state isolated without weakening disk reuse.
    Affinity belongs to a bounded coordinator slot, not scientific identity.
    """
    RESTART_DELAYS = ()  # A new coordinator session must fence/reconcile first.

    def __init__(self, root, *, config=None, fixture_boundary=None):
        super().__init__(root)
        self.config = config if config is not None else PoolConfig.from_environment()
        self.fixture_boundary = fixture_boundary
        from services.worker_pool_process import fixture_context
        with fixture_context(self.root, fixture_boundary): pass
        from data.feature_store import FeatureStore
        # Confined readers can only open the native publication lease read-only.
        # Creation belongs to the coordinator before any child exists.
        with FeatureStore(self.root).writer(): pass
        self._singleton = lock(self.root, 'research-pool-coordinator', nonblocking=True)
        if not self._singleton.__enter__():
            raise PoolConflict('Another coordinator owns this research workspace')
        self._singleton_closed = False; self._execution_lease = None
        self.actual = implementation()
        self.coordinator_session = str(uuid.uuid4())
        self.registry = Registry(self.root, lease_seconds=self.config.lease_seconds)
        before = self.registry.counts()
        identity = process_identity()
        self.epoch = self.registry.start_coordinator(host_boot_id=identity['host_boot_id'],
            session_id=self.coordinator_session, process_identity=identity)
        self._fresh = self.epoch == 1 and not any(before[k] for k in ('tasks', 'commit_intents', 'claims'))
        self._active_pool = {}; self._slots = {}; self._stop_rpc = threading.Event()
        workspace = hashlib.sha256(str(self.root).encode()).hexdigest()[:20]
        self.private_root = self.root.parent/'worker-pool-private'/workspace
        self.private_root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if self.private_root.is_symlink() or self.private_root.stat().st_uid != os.geteuid() or self.private_root.stat().st_mode & 0o077:
            raise PoolConflict('Private pool staging requires its reviewed owner/mode')
        self.session_root = self.private_root/self.coordinator_session
        self.session_root.mkdir(mode=0o700)
        self.worker_staging = {}
        from data.shared_inputs import directory
        pool = directory(self.root)
        if pool.exists() and pool.stat().st_uid != os.geteuid():
            raise PoolConflict('The pool coordinator cannot adopt another account\'s shared artifact shelf')
        self.broker = Broker(self.registry, destinations={'research': self.root, 'inputs': pool},
            worker_staging=lambda claim: self.worker_staging.get((claim['worker_id'], claim['session_id'])),
            max_proposal_bytes=self.config.max_staged_bytes)
        if self.session_root.stat().st_dev != self.broker.staging.stat().st_dev:
            raise PoolConflict('Worker proposals and broker staging require the same qualified filesystem')
        self.credits = StageCredits(self.private_root, self.broker.staging, self.registry,
            maximum=self.config.max_staged_bytes, workers=self.config.workers)
        # Control sockets are ephemeral and outside every authoritative backup tree.
        runtime = Path('/run/gambit-worker-pool') if Path('/run/gambit-worker-pool').is_dir() else Path(tempfile.gettempdir())
        self.runtime_root = runtime/('gambit-pool-' + self.coordinator_session)
        self.runtime_root.mkdir(mode=0o700)
        self.native = NativeBroker(self, self.registry, self.broker, shared_authorize=self._authorize_artifact)
        self.rpc = RPCServer(self.runtime_root/'broker.sock', allowed_uids={os.geteuid()},
            handler=self.native.handle, peer_validator=self._peer)
        self._rpc_thread = None; self._last_refresh = 0.; self._last_renew = 0.
        self._job_generations = {}; self._pending_count = 0; self._control_lock = threading.RLock()
        self._withdrawn_ids = set(); self._repair_pending = set()
        self._reconciliation = None
        self._paused_reason = None if self._fresh else 'Restored/restarted pool requires current-session reconciliation and explicit resume'

    def _peer(self, pid, uid, gid, claim):
        active = self._active_pool.get(claim.get('worker_id'))
        keys = ('task_id', 'token', 'epoch', 'worker_id', 'session_id', 'attempt_id')
        accepted = bool(active and active['identity']['pid'] == pid and uid == os.geteuid()
                    and all(active['claim'].get(k) == claim.get(k) for k in keys)
                    and same_process(active['identity']))
        if not accepted:
            self._last_peer_denial = {'peer_pid': pid, 'peer_uid': uid,
                'registered': active is not None, 'expected_pid': active['identity']['pid'] if active else None,
                'capability_fields_match': bool(active and all(active['claim'].get(k) == claim.get(k) for k in keys)),
                'registered_process_alive': bool(active and same_process(active['identity']))}
        return accepted

    def activity(self):
        tasks = [{'request_id': item['task'].get('request_id'), 'phase': item['task'].get('phase'),
                  'kind': item['task']['kind'], 'task_id': item['task']['id'], 'worker_id': worker,
                  'artifact_kind': item['task']['body'].get('descriptor', {}).get('kind')}
                 for worker, item in list(self._active_pool.items())]
        return {'request_id': next((item['request_id'] for item in tasks if item['request_id']), None),
                'tasks': tasks, 'pool': {'epoch': self.epoch, 'session_id': self.coordinator_session,
                    'mode': self.registry.mode(), 'paused_reason': self._paused_reason,
                    'capacity': self.config.workers, 'staging': self.credits.snapshot(),
                    'task_counts': self.registry.counts()['tasks'],
                    'last_peer_denial': getattr(self, '_last_peer_denial', None)}}

    def drain(self):
        with self._drain_lock:
            self._draining = True
            self.registry.set_mode('draining')
            self.wake.set()

    def _session(self, epoch, session_id):
        if epoch != self.epoch or session_id != self.coordinator_session:
            raise PoolConflict('Control authorization belongs to a different coordinator epoch/session')

    def _ownership_digest(self):
        # Explicit reconciliation streams bounded pages, even with years of
        # immutable history. No receipt embeds the scientific files/proposals.
        value = hashlib.sha256()
        for name, cursor in (('tasks', 'id'), ('claims', 'task_id'), ('intents', 'id')):
            after = None
            while True:
                page = getattr(self.registry, name)(limit=32, after=after)
                if not page: break
                for row in page: value.update(canonical({'table': name, 'row': row}) + b'\n')
                after = page[-1][cursor]
        return value.hexdigest()

    def reconcile_pool(self, *, epoch, session_id):
        """Explicit read/finish of saved authority, with no new computation."""
        with self._control_lock:
            self._session(epoch, session_id)
            if self.registry.mode() != 'paused' or self._active_pool:
                raise PoolConflict('Reconciliation requires a paused coordinator with no active children')
            observations = []
            for claim in self._pages('claims', states=('active', 'suspect')):
                identity = self.registry.worker(claim['worker_id'])['body']['process_identity']
                if same_process(identity):
                    raise PoolConflict('An old fenced worker process is still alive; its capacity is not drained')
                observations.append({'task_id': claim['task_id'], 'process_identity': identity, 'process_ended': True})
            if not hasattr(self.native, 'reconcile'):
                raise PoolConflict('Native accepted-intent recovery adapter is unavailable')
            results = self.native.reconcile()
            if any(value['state'] != 'committed' for value in results):
                raise PoolConflict('An accepted native publication remains blocked')
            for value in observations:
                self.registry.revoke(value['task_id'], proof='process_ended', requeue=True, evidence=value)
            counts = self.registry.counts()
            if any(counts['claims'].get(k, 0) for k in ('active', 'suspect')) or any(
                    n for k, n in counts['commit_intents'].items() if k not in ('committed', 'aborted')):
                raise PoolConflict('Unresolved ownership remains after reconciliation')
            receipt = {'schema': 'gambit_pool_reconciliation_v1', 'epoch': self.epoch,
                'session_id': self.coordinator_session, 'observed_dead_processes': observations,
                'accepted_intents': results, 'state_sha256': self._ownership_digest(), 'nonce': str(uuid.uuid4())}
            receipt['sha256'] = digest(receipt)
            install_bytes(self.root/'storage/catalog/operations/worker_pool_control'/('RECONCILED_' + receipt['sha256'] + '.json'), canonical(receipt) + b'\n')
            self._reconciliation = receipt
            return deepcopy(receipt)

    def resume_pool(self, *, epoch, session_id, reconciliation_sha256):
        """One-shot current-session authorization; never an inherited env flag."""
        with self._control_lock:
            self._session(epoch, session_id)
            receipt = self._reconciliation
            if not receipt or receipt['sha256'] != reconciliation_sha256:
                raise PoolConflict('Resume requires this session\'s unconsumed reconciliation receipt')
            if (self._draining or self._active_pool or not self.config.workers
                    or self.registry.mode() != 'paused' or self._ownership_digest() != receipt['state_sha256']):
                raise PoolConflict('Pool ownership changed after the reviewed reconciliation')
            self._acquire_execution()
            self.registry.set_mode('running'); self._reconciliation = None; self._paused_reason = None
            self.wake.set()
            return {'epoch': self.epoch, 'session_id': self.coordinator_session, 'mode': 'running',
                    'consumed_reconciliation_sha256': reconciliation_sha256}

    def _acquire_execution(self):
        if self._execution_lease is not None: return
        lease = lock(self.root, 'research-executor', nonblocking=True)
        if not lease.__enter__(): raise PoolConflict('Another executor owns this research workspace')
        self._execution_lease = lease

    def _release_execution(self):
        if self._execution_lease is not None:
            self._execution_lease.__exit__(None, None, None); self._execution_lease = None

    def _controls(self):
        directory = self.root/'storage/catalog/operations/worker_pool_control'
        for path in sorted(directory.glob('COMMAND_*.json')):
            destination = directory/('RECEIPT_' + path.stem.removeprefix('COMMAND_') + '.json')
            if destination.exists(): continue
            info = path.lstat()
            if path.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_size > 65536:
                raise PoolConflict('Unsafe one-shot pool control request')
            command = read_json(path)
            try:
                options = {'epoch': command['epoch'], 'session_id': command['session_id']}
                if command['operation'] == 'reconcile': result = self.reconcile_pool(**options)
                elif command['operation'] == 'resume':
                    result = self.resume_pool(**options, reconciliation_sha256=command['reconciliation_sha256'])
                else: raise PoolConflict('Unknown pool control operation')
                value = {'state': 'accepted', 'result': result}
            except (ValueError, KeyError, PoolConflict) as exc:
                value = {'state': 'rejected', 'error': str(exc)[:1200]}
            install_bytes(destination, canonical(dict(value, command_sha256=digest(command),
                epoch=self.epoch, session_id=self.coordinator_session)) + b'\n')

    def health(self):
        value = super().health()
        # A recovery pause is an available control service, not running science.
        if not self._draining and self.registry.mode() == 'paused' and self.thread and self.thread.is_alive():
            value.update(healthy=True, state='paused')
        return value

    def _authorize_artifact(self, task, desc):
        from data.shared_inputs.contracts import key_for
        if task['kind'] != 'preparation' or task['artifact_key'] != key_for(desc) or task['body']['descriptor'] != desc:
            raise PoolConflict('Producer claim does not own this exact artifact key')
        self._artifact_authorities(task, desc)

    def _artifact_authorities(self, task, desc):
        from services.worker_pool_planning import authorize
        return authorize(self, task, desc)

    def _pages(self, method='tasks', **options):
        after = None; cursor = 'task_id' if method == 'claims' else 'id'
        while True:
            page = getattr(self.registry, method)(limit=128, after=after, **options)
            if not page: return
            yield from page; after = page[-1][cursor]

    def _repair_shared(self, tasks):
        from services.worker_pool_planning import authorize
        for task in tasks:
            if task['kind'] != 'preparation' or task['state'] in ('completed', 'cancelled', 'failed'): continue
            origins = task['body'].get('authorities', [])
            if not any(v['request_id'] in self._withdrawn_ids for v in origins): continue
            try: authorize(self, task, task['body']['descriptor'])
            except (ValueError, PoolConflict):
                # Exact coverage lost its requesting permission. Preserve this
                # immutable descriptor and fence its process; compatible users
                # receive newly planned active-only coverage instead.
                self.registry.cancel(task['id'])
                self._repair_pending.update(v['request_id'] for v in origins if v['request_id'] not in self._withdrawn_ids)
                self._repair_pending.update(self.registry.dependent_requests(task['id']))

    def _repair_origins(self, original, task):
        result = []; plan = original['frozen_plan']
        for view in task['body']['views']:
            b = view['inputs']; req = b['requirement']; h = req['inputs']['horizon']; evidence = b['admission']
            token = None if task['phase'] == 'P1' else {'plan_id': plan['plan_id'], 'admitted_horizons': [h],
                'target_family': evidence['authorizing_target_family'], 'direction': evidence['direction'],
                'directions_by_horizon': {str(h): evidence['direction']}}
            result.append({'request_id': original['request_id'], 'submission_sha256': original['record_sha256'],
                'horizon': h, 'requirement': req, 'admission': token})
        return result

    def _block(self, rid, code, message, *, failed=False, detail=None):
        # Coordinator-only operational disposition; the accepted envelope and
        # every scientific/native branch reference remain unchanged.
        job = self._read_job(rid)
        if job['status'] in TERMINAL: return
        for task in self._pages(states=('ready', 'waiting', 'running', 'suspect', 'paused')):
            if task.get('request_id') == rid and task['state'] not in ('completed', 'cancelled'):
                self.registry.cancel(task['id'])
        self._update(rid, status='failed' if failed else 'blocked', stage='pool operational blocker',
            blockers=[dict(detail or {}, code=code, message=message[:1200])], message=message[:1200])

    def _planning_window(self, tasks, *, limit=128):
        """Stream the roster; freeze only the oldest bounded eligible window."""
        by_request = {}
        for task in tasks:
            if task['kind'] == 'research': by_request.setdefault(task['request_id'], []).append(task)
        def metadata():
            for path in (self.root/'storage/catalog/operations/jobs').glob('*.json'):
                info = path.stat(); stamp = (info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
                if self._job_generations.get(path.name) == stamp and path.stem not in self._repair_pending: continue
                projection = read_json(path); rid = projection['request_id']
                if projection.get('cancel_requested') or projection['status'] in ('cancelled', 'failed', 'blocked'):
                    self._withdrawn_ids.add(rid)
                if projection.get('cancel_requested') or projection['status'] == 'cancelled':
                    # A waiting native request becomes terminal immediately on
                    # cancel; its pool dependency task must also be revoked.
                    job = self._read_job(rid)
                    if job.get('cancel_requested') or job['status'] == 'cancelled':
                        for task in by_request.get(rid, []): self.registry.cancel(task['id'])
                        if job['status'] in ACTIVE and not any(v['task'].get('request_id') == rid for v in self._active_pool.values()):
                            self._update(rid, status='cancelled', stage='cancelled')
                        self._job_generations[path.name] = stamp; self._repair_pending.discard(rid); continue
                if projection['status'] not in ACTIVE:
                    self._job_generations[path.name] = stamp; self._repair_pending.discard(rid); continue
                known = by_request.get(rid, [])
                if rid not in self._repair_pending and known:
                    descriptors = [v for t in known for v in t['body'].get('views', [])[:1]]
                    if descriptors and all(d['implementation'] == self.actual for d in descriptors):
                        self._job_generations[path.name] = stamp; continue
                # Do not generation-cache a request excluded by the window.
                # It stays in the durable roster and competes by original FIFO.
                yield {'path': path, 'stamp': stamp, 'projection': projection}
        return heapq.nsmallest(limit, metadata(), key=lambda value: self.queue_key(value['projection']))

    def _refresh_tasks(self):
        from services.worker_pool_phase import phase_state
        from services.worker_pool_planning import Planner, Backpressure, supported, origins
        tasks = list(self._pages(states=('ready', 'waiting', 'running', 'suspect', 'paused')))
        self._pending_count = sum(n for k, n in self.registry.counts()['tasks'].items() if k not in ('completed', 'cancelled', 'failed'))
        known = {(t['request_id'], t['phase']): t for t in tasks if t['kind'] == 'research'}
        previous_withdrawn = len(self._withdrawn_ids)
        candidates = []
        window = self._planning_window(tasks)
        if len(self._withdrawn_ids) != previous_withdrawn: self._repair_shared(tasks)
        for item in window:
            path, stamp, projection = item['path'], item['stamp'], item['projection']
            rid = projection['request_id']; job = self._read_job(rid); original = self._submission(rid)
            if job['status'] not in ACTIVE or job.get('cancel_requested'): continue
            blocker = supported(original, self.actual)
            if blocker:
                self._block(rid, **{'code': blocker['code'], 'message': blocker['message']}); continue
            if rid in self._repair_pending:
                task = next((t for t in tasks if t['kind'] == 'research' and t['request_id'] == rid
                             and t['state'] in ('ready', 'waiting', 'paused')), None)
                if task is not None:
                    candidates.append({'original': original, 'job': job, 'phase': task['phase'],
                        'origins': self._repair_origins(original, task), 'replan': task})
                    continue
            state = phase_state(self, rid) if job.get('results') else {'p1_complete': False, 'pending_p2': []}
            phase = 'P2' if state['p1_complete'] else 'P1'
            if state['p1_complete'] and not state['pending_p2']:
                # Final link can be durable before the last job update. Reclaim
                # the same phase and let native saved-branch handling finalize
                # it without samples/kernels; no inferred scientific success.
                phase = next((p for p in ('P2', 'P1') if (rid, p) in known), 'P2')
            old = known.get((rid, phase))
            if old:
                if old['attempt_id'] != job['attempt_id']:
                    self._block(rid, 'POOL_ATTEMPT_REVIEW_REQUIRED', 'A new native attempt requires explicit fenced task reconciliation before pool reuse.')
                self._job_generations[path.name] = stamp; continue
            candidates.append({'original': original, 'job': job, 'phase': phase,
                'origins': origins(self, original, phase, state['pending_p2'])})
        if not candidates: return
        planner = Planner(self)
        def blocked(rid, blocker):
            self._block(rid, blocker['code'], blocker['message'], detail=blocker)
        try: planner.phases(sorted(candidates, key=lambda c: self.queue_key(c['job'])), on_block=blocked)
        except Backpressure:
            # Unplanned requests retain their native waiting projection. Retry
            # metadata planning after capacity becomes available, no UUID reroll.
            return
        for value in candidates:
            path = self._job_path(value['original']['request_id']); info = path.stat()
            self._job_generations[path.name] = (info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
            self._repair_pending.discard(value['original']['request_id'])

    @staticmethod
    def _pipe(stream, result, name):
        data = bytearray(); total = 0
        try:
            while True:
                block = stream.read(65536)
                if not block: break
                total += len(block)
                if len(data) < 2 * 1024**2: data.extend(block[:2 * 1024**2 - len(data)])
        finally:
            stream.close(); result[name] = bytes(data); result[name + '_bytes'] = total

    def _dispatch(self):
        if self.registry.mode() != 'running': return
        for slot in range(self.config.workers):
            worker_id = self.coordinator_session + ':' + str(slot)
            if worker_id in self._active_pool: continue
            states = self.registry.ready_tasks(limit=1)
            if not states: break
            session = str(uuid.uuid4()); stage = self.session_root/session; stage.mkdir(mode=0o700)
            limit = self.credits.reserve(worker_id, stage)
            if limit is None: stage.rmdir(); break
            src = Path(__file__).resolve().parents[1]
            environment = worker_environment(os.environ, source=src, staging=stage)
            process = subprocess.Popen([sys.executable, '-B', '-m', 'services.worker_pool_process'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=environment, close_fds=True, cwd=stage)
            identity = process_identity(process.pid)
            self.registry.register_worker(worker_id, session, implementation=self.actual,
                host_boot_id=identity['host_boot_id'], process_identity=identity,
                capacities={'heavy_tasks': 1, 'memory_bytes': self.config.memory_bytes,
                    'cache_bytes': self.config.cache_bytes, 'staging_bytes': limit})
            affinity = self._slots.get(slot, {}).get('bundle')
            claim = self.registry.claim(worker_id, session, preferred_bundle=affinity,
                max_affinity=self.config.affinity_tasks, max_affinity_seconds=self.config.affinity_seconds)
            if claim is None:
                process.stdin.close(); process.wait(timeout=10)
                process.stdout.close(); process.stderr.close(); stage.rmdir(); self.credits.release(worker_id)
                break
            task = self.registry.task(claim['task_id']); result = {}
            self.worker_staging[(worker_id, session)] = stage
            item = {'process': process, 'identity': identity, 'claim': claim, 'task': task,
                    'stage': stage, 'output': result, 'slot': slot, 'started': time.monotonic()}
            self._active_pool[worker_id] = item
            item['readers'] = [threading.Thread(target=self._pipe, args=(getattr(process, name), result, name), daemon=True)
                               for name in ('stdout', 'stderr')]
            for reader in item['readers']: reader.start()
            assignment = {'root': str(self.root), 'staging': str(stage), 'socket': str(self.rpc.path),
                'implementation': self.actual, 'claim': claim, 'task': task, 'stage_limit': limit,
                'memory_bytes': self.config.memory_bytes, 'cache_bytes': self.config.cache_bytes,
                'heartbeat_seconds': self.config.heartbeat_seconds,
                'fixture_boundary': self.fixture_boundary}
            # This is operational transport. Scientific canonical() deliberately
            # stringifies floats, which would corrupt lease/heartbeat controls.
            raw = json.dumps(assignment, sort_keys=True, separators=(',', ':'), allow_nan=False).encode() + b'\n'
            if len(raw) > 16 * 1024**2:
                process.stdin.close()
            else:
                process.stdin.write(raw); process.stdin.close()

    def _finish_failure(self, item, error):
        claim, task = item['claim'], self.registry.task(item['task']['id'])
        if any(v['task_id'] == task['id'] for v in self._pages('intents', states=('accepted', 'blocked'))):
            self.registry.set_mode('paused'); self._paused_reason = 'An accepted publication needs explicit reconciliation'
            raise PoolConflict(self._paused_reason)
        withdrawn_producer = task['kind'] == 'preparation' and task['state'] == 'cancelled'
        if task['kind'] == 'preparation' and not withdrawn_producer:
            from services.worker_pool_planning import authorize
            values = task['body'].get('authorities', [])
            if any(j.get('cancel_requested') or j['status'] in ('cancelled', 'failed', 'blocked')
                   for v in values for j in [self._read_job(v['request_id'])]):
                try: authorize(self, task, task['body']['descriptor'])
                except (ValueError, PoolConflict):
                    self.registry.cancel(task['id']); withdrawn_producer = True
                    task = self.registry.task(task['id'])
        if task['state'] in ('cancelled', 'suspect', 'paused'):
            self.registry.revoke(task['id'], proof='process_ended', requeue=False,
                evidence={'process_identity': item['identity'], 'exitcode': item['process'].returncode})
        else:
            self.registry.fail(claim, error)
        affected = {task['request_id']} if task['kind'] == 'research' else {
            value['request_id'] for value in task['body'].get('authorities', [])}
        if withdrawn_producer:
            self._repair_pending.update(rid for rid in affected if self._read_job(rid)['status'] in ACTIVE)
            self._repair_pending.update(self.registry.dependent_requests(task['id']))
            for rid in affected: self._job_generations.pop(self._job_path(rid).name, None)
            return
        for rid in affected:
            job = self._read_job(rid)
            if job.get('cancel_requested'):
                if job['status'] not in TERMINAL: self._update(rid, status='cancelled', stage='cancelled')
            else: self._block(rid, 'POOL_TASK_FAILED', error.get('message', 'The claimed process failed; scientific evidence was retained.'), failed=True)

    def _collect(self):
        from data.shared_inputs import store
        from services.worker_pool_phase import phase_state
        from services.worker_pool_planning import Planner
        from services import worker_pool_features as features
        from data.shared_inputs import series
        for worker_id, item in list(self._active_pool.items()):
            process = item['process']
            if process.poll() is None: continue
            for reader in item['readers']: reader.join(timeout=1)
            task = self.registry.task(item['task']['id']); output = item['output']
            try:
                if output.get('stdout_bytes', 0) > 2 * 1024**2: raise ValueError('Oversized process result')
                report = json.loads(output.get('stdout', b''))
            except (ValueError, TypeError):
                report = {'state': 'failed', 'error': {'type': 'ProcessExit',
                    'message': 'The confined process ended without its bounded completion protocol.'}}
            if process.returncode != 0:
                report = {'state': 'failed', 'error': {'type': 'ProcessExit', 'message': 'The confined process exited with code ' + str(process.returncode)}}
            if task['state'] == 'cancelled': report = {'state': 'failed', 'error': {'type': 'Cancelled', 'message': 'Explicit cancellation was observed.'}}
            if report['state'] == 'authority_changed' and task['kind'] == 'preparation' and task['state'] == 'running':
                # The process ended before publishing against a changed mutable
                # head. Refresh exact own permissions outside the fence; only
                # that typed race is retried, never immutable science failures.
                if any(v['task_id'] == task['id'] for v in self._pages('intents', states=('accepted', 'blocked'))):
                    self.registry.set_mode('paused'); self._paused_reason = 'An accepted publication needs explicit reconciliation'
                    raise PoolConflict(self._paused_reason)
                try: self._artifact_authorities(task, task['body']['descriptor'])
                except (ValueError, PoolConflict): self._finish_failure(item, report['error'])
                else:
                    current = self.registry.task(task['id'])
                    self.registry.release(item['claim'], checkpoint=current['checkpoint'])
                    self._diagnostic('POOL_AUTHORITY_PROOF_REFRESH_REQUIRED', task_id=task['id'],
                        attempt_id=task['attempt_id'], worker_session=item['claim']['session_id'])
                report['state'] = 'handled'
            elif report['state'] == 'dependencies' and task['kind'] == 'preparation':
                desc = task['body']['descriptor']
                if desc['kind'] == features.FEATURE:
                    from services.worker_pool_planning import expand
                    permitted = features.dependencies(self.root, desc, expand(self, task['body']['authority']))
                elif desc['kind'] == 'funding': permitted = []
                else: permitted = series.dependencies(self.root, desc)
                if any(req not in permitted for req in report['requirements']):
                    self._finish_failure(item, {'type': 'InvalidDependency', 'message': 'A producer requested a dependency outside its exact claimed artifact.'})
                else:
                    planner = Planner(self)
                    deps = [tid for req in permitted if (tid := planner.ensure(req, task['body']['authorities'], task['bundle_id']))]
                    self.registry.release(item['claim'], waiting_for=deps, checkpoint=task['checkpoint'])
            elif report['state'] != 'complete' and task['state'] == 'running':
                # A final publication can be accepted while its reply/report is
                # lost. Native durable evidence, never the child's label, can
                # recover completion without replaying successful arithmetic.
                recovered = False
                if task['kind'] == 'preparation':
                    from data.shared_inputs import MissingInput
                    try:
                        manifest = store.open_artifact(self.root, task['body']['descriptor'])
                        report = {'state': 'complete', 'result': {'manifest': store.manifest_reference(manifest)}}
                        recovered = True
                    except MissingInput: pass
                elif hasattr(self.native, 'recover_task'):
                    self.native.recover_task(item['claim'])
                    job = self._read_job(task['request_id'])
                    state = phase_state(self, task['request_id'])
                    complete = state['p1_complete'] if task['phase'] == 'P1' else state['complete']
                    if complete and job['status'] not in ('failed', 'blocked', 'cancelled') and not job.get('cancel_requested'):
                        current = self.registry.task(task['id'])
                        self.registry.release(item['claim'], completed=job['status'] == 'succeeded' or task['phase'] == 'P1' and bool(state['pending_p2']),
                            checkpoint=current['checkpoint'])
                        self._job_generations.pop(self._job_path(task['request_id']).name, None)
                        report['state'] = 'handled'; recovered = True
                if not recovered: self._finish_failure(item, report.get('error', {'type': 'InvalidResult', 'message': 'Unknown process state'}))
                if report['state'] != 'complete': report['state'] = 'handled'
            if report['state'] == 'complete':
                if task['kind'] == 'preparation':
                    manifest = store.open_artifact(self.root, task['body']['descriptor'])
                    if report['result']['manifest'] != store.manifest_reference(manifest):
                        raise PoolConflict('Producer completion differs from the broker-sealed artifact')
                else:
                    job = self._read_job(task['request_id'])
                    if job['status'] in ('failed', 'blocked', 'cancelled'):
                        self._finish_failure(item, {'type': 'NativeDisposition', 'message': job.get('message', job['status'])})
                        report['state'] = 'handled'
                    else:
                        state = phase_state(self, task['request_id'])
                        if not state['p1_complete'] or task['phase'] == 'P2' and not state['complete']:
                            raise PoolConflict('Process completion lacks every original native phase checkpoint')
                        self._job_generations.pop(self._job_path(task['request_id']).name, None)
                if report['state'] == 'complete':
                    self.registry.release(item['claim'], completed=True, checkpoint=task['checkpoint'])
            elif report['state'] not in ('handled', 'dependencies'):
                self._finish_failure(item, report.get('error', {'type': 'InvalidResult', 'message': 'Unknown process state'}))
            self._slots[item['slot']] = {'bundle': task['bundle_id']}
            self.worker_staging.pop((worker_id, item['claim']['session_id']), None)
            self._active_pool.pop(worker_id); self.credits.release(worker_id)
            if not any(item['stage'].iterdir()): item['stage'].rmdir()

    def _loop(self):
        self.rpc.open(); self._rpc_thread = threading.Thread(target=self.rpc.serve, args=(self._stop_rpc,), daemon=True)
        self._rpc_thread.start()
        try:
            if self._fresh and self.config.workers:
                self._acquire_execution(); self.registry.set_mode('running')
            while not self.stop_event.is_set():
                self._collect()
                self._controls()
                if self._draining:
                    if not self._active_pool:
                        self.registry.set_mode('paused'); self.stop_event.set(); break
                elif not self.config.workers:
                    # Capacity zero is an available paused control service,
                    # never a restart loop or an unclaimed legacy executor.
                    if self.registry.mode() != 'paused': self.registry.set_mode('paused')
                elif self.registry.mode() == 'running':
                    if time.monotonic() - self._last_refresh >= 1:
                        self._refresh_tasks(); self._last_refresh = time.monotonic()
                    self._dispatch()
                if time.monotonic() - self._last_renew >= self.config.heartbeat_seconds:
                    expired = self.registry.expire()
                    if expired:
                        self.registry.set_mode('paused')
                        self._paused_reason = 'A child heartbeat expired; its process and accepted outputs require reconciliation'
                    self._last_renew = time.monotonic()
                if not self._active_pool and self.registry.mode() == 'paused': self._release_execution()
                self._worker_ready('running' if self._active_pool else 'idle')
                self.wake.wait(.1); self.wake.clear()
        finally:
            self._stop_rpc.set()
            if self._rpc_thread: self._rpc_thread.join(timeout=5)
            self.rpc.close()
            if not self._active_pool: self._release_execution()

    def close(self, *, timeout=120):
        # Never kill/reassign a still-computing worker just to report a drain.
        self.drain()
        if self.thread and self.thread.is_alive(): self.thread.join(timeout=timeout)
        if self._active_pool:
            raise PoolConflict('Pool drain is incomplete; active process identities and staging were retained')
        self.stop_event.set(); self.wake.set()
        if self.supervisor: self.supervisor.join(timeout=2)
        self._release_execution()
        if not self._singleton_closed:
            self._singleton.__exit__(None, None, None); self._singleton_closed = True
        with self.health_lock: self.worker_state = 'stopped'

    def run_until_idle(self, timeout=300):
        self.start(); deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.health()['state'] == 'failed': raise RuntimeError(self.health())
            active = [self._read_job(path.stem) for path in (self.root/'storage/catalog/operations/jobs').glob('*.json')]
            if active and all(job['status'] in TERMINAL for job in active) and not self._active_pool:
                return [self.get(job['request_id']) for job in active]
            time.sleep(.05)
        raise TimeoutError('Pool did not reach a durable terminal workload within its qualification budget')
