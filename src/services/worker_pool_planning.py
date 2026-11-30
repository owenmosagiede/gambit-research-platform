"""Metadata-only dependency planning for separately claimed pool work."""
from collections import defaultdict
from copy import deepcopy
import uuid

from data.shared_inputs import InvalidInput, MissingInput, funding, series, store, targets
from data.shared_inputs.contracts import key_for
from research.contracts import digest
from runtime.worker_pool_registry import PoolConflict
from services import worker_pool_features as features


class Backpressure(RuntimeError): pass


class DependencyFailure(PoolConflict):
    def __init__(self, jobs, task):
        failure = jobs.registry.task_failure(task['id'])
        code = 'POOL_INPUT_PREPARATION_FAILED' if task['state'] == 'failed' else 'POOL_INPUT_PREPARATION_NEEDS_RECONCILIATION'
        self.blocker = {'code': code, 'artifact_key': task['artifact_key'], 'task_id': task['id'],
            'message': 'The exact shared-input producer is ' + task['state'] + '. Its original evidence requires review; no implicit retry was created.',
            'diagnostic_reference': {'registry': 'storage/catalog/operations/worker_pool.sqlite3',
                'event_sequence': failure['event_sequence'] if failure else None, 'task_id': task['id'],
                'attempt_id': task['attempt_id']}}
        super().__init__(self.blocker['message'])


def expand(jobs, value):
    original = jobs._submission(value['request_id']); job = jobs._read_job(value['request_id'])
    if (job is None or job.get('cancel_requested') or job['status'] in ('cancelled', 'failed', 'blocked')
            or original['implementation'] != jobs.actual
            or original['record_sha256'] != value['submission_sha256']):
        raise PoolConflict('Preparation requester is no longer its exact accepted execution authority')
    return dict(value, plan=original['frozen_plan'])


def active_authorities(jobs, values):
    result = []
    for value in values:
        job = jobs._read_job(value['request_id'])
        if job.get('cancel_requested') or job['status'] in ('cancelled', 'failed', 'blocked'): continue
        result.append(expand(jobs, value))
    return result


def select_feature_authority(root, task):
    from runtime.input_preparation import _job_evidence
    values = task['body'].get('authorities', [task['body']['authority']])
    for value in values:
        original, job = _job_evidence(root, value['request_id'])
        if job.get('cancel_requested') or job['status'] in ('cancelled', 'failed', 'blocked'): continue
        if (value.get('submission_sha256') is not None
                and value['submission_sha256'] != original['record_sha256']):
            raise PoolConflict('Prepared Feature requester changed its accepted envelope')
        if original.get('implementation', task['body']['descriptor']['implementation']) != task['body']['descriptor']['implementation']:
            raise PoolConflict('Prepared Feature requester changed its scientific executor')
        own = dict(value, plan=original['frozen_plan'])
        try: features.authorize(root, task['body']['descriptor'], own)
        except InvalidInput: continue
        return own
    raise PoolConflict('No active requester authorizes this exact prepared Feature')


def authorize(jobs, task, desc):
    """Recheck original authority before decoding, at publication and on replay."""
    values = active_authorities(jobs, task['body'].get('authorities', []))
    if not values: raise PoolConflict('A producer lacks its frozen requesting authority')
    if desc['implementation'] != jobs.actual: raise PoolConflict('A producer changed implementation')
    if desc['kind'] == features.FEATURE:
        select_feature_authority(jobs.root, task)
        return values
    for value in values:
        targets._authorize(jobs.root, value['requirement'], plan=value['plan'],
            request_id=value['request_id'], admission=value.get('admission'))
    bases = [series._base(v['requirement']) for v in values]
    if desc['kind'] == 'funding':
        bindings = [b['inputs'].get('funding_snapshot') for b in bases]
        bindings += [v['plan'].get('carry_source', {}).get('funding_snapshot') for v in values]
        if desc not in [funding.descriptor(b, jobs.actual) for b in bindings if b is not None]:
            raise PoolConflict('Funding producer left its frozen inputs')
    elif desc['kind'] == series.PRICE:
        if desc not in [series.price_descriptor(b, jobs.actual) for b in bases]:
            raise PoolConflict('Price foundation differs from its frozen member source')
    elif desc['kind'] == series.INDEX:
        if desc not in [series.source_descriptor(b, jobs.actual) for b in bases]:
            raise PoolConflict('Target endpoint index differs from its frozen Target')
    else:
        series.validate(desc)
        series._authorize(jobs.root, desc, values)
    return values


