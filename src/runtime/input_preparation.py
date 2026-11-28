"""Durable preparation requests; never executes research or changes job records.

The research coordinator writes requests and owns scientific job transitions.
The separate publisher builds artifacts and publishes preparation status only.
P2 authority always comes from the requesting job's original saved P1 evidence.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import fcntl
import hashlib
import json
import os
import tempfile

from research.contracts import DISCOVERY_DIRECTION, ResearchError, digest, ref, request_id as checked_request_id
from research.schedule import period_for
from research.store import ResearchStore, read_json

SCHEMA = 'gambit_input_preparation_v1'
_FOLLOWUP_READ_AUTH = ContextVar('shared_followup_read_authorization',default=None)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _base(root):
    from data.shared_inputs import directory
    return Path(directory(root))


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode() + b'\n'


def _publish(path, value, *, mutable=False):
    """No-clobber immutable requests; publisher alone updates task state."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _canonical(value)
    if path.is_symlink():
        raise ResearchError('Preparation path is a symlink')
    if path.exists() and not mutable:
        return json.loads(path.read_bytes())
    fd, temporary = tempfile.mkstemp(prefix='.prepare-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
        os.chmod(temporary, 0o640)
        if mutable:
            os.replace(temporary, path)
        else:
            try:
                os.link(temporary, path)
            except FileExistsError:
                return json.loads(path.read_bytes())
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return value


def _sealed(value):
    return dict(value, sha256=hashlib.sha256(_canonical(value)).hexdigest())


def _checked(value):
    if not isinstance(value, dict) or value.get('sha256') != hashlib.sha256(
            _canonical({k: v for k, v in value.items() if k != 'sha256'})).hexdigest():
        raise ResearchError('Preparation request checksum differs')
    return value


def _job_evidence(root, rid):
    """Verify the requesting envelope and exact committed operational event head."""
    rid = checked_request_id(rid)
    root = Path(root).resolve()
    original = read_json(root / 'storage/catalog/submissions' / (rid + '.json'))
    if (original.get('request_id') != rid or original.get('record_sha256') != digest(
            {k: v for k, v in original.items() if k != 'record_sha256'})
            or original.get('intent_fingerprint') != digest(original['intent'])):
        raise ResearchError('Preparation requester has an invalid frozen submission')
    job = read_json(root / 'storage/catalog/operations/jobs' / (rid + '.json'))
    attempt = checked_request_id(job['attempt_id'])
    sha = job['event_sha256']
    if not isinstance(sha, str) or len(sha) != 64 or any(c not in '0123456789abcdef' for c in sha):
        raise ResearchError('Preparation requester has an invalid event reference')
    event = read_json(root / 'storage/catalog/attempts' / attempt / 'events' / ('RESEVENT_' + sha + '.json'))
    expected = dict(event['job'], sequence=event['sequence'], event_sha256=sha)
    if event.get('request_id') != rid or digest(event) != sha or expected != job:
        raise ResearchError('Preparation requester does not match its committed event')
    return original, job


def validate_admission(root, plan, horizon, *, requirement_kind, request_id, admission=None):
    """Authorize P2 from exact original P1 records, never from a caller's flag."""
    if request_id is None:
        raise ResearchError('P2 input access requires a requesting research job')
    original, job = _job_evidence(root, request_id)
    if original.get('frozen_plan') != plan or plan.get('plan_id') != 'RESEARCH_PLAN_' + digest(
            {k: v for k, v in plan.items() if k != 'plan_id'}):
        raise ResearchError('P2 input request differs from the frozen research plan')
    horizon = int(horizon)
    if horizon not in plan.get('horizons', (1, 7, 21, 63, 252)):
        raise ResearchError('P2 input horizon is outside the frozen plan')
    if admission is not None:
        if type(admission) is not dict:
            raise ResearchError('P2 preparation token must be a record')
        if admission.get('plan_id') != plan['plan_id'] or horizon not in admission.get('admitted_horizons', []):
            raise ResearchError('P2 preparation token differs from its requesting plan/horizon')
    if original.get('p2_followup'):
        return _followup_admission(root,original,job,plan,horizon,
                                   requirement_kind=requirement_kind,admission=admission)
    store = ResearchStore(root)
    paired = 'paired_returns' in plan
    families = ('price_return', 'total_return') if paired else ('price_return',)
    required = {(int(h), family) for h in plan.get('horizons', (1, 7, 21, 63, 252)) for family in families}
    evidence = {}
    for binding in job.get('results', []):
        link = store.resolve('link', binding)['body']
        relationship = store.resolve('relationship', link['relationship'])
        relation = relationship['body']
        key = (int(relation['horizon']), relation['target_family'])
        if key not in required or relation['recipe'] != plan['recipe'] or relation['scope'] != plan['scope']:
            raise ResearchError('P2 requester links a different research relationship')
        h, family = key
        if paired:
            from research.paired_returns import branch_plan
            branch = branch_plan(plan, family)
        else:
            branch = plan
        targets = [m['targets'][str(h)]['definition'] for m in branch['members']]
        if relation['targets'] != targets:
            raise ResearchError('P2 admission references different Target definitions')
        trials = [store.resolve('trial', r) for r in link['trial_results']]
        p1s = [t for t in trials if t['body']['stage'] == 'P1']
        decisions = [store.resolve('admission', r) for r in link['admission_results']]
        if len(p1s) != 1 or len(decisions) != 1:
            raise ResearchError('P2 access requires one authoritative P1 and admission')
        p1, decision = p1s[0], decisions[0]
        executor = store.resolve('implementation', p1['scientific_key']['implementation'])
        expected_targets = [{'instrument': m['instrument_id'], 'binding': m['targets'][str(h)]}
                            for m in branch['members']]
        if (p1['scientific_key']['relationship'] != ref(relationship)
                or p1['scientific_key']['stage'] != 'P1' or p1['scientific_key']['horizon'] != h
                or p1['scientific_key']['period'] != period_for(plan, 'P1', h)
                or p1['scientific_key']['research_spec'] != ref(original['research_spec'])
                or executor['body'] != original['implementation']
                or p1['scientific_key']['targets'] != expected_targets
                or decision['scientific_key'] != {'trial': ref(p1)}
                or decision['body']['trial'] != ref(p1)
                or decision['body']['relationship'] != ref(relationship)
                or decision['body']['decision'] != p1['body']['admission']):
            raise ResearchError('P2 admission/P1 provenance differs')
        evidence[key] = (relationship, p1, decision)
    # Paired execution finishes all discovery branches before validation access.
    if paired and set(evidence) != required:
        raise ResearchError('P2 access requires all paired P1 branches to be complete')
    wanted = ('total_return',) if requirement_kind == 'total_target_phase' else families
    preferred = admission.get('target_family') if admission else None
    if preferred in wanted:
        wanted = (preferred,)
    for family in wanted:
        row = evidence.get((horizon, family))
        if row is None:
            continue
        relationship, p1, decision = row
        if p1['body']['admission'] != 'admitted':
            continue
        from research.direction import discovery_binding
        direction = discovery_binding(p1, decision)
        if direction is None:
            continue
        frozen = plan['intent']['expected_direction']
        if frozen != DISCOVERY_DIRECTION and frozen != direction['direction']:
            continue
        token_direction = (admission or {}).get('directions_by_horizon', {}).get(str(horizon))
        if token_direction is None:
            token_direction = (admission or {}).get('direction')
        if token_direction is not None and token_direction != direction['direction']:
            continue
        return {'request_id': request_id, 'submission_sha256': original['record_sha256'],
                'plan_id': plan['plan_id'], 'phase': 'P2', 'period': period_for(plan, 'P2', horizon),
                'horizon': horizon, 'authorizing_target_family': family,
                'relationship': ref(relationship), **direction}
    raise ResearchError('The requesting job has no eligible P1 admission for these P2 inputs')


def followup_authorization(original, job, plan, actual, saved):
    """Attempt-bound worker precheck, recorded before its own P2 access intent."""
    return {'attempt_id': job['attempt_id'], 'submission_sha256': original['record_sha256'],
            'plan_id': plan['plan_id'], 'implementation_sha256': digest(actual),
            'followup_sha256': digest(original['p2_followup']),
            'discovery': {str(h): {'relationship': ref(row[0]), 'p1': ref(row[1]),
                                  'admission': ref(row[2]), 'skipped': ref(row[3])}
                          for h,row in saved.items()}}


def _begin_followup_read(root, request_id, authorization):
    return _FOLLOWUP_READ_AUTH.set((str(Path(root).resolve()),request_id,authorization))


def _end_followup_read(token):
    _FOLLOWUP_READ_AUTH.reset(token)


def _followup_admission(root, original, job, plan, horizon, *, requirement_kind, admission):
    """Reuse the unchanged parent authority; never manufacture a child P1."""
    from data.shared_inputs import current
    from research.direction import discovery_binding, verify_followup, verify_no_prior_p2
    from runtime.execution_compatibility import authorize_execution
    from runtime.research_jobs import ResearchJobs, implementation
    if ('paired_returns' in plan or plan['intent']['expected_direction'] != DISCOVERY_DIRECTION
            or requirement_kind != 'spot_target_phase'):
        raise ResearchError('P2-only follow-up requires its original unpaired discovery-selected inputs')
    actual=implementation()
    authorize_execution(root,original,actual)
    reader=ResearchJobs(root)
    # A coordinator may publish the wait receipt while the external preparer
    # checks this request. Verify the fresh chain rather than freezing a stale
    # operational head; immutable intent and the parent bindings must match.
    job=reader._read_job(original['request_id'])
    if job is None or reader._submission(original['request_id']) != original:
        raise ResearchError('Follow-up requester changed during admission verification')
    saved=verify_followup(reader,original,plan,verify_artifacts=True)
    if horizon not in saved:
        raise ResearchError('P2 horizon is not one of this follow-up\'s pinned skipped decisions')
    binding=current(root)
    authorization=followup_authorization(original,job,plan,actual,saved)
    checked=(binding is not None and binding.role=='consumer'
             and binding.request_id==original['request_id'] and binding.implementation==actual
             and job['status'] in ('preparing','p2') and not job.get('cancel_requested')
             and job.get('shared_followup_authorization')==authorization
             and _FOLLOWUP_READ_AUTH.get()==(str(Path(root).resolve()),original['request_id'],authorization))
    # A worker already checked before recording its own access intent. Repeating
    # that check mid-read would mistake its legitimate in-flight access for an
    # earlier experiment. Publishers and new attempts must always check afresh.
    if not checked:verify_no_prior_p2(reader,original,plan,saved)
    relationship,p1,decision,skipped=saved[horizon]
    direction=discovery_binding(p1,decision,skipped=skipped)
    token_direction=(admission or {}).get('directions_by_horizon',{}).get(str(horizon))
    if token_direction is None:token_direction=(admission or {}).get('direction')
    if ((admission or {}).get('target_family','price_return') != 'price_return'
            or token_direction is not None and token_direction != direction['direction']):
        raise ResearchError('Follow-up token differs from its original admitted P1 direction')
    return {'request_id':original['request_id'],'submission_sha256':original['record_sha256'],
            'parent_request_id':original['p2_followup']['parent_request_id'],
            'parent_submission_sha256':original['p2_followup']['parent_submission_sha256'],
            'plan_id':plan['plan_id'],'phase':'P2','period':period_for(plan,'P2',horizon),
            'horizon':horizon,'authorizing_target_family':'price_return',
            'relationship':ref(relationship),**direction}


def _descriptor(requirement, implementation):
    from data.shared_inputs.contracts import descriptor
    return descriptor(requirement['kind'], requirement['inputs'], implementation)


def _enqueue(root, requirement, implementation, *, plan, phase, admission, request_id):
    from data.shared_inputs.contracts import key_for
    descriptor = _descriptor(requirement, implementation)
    key = key_for(descriptor)
    if phase == 'P2' and requirement['kind'] != 'funding':
        validate_admission(root, plan, requirement['inputs']['horizon'],
                           requirement_kind=requirement['kind'], request_id=request_id, admission=admission)
    value = _sealed({'schema': SCHEMA, 'id': key, 'created_at': _now(), 'requirement': requirement,
                     'descriptor': descriptor, 'implementation': implementation, 'plan': plan,
                     'phase': phase, 'request_id': request_id, 'admission': admission})
    existing = _publish(_base(root) / 'requests' / (key + '.json'), value)
    _checked(existing)
    if existing['descriptor'] != descriptor:
        raise ResearchError('Preparation key conflicts with an existing request')
    return {'id': key}


def request_requirement(root, requirement, implementation, plan, phase, admission=None, request_id=None):
    """Enqueue only the exact deterministic missing requirement."""
    from data.shared_inputs.contracts import validate_descriptor
    if isinstance(requirement, dict) and 'schema' in requirement:
        validate_descriptor(requirement)
        if requirement['implementation'] != implementation:
            raise ResearchError('Missing input belongs to a different implementation')
        requirement = {k: deepcopy(requirement[k]) for k in ('kind', 'inputs')}
    if type(requirement) is not dict or set(requirement) != {'kind', 'inputs'}:
        raise ResearchError('Invalid missing input requirement')
    from data.shared_inputs import targets
    if requirement['kind'] == 'funding':
        expected = (plan.get('carry_source') or {}).get('funding_snapshot') or (
            plan.get('paired_returns') or {}).get('funding_snapshot')
        if requirement['inputs'].get('funding_snapshot') != expected:
            raise ResearchError('Funding preparation differs from the frozen plan')
    else:
        h = requirement['inputs']['horizon']
        if requirement not in targets.requirements(plan, phase, horizons=[h]):
            raise ResearchError('Preparation requirement differs from the frozen plan')
    task = _enqueue(root, requirement, implementation, plan=plan, phase=phase,
                    admission=admission, request_id=request_id)
    return {'schema': SCHEMA, 'id': digest([task['id']]), 'phase': phase, 'tasks': [task],
            'requirements': [{'kind': requirement['kind'], 'key': task['id']}]}


def request(root, plan, implementation, *, phase, horizons, admission=None, request_id=None):
    from data.shared_inputs import funding, targets
    from research.inputs import _plan_id
    if type(plan) is not dict or plan.get('plan_id') != _plan_id(plan):
        raise ResearchError('Shared-input preparation requires an exact frozen plan')
    if phase not in ('P1', 'P2'):
        raise ResearchError('Unknown shared-input preparation phase')
    horizons = list(dict.fromkeys(int(h) for h in horizons))
    if not horizons or any(h not in plan.get('horizons', (1, 7, 21, 63, 252)) for h in horizons):
        raise ResearchError('Input preparation requested an unknown horizon')
    requirements = []
    funding_binding = (plan.get('carry_source') or {}).get('funding_snapshot') or (
        plan.get('paired_returns') or {}).get('funding_snapshot')
    if funding_binding:
        requirements.append(funding.requirement(funding_binding))
    for requirement in targets.requirements(plan, phase, horizons=horizons):
        if phase == 'P2':
            try:
                validate_admission(root, plan, requirement['inputs']['horizon'],
                                   requirement_kind=requirement['kind'], request_id=request_id, admission=admission)
            except ResearchError:
                if requirement['kind'] == 'total_target_phase' and (admission or {}).get('target_family') != 'total_return':
                    continue
                raise
        requirements.append(requirement)
    if phase == 'P2' and not any(r['kind'] == 'spot_target_phase' for r in requirements):
        raise ResearchError('P2 input preparation requires an admitted Target horizon')
    tasks = [_enqueue(root, r, implementation, plan=plan, phase=phase,
                      admission=admission, request_id=request_id) for r in requirements]
    return {'schema': SCHEMA, 'id': digest([t['id'] for t in tasks]), 'phase': phase,
            'tasks': tasks, 'requirements': [{'kind': r['kind'], 'key': t['id']}
                                            for r, t in zip(requirements, tasks)]}


def status(root, receipt):
    from data.shared_inputs import store
    from data.shared_inputs.contracts import MissingInput, InvalidInput, key_for
    if receipt.get('schema') != SCHEMA or receipt.get('id') != digest([t['id'] for t in receipt['tasks']]):
        raise ResearchError('Invalid preparation receipt')
    pending = []; manifests = []
    for task in receipt['tasks']:
        key = task['id']
        if not isinstance(key, str) or len(key) != 64 or any(c not in '0123456789abcdef' for c in key):
            raise ResearchError('Invalid preparation receipt artifact key')
        try:
            source = _checked(read_json(_base(root) / 'requests' / (key + '.json')))
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ResearchError('Invalid preparation receipt request sidecar') from error
        descriptor = source['descriptor']
        if key != key_for(descriptor) or source['id'] != key or (
                'descriptor' in task and task['descriptor'] != descriptor):
            raise ResearchError('Preparation receipt contains a mismatched artifact key')
        try:
            manifest = store.open_artifact(root, descriptor)
            manifests.append(store.manifest_reference(manifest))
        except MissingInput:
            path = _base(root) / 'state' / (task['id'] + '.json')
            state = read_json(path) if path.is_file() else {}
            if state.get('state') in ('failed', 'invalid'):
                return {'state': state['state'], 'blockers': state.get('blockers', [])}
            pending.append(task['id'])
        except InvalidInput as error:
            return {'state': 'invalid', 'blockers': [{'code': 'SHARED_INPUT_INVALID', 'message': str(error)}]}
    return {'state': 'pending' if pending else 'ready', 'pending': pending, 'blockers': [],
            'artifacts': manifests}


@contextmanager
def publisher_lock(root):
    path = _base(root) / 'state' / 'publisher.lock'
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            try:
                yield True
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


def process_pending(root, *, limit=1, stopped=lambda: False, audit_ready=False):
    """Separate publisher entry. No research engine, submissions or job writes."""
    from data.shared_inputs import funding, targets, store
    from data.shared_inputs.contracts import MissingInput, InvalidInput, key_for
    from runtime.research_jobs import implementation
    actual = implementation()
    processed = []
    with publisher_lock(root) as claimed:
        if not claimed:
            return []
        paths = sorted((_base(root) / 'requests').glob('*.json'), key=lambda p: p.stat().st_mtime_ns)
        for path in paths:
            if stopped() or len(processed) >= limit:
                break
            state_path = _base(root) / 'state' / path.name
            previous = read_json(state_path) if state_path.is_file() else {}
            if previous.get('state') in ('failed', 'invalid'):
                continue
            if (previous.get('state') == 'ready' and not audit_ready
                    and (_base(root) / 'artifacts' / path.stem / 'manifest.json').is_file()):
                # Publication history is not a polling worklist. Consumers still
                # verify dependencies/chunks on use; explicit audits may revisit
                # READY evidence without redoing it every publisher idle tick.
                continue
            value = _checked(read_json(path))
            if value['id'] != path.stem or key_for(value['descriptor']) != path.stem:
                raise ResearchError('Preparation task filename/key differs')
            if value.get('schema') != SCHEMA or value['implementation'] != actual:
                failure = {'state': 'failed', 'at': _now(), 'blockers': [
                    {'code': 'PREPARATION_IMPLEMENTATION_CHANGED', 'message': 'Preparation requires its exact original implementation.'}]}
                _publish(state_path, failure, mutable=True)
                processed.append({'id': value['id'], **failure})
                continue
            try:
                store.open_artifact(root, value['descriptor'])
                continue
            except MissingInput:
                pass
            except InvalidInput as error:
                result = {'state': 'invalid', 'at': _now(), 'blockers': [
                    {'code': 'SHARED_INPUT_INVALID', 'message': str(error)[:600]}]}
                _publish(_base(root) / 'state' / path.name, result, mutable=True)
                processed.append({'id': value['id'], **result})
                continue
            _publish(state_path, {'state': 'building', 'at': _now()}, mutable=True)
            try:
                requirement = value['requirement']
                if _descriptor(requirement, actual) != value['descriptor']:
                    raise ResearchError('Preparation task descriptor differs')
                if requirement['kind'] == 'funding':
                    binding = requirement['inputs']['funding_snapshot']
                    manifest = funding.prepare(root, binding, actual)
                else:
                    manifest = targets.prepare(root, requirement, actual, plan=value['plan'],
                                               request_id=value['request_id'], admission=value['admission'])
                store.open_artifact(root, value['descriptor'])
                result = {'state': 'ready', 'at': _now(), 'manifest': store.manifest_reference(manifest)}
            except Exception as error:
                result = {'state': 'failed', 'at': _now(), 'blockers': [
                    {'code': 'INPUT_PREPARATION_FAILED', 'message': str(error)[:600]}]}
            _publish(state_path, result, mutable=True)
            processed.append({'id': value['id'], **result})
    return processed