def supported(original, actual):
    plan = original.get('frozen_plan', {})
    if original['implementation'] != actual:
        return {'code': 'POOL_EXECUTOR_CHANGED', 'message': 'The accepted request retains its original executor. An explicit reviewed compatibility path is required.'}
    if (plan.get('mode') != 'TS' or plan.get('scope', {}).get('kind') != 'instrument'
            or len(plan.get('members', [])) != 1 or original.get('p2_followup')
            or plan.get('application_class') not in (None, 'external_stored_feature_to_individual_ts')
            or plan.get('intent', {}).get('target_family') not in ('price_return', 'total_return')):
        return {'code': 'POOL_SCOPE_UNSUPPORTED', 'message': 'This pool supports individual FX time-series Spot and paired Spot/Total Return request phases. This unchanged request requires another explicitly supported execution mode.'}
    return None


def origins(jobs, original, phase, pending):
    plan = original['frozen_plan']; rid = original['request_id']; result = []
    decisions = pending if phase == 'P2' else [{'horizon': h, 'target_family': None} for h in plan['horizons']]
    for decision in decisions:
        h = decision['horizon']; family = decision['target_family']
        admission = None if phase == 'P1' else {'plan_id': plan['plan_id'], 'admitted_horizons': [h],
            'target_family': family, 'direction': decision['direction'],
            'directions_by_horizon': {str(h): decision['direction']}}
        families = None if phase == 'P1' else (('price_return', 'total_return') if family == 'total_return' else ('price_return',))
        for req in targets.requirements(plan, phase, [h], families=families):
            targets._authorize(jobs.root, req, plan=plan, request_id=rid, admission=admission)
            value = {'requirement': req, 'request_id': rid, 'submission_sha256': original['record_sha256'],
                     'horizon': h, 'admission': admission}
            if value not in result: result.append(value)
    return result


class Planner:
    def __init__(self, jobs):
        self.jobs = jobs
        self.known = {}
        after = None
        while True:
            page = jobs.registry.tasks(states=('ready', 'waiting', 'running', 'suspect', 'paused'), limit=128, after=after)
            if not page: break
            self.known.update((t['artifact_key'], t) for t in page if t['kind'] == 'preparation')
            after = page[-1]['id']
        self.created = 0

    def previous(self, desc):
        if desc['kind'] != series.CHUNK: return []
        b = desc['inputs']; missing = set(b['anchors']); after = None; result = []
        while missing:
            page = self.jobs.registry.compatible_chunks(b['base'], desc['implementation'], b['anchors'][0][:4], after=after)
            if not page: break
            for value in page:
                prior = value['descriptor']; overlap = missing.intersection(prior['inputs']['anchors'])
                if not overlap: continue
                # Verify original source/dependency witnesses before offering
                # reuse. Values remain unopened until the producer's own phase
                # authority has restricted the allowed interval/anchor set.
                store.open_artifact(self.jobs.root, prior)
                result.append({'kind': prior['kind'], 'inputs': prior['inputs']})
                missing.difference_update(overlap)
            after = page[-1]['id']
        return result

    def ensure(self, desc, authorities, bundle, *, depth=0):
        if depth > 32: raise InvalidInput('Preparation dependency depth exceeded its closed bound')
        key = key_for(desc)
        try: store.open_artifact(self.jobs.root, desc); return None
        except MissingInput: pass
        previous = self.known.get(key) or self.jobs.registry.artifact_task(key)
        if previous and previous['state'] == 'completed':
            raise InvalidInput('A committed prepared artifact is missing; restoration requires inspection')
        if previous and previous['state'] in ('failed', 'paused', 'suspect'):
            raise DependencyFailure(self.jobs, previous)
        if previous and previous['state'] != 'cancelled':
            if previous['body']['descriptor'] != desc: raise PoolConflict('Artifact key collision')
            return previous['id']
        if self.created + self.jobs._pending_count >= self.jobs.config.max_pending_tasks:
            raise Backpressure('Pool dependency queue reached its configured bound')
        authorities = deepcopy(authorities)
        # A financed chunk depends on the identical Spot anchors. Its admitted
        # total-return branch can authorize that Spot dependency at the same h.
        if desc['inputs'].get('base', {}).get('kind') == targets.TOTAL:
            for value in list(authorities):
                own = expand(self.jobs, value)
                for req in targets.requirements(own['plan'], value['requirement']['inputs']['phase'],
                        [value['horizon']], families=('price_return',)):
                    extra = dict(value, requirement=req)
                    if extra not in authorities: authorities.append(extra)
        local = authorities
        if desc['kind'] == series.VIEW:
            local = [v for v in authorities if v['request_id'] == desc['inputs']['request_id']
                     and v['requirement'] == desc['inputs']['requirement']]
        body = {'descriptor': deepcopy(desc), 'authorities': deepcopy(local)}
        if desc['kind'] == series.CHUNK: body['previous'] = self.previous(desc)
        if desc['kind'] == features.FEATURE:
            body['authority'] = deepcopy(authorities[0])
            deps = features.dependencies(self.jobs.root, desc, expand(self.jobs, authorities[0]))
        elif desc['kind'] == 'funding': deps = []
        else: deps = series.dependencies(self.jobs.root, desc)
        dependencies = [task for item in deps if (task := self.ensure(item, authorities, bundle, depth=depth + 1))]
        if self.created + self.jobs._pending_count >= self.jobs.config.max_pending_tasks:
            raise Backpressure('Pool dependency queue reached its configured bound')
        # Children were installed in the graph first. No parent claim/build lock
        # is held while discovering, waiting for or constructing a child.
        if previous and previous['state'] == 'cancelled':
            try:
                self.jobs.registry.retry(previous['id'], attempt_id='PREPARATION_' + key + ':' + str(uuid.uuid4()), body=body)
            except PoolConflict: return previous['id']  # A withdrawn old process still owns capacity.
            task_id = previous['id']
        else:
            task_id = self.jobs.registry.add_task(kind='preparation', artifact_key=key,
                attempt_id='PREPARATION_' + key, bundle_id=bundle, body=body, dependencies=dependencies)
        self.known[key] = self.jobs.registry.task(task_id); self.created += 1
        return task_id

    def phases(self, candidates, *, on_block=None):
        groups = defaultdict(list)
        feature_groups = defaultdict(list)
        for candidate in candidates:
            for value in candidate['origins']:
                groups[digest(series._base(value['requirement']))].append(value)
                original = candidate['original']; plan = original['frozen_plan']
                desc = features.requirement(self.jobs.root, plan, candidate['phase'], value['horizon'], self.jobs.actual,
                    request_id=original['request_id'], admission=value.get('admission'))
                if value not in feature_groups[key_for(desc)]: feature_groups[key_for(desc)].append(value)
        selected = {}
        for values in groups.values():
            requirements = list({digest(v['requirement']): v['requirement'] for v in values}.values())
            desc = series.series_descriptor(requirements, self.jobs.actual)
            for value in values: selected[digest(value['requirement'])] = (desc, values)
        for candidate in candidates:
            try: self.phase(candidate, selected, feature_groups)
            except DependencyFailure as exc:
                if on_block is None: raise
                on_block(candidate['original']['request_id'], exc.blocker)
            except (InvalidInput, PoolConflict) as exc:
                if on_block is None: raise
                on_block(candidate['original']['request_id'], {'code': 'POOL_INPUT_PREPARATION_NEEDS_RECONCILIATION',
                    'message': str(exc)[:1200]})

    def phase(self, candidate, selected, feature_groups):
        original, job = candidate['original'], candidate['job']; plan = original['frozen_plan']
        bundle = self.jobs.registry.add_bundle({'plan_source_members': [m['price_snapshot'] for m in plan['members']],
            'implementation': self.jobs.actual['fingerprint']})
        views, dependencies, prepared = [], [], []
        for own in candidate['origins']:
            desc, values = selected[digest(own['requirement'])]
            view = series.make_view(self.jobs.root, own['requirement'], self.jobs.actual,
                plan=plan, request_id=own['request_id'], series=desc, admission=own.get('admission'))
            if view not in views: views.append(view)
            dep = self.ensure(view, values, bundle)
            if dep: dependencies.append(dep)
        for h in sorted({v['horizon'] for v in candidate['origins']}):
            own = next(v for v in candidate['origins'] if v['horizon'] == h)
            desc = features.requirement(self.jobs.root, plan, candidate['phase'], h, self.jobs.actual,
                request_id=original['request_id'], admission=own.get('admission'))
            dep = self.ensure(desc, feature_groups[key_for(desc)], bundle)
            if dep: dependencies.append(dep)
            prepared.append({'horizon': h, 'descriptor': desc})
        body = {'submission_sha256': original['record_sha256'], 'plan_id': plan['plan_id'],
                'views': views, 'features': prepared}
        if candidate.get('replan'):
            self.jobs.registry.replan(candidate['replan']['id'], body=body, dependencies=dependencies)
        else:
            if self.created + self.jobs._pending_count >= self.jobs.config.max_pending_tasks:
                raise Backpressure('Pool request-phase queue reached its configured bound')
            self.jobs.registry.add_task(kind='research', attempt_id=job['attempt_id'],
                request_id=original['request_id'], phase=candidate['phase'], bundle_id=bundle,
                body=body, dependencies=dependencies)
            self.created += 1
