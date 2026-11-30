"""Native job projections derived from immutable evidence, never worker claims.

Validation runs outside publication guards. Apply receives a trusted proof, checks
precise witnesses under research-writer -> registry, and appends at most one native
event per accepted intent. Only recovery scans the requesting attempt's events.
"""
from copy import deepcopy
import json
from pathlib import Path
import sqlite3

from research.contracts import canonical, digest, ref, DISCOVERY_DIRECTION
from research.store import PREFIX, record_value, install_bytes, read_json
from research.schedule import period_for
from runtime.worker_pool_registry import PoolConflict, _decode
from runtime.worker_pool_broker import witness
from services.worker_pool_phase import phase_state, recheck

UPDATE_FIELDS = frozenset(('status', 'stage', 'message', 'mode', 'plan', 'horizons',
                          'progress', 'results', 'blockers', 'shared_inputs_wait'))
BRANCH_FIELDS = frozenset(('p1_status', 'p2_status', 'discovery_direction'))
NONTERMINAL = frozenset(('pending', 'running'))
TERMINAL = frozenset(('succeeded', 'failed', 'blocked', 'cancelled'))
MAX_REFS = 10000


def _require(value, message):
    if not value: raise PoolConflict(message)


def _watch(files, path):
    value = witness(path)
    _require(files.setdefault(str(path), value) == value, 'Native authority changed during validation')


def _directory_witness(path):
    info = Path(path).stat(follow_symlinks=False)
    return [info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns, info.st_ctime_ns]


def _head_paths(broker, original, job, files):
    _watch(files, broker.root/'storage/catalog/submissions'/(original['request_id']+'.json'))
    _watch(files, broker.jobs._job_path(original['request_id']))
    _watch(files, broker.root/'storage/catalog/attempts'/job['attempt_id']/'events'/
           ('RESEVENT_'+job['event_sha256']+'.json'))


def _committed_refs(broker, task):
    # A consistent, bounded read snapshot. No registry writer/commit guard is
    # held while parsing/verifying native scientific records.
    db = sqlite3.connect(broker.registry.path.resolve().as_uri()+'?mode=ro', uri=True)
    try:
        rows = db.execute("SELECT acknowledgement FROM commit_intents WHERE task_id=? AND state='committed' AND operation='publish_files' AND json_extract(proposal,'$.claim.attempt_id')=? ORDER BY created,id LIMIT ?",
                          (task['id'], task['attempt_id'], MAX_REFS+1)).fetchall()
    finally:
        db.close()
    _require(len(rows) <= MAX_REFS, 'Native publication reference budget exceeded; inspect before retry')
    refs = []
    for row in rows:
        ack = json.loads(row[0])
        native = ack.get('native', {}) if isinstance(ack, dict) else {}
        if native.get('native_kind') == 'research_record': refs.extend(native.get('references', []))
    return refs


def _evidence(broker, original, task, bindings, files, relationship_context):
    store, plan = broker.jobs.store, original['frozen_plan']
    relations = relationship_context.for_original(original)
    records, links = {}, {}
    prefix = {value+'_': kind for kind, value in PREFIX.items()}

    def visit(kind, binding):
        key = (kind, binding['id'], binding.get('content_sha256'))
        if key in records: return records[key]
        value = store.resolve(kind, binding); records[key] = value
        _watch(files, store.path(kind, value['id']))
        if kind == 'relationship':
            expected = relations.get(value['id'])
            _require(expected is not None and expected[0] == value, 'Job result crosses its frozen relationship')
        elif kind == 'trial':
            relationship = visit('relationship', value['scientific_key']['relationship'])
            branch = relations[relationship['id']][1]; h = relationship['body']['horizon']
            stage = value['body']['stage']; k = value['scientific_key']
            _require(stage in ('P1', 'P2') and k['stage'] == stage and k['horizon'] == h
                     and k['period'] == period_for(branch, stage, h)
                     and k['research_spec'] == {'id': original['research_spec']['id'],
                         'version': original['research_spec']['version'], 'content_sha256': digest(original['research_spec'])}
                     and k['targets'] == [{'instrument': m['instrument_id'], 'binding': m['targets'][str(h)]}
                                         for m in branch['members']], 'Trial projection changes its frozen phase/spec/Targets')
            executor = visit('implementation', k['implementation'])
            _require(executor['body'] == original['implementation'], 'Trial projection changes its accepted implementation')
        elif kind == 'implementation':
            _require(value['body'] == original['implementation'], 'Foreign implementation reference')
        elif kind == 'link':
            broker._bound_record(kind, value, original, task, relationship_context=relationship_context)
            visit('relationship', value['body']['relationship']); links[value['id']] = value
            for item in value['body']['trial_results']: visit('trial', item)
            for item in value['body']['admission_results']: visit('admission', item)
            for item in value['body']['validation_results']: visit('validation', item)
        elif kind == 'admission':
            broker._bound_record(kind, value, original, task, relationship_context=relationship_context)
            first = visit('trial', value['body']['trial'])
            _require(first['body']['stage'] == 'P1' and value['body']['relationship'] == first['scientific_key']['relationship']
                     and value['body']['decision'] == first['body']['admission'], 'Admission projection differs from its P1')
        elif kind == 'validation':
            broker._bound_record(kind, value, original, task, relationship_context=relationship_context)
            first = visit('trial', value['body']['discovery_trial'])
            _require(value['body']['relationship'] == first['scientific_key']['relationship'], 'Validation projection crosses discovery')
            if value['body'].get('evaluation_trial'):
                second = visit('trial', value['body']['evaluation_trial'])
                _require(second['body']['stage'] == 'P2' and second['scientific_key']['discovery_trial'] == ref(first)
                         and second['body']['decision'] == value['body']['decision'], 'Validation projection differs from its evaluation')
        return value

    for binding in bindings: visit('link', binding)
    for binding in _committed_refs(broker, task):
        kind = next((kind for start, kind in prefix.items() if binding.get('id', '').startswith(start)), None)
        if kind in ('trial', 'admission', 'validation', 'link'): visit(kind, binding)
    branches = {}
    from research.direction import discovery_binding
    for relationship, _ in relations.values():
        rid = ref(relationship); rows = [v for (kind, _, _), v in records.items() if kind == 'trial' and v['scientific_key']['relationship'] == rid]
        first = [v for v in rows if v['body']['stage'] == 'P1']; second = [v for v in rows if v['body']['stage'] == 'P2']
        _require(len(first) <= 1 and len(second) <= 1, 'Conflicting native trials for one frozen branch')
        p1 = first[0] if first else None; p2 = second[0] if second else None
        admissions = [v for (kind, _, _), v in records.items() if kind == 'admission' and p1 and v['body']['trial'] == ref(p1)]
        validations = [v for (kind, _, _), v in records.items() if kind == 'validation' and p1 and v['body']['discovery_trial'] == ref(p1)]
        _require(len(admissions) <= 1 and len(validations) <= 1, 'Conflicting native decisions for one frozen branch')
        admission = admissions[0] if admissions else None; validation = validations[0] if validations else None
        direction = discovery_binding(p1, admission) if p1 and admission and p1['body']['admission'] == 'admitted' else None
        # A decision becomes displayable only with its native immutable link.
        linked = [v for v in links.values() if v['body']['relationship'] == rid]
        p1_linked = p1 and admission and any(ref(p1) in v['body']['trial_results'] and ref(admission) in v['body']['admission_results'] for v in linked)
        validation_linked = validation and any(ref(validation) in v['body']['validation_results'] for v in linked)
        branches[(relationship['body']['horizon'], relationship['body']['target_family'])] = {
            'p1': p1, 'admission': admission, 'p2': p2, 'validation': validation,
            'direction': direction, 'p1_status': p1['body']['admission'] if p1_linked else None,
            'p2_status': ('not_admitted' if p1_linked and p1['body']['admission'] != 'admitted' else
                          validation['body']['decision'] if validation_linked else None)}
    return branches, links


def _link_evidence(value):
    return {digest(r) for name in ('trial_results', 'admission_results', 'validation_results') for r in value['body'][name]}


def _result_links(broker, original, task, current, proposed, files, relationship_context):
    _require(isinstance(proposed, list) and len(proposed) <= 2*len(original['frozen_plan']['horizons']), 'Invalid native result list')
    values, by_relation = [], {}
    for binding in proposed:
        value = broker.jobs.store.resolve('link', binding)
        broker._bound_record('link', value, original, task, relationship_context=relationship_context)
        _watch(files, broker.jobs.store.path('link', value['id']))
        key = digest(value['body']['relationship'])
        _require(key not in by_relation, 'Duplicate result relationship')
        by_relation[key] = value; values.append(value)
    for binding in current:
        previous = broker.jobs.store.resolve('link', binding); key = digest(previous['body']['relationship'])
        _watch(files, broker.jobs.store.path('link', previous['id']))
        _require(key in by_relation and _link_evidence(previous) <= _link_evidence(by_relation[key]),
                 'Worker cannot drop/regress committed scientific result links')
    return values


def _branch(requested, previous, evidence, task, *, complete=False):
    _require(isinstance(requested, dict) and not set(requested)-BRANCH_FIELDS, 'Unknown horizon branch field')
    result = dict(previous)
    for name, value in requested.items():
        if name == 'discovery_direction':
            _require(evidence['direction'] is not None and value == evidence['direction']['direction'],
                     'Projected direction differs from native P1 evidence')
            result[name] = value; continue
        _require(isinstance(value, str), 'Horizon status must be a native label')
        expected = evidence[name]
        if value in NONTERMINAL:
            if name == 'p1_status' and value == 'running':
                _require(task['phase'] == 'P1', 'P2 task cannot start/recompute P1')
            if name == 'p2_status' and value == 'running':
                _require(task['phase'] == 'P2' and evidence['p1_status'] == 'admitted'
                         and evidence['direction'] is not None, 'P2 running lacks its own admitted discovery')
            # Native retries may ask to redisplay running before discovering a
            # saved branch. Preserve its verified terminal projection instead.
            if previous.get(name) not in NONTERMINAL and previous.get(name) is not None:
                _require(previous[name] == expected, 'Prior terminal projection conflicts with native evidence')
                result[name] = previous[name]
            else: result[name] = value
        else:
            _require(expected is not None and value == expected, 'Horizon terminal label lacks matching native evidence')
            if name == 'p2_status' and value != 'not_admitted' and evidence['p2'] is not None:
                _require(task['phase'] == 'P2', 'P1 task cannot publish a P2 evaluation status')
            result[name] = value
    if complete:
        _require(evidence['p1_status'] is not None and evidence['p2_status'] is not None,
                 'Complete projection requires all native branch decisions')
        result.update(p1_status=evidence['p1_status'], p2_status=evidence['p2_status'])
    return result


def _horizons(proposed, current, plan, branches, task, *, complete=False):
    _require(isinstance(proposed, list) and len(proposed) == len(plan['horizons'])
             and [v.get('horizon') for v in proposed] == plan['horizons'], 'Horizon roster differs from its frozen plan')
    old = {v['horizon']: v for v in current}; result = []
    paired = 'paired_returns' in plan
    for row in proposed:
        h = row['horizon']; prior = old[h]
        if paired:
            if 'paired_targets' not in row:
                _require(row.get('p1_status') == row.get('p2_status') == 'pending',
                         'Paired terminal/running aggregate requires exact native family states')
                row = dict(row, paired_targets={family: {'p1_status': 'pending', 'p2_status': 'pending'}
                                                for family in plan['paired_returns']['families']})
            _require(set(row) <= {'horizon', 'paired_targets', 'p1_status', 'p2_status'}
                     and set(row.get('paired_targets', {})) == set(plan['paired_returns']['families']), 'Paired horizon families differ')
            families = {family: _branch(row['paired_targets'][family], prior.get('paired_targets', {}).get(family,
                        {'p1_status': prior['p1_status'], 'p2_status': prior['p2_status']}), branches[(h, family)], task, complete=complete)
                        for family in plan['paired_returns']['families']}
            value = {'horizon': h, 'paired_targets': families}
            for name in ('p1_status', 'p2_status'):
                labels = [v[name] for v in families.values()]
                aggregate = 'complete' if all(v not in NONTERMINAL for v in labels) else 'running' if 'running' in labels else 'pending'
                _require(name not in row or row[name] == aggregate or complete, 'Paired aggregate status differs from native branches')
                value[name] = aggregate
        else:
            _require(set(row) <= {'horizon', *BRANCH_FIELDS}, 'Unknown horizon projection field')
            value = dict(horizon=h, **_branch({k: v for k, v in row.items() if k != 'horizon'},
                {k: v for k, v in prior.items() if k != 'horizon'}, branches[(h, 'price_return')], task, complete=complete))
        result.append(value)
    return result


def _progress(horizons):
    return {'completed': sum(row['p1_status'] not in NONTERMINAL and row['p2_status'] not in NONTERMINAL for row in horizons),
            'total': len(horizons)}


def _recover_event(broker, task, intent_id, current, proposed, files):
    folder = broker.root/'storage/catalog/attempts'/task['attempt_id']/'events'
    paths = sorted(folder.glob('RESEVENT_*.json'))
    _require(len(paths) <= MAX_REFS, 'Request event recovery budget exceeded')
    found = []
    for path in paths:
        event = read_json(path)
        if (event.get('job', {}).get('pool_commit_intent') != intent_id
                or event['job'].get('pool_commit_sequence') != event.get('sequence')): continue
        _require(event['request_id'] == task['request_id'] and event['job']['attempt_id'] == task['attempt_id']
                 and path.name == 'RESEVENT_'+digest(event)+'.json'
                 and path.read_bytes() == canonical(event)+b'\n', 'Invalid native intent recovery event')
        projection = dict(event['job'], sequence=event['sequence'], event_sha256=digest(event))
        expected = {k: v for k, v in proposed.items() if k not in ('sequence', 'event_sha256', 'updated_at')}
        expected['pool_commit_intent'] = intent_id
        expected['pool_commit_sequence'] = current['sequence']+1
        _require({k: v for k, v in event['job'].items() if k != 'updated_at'} == expected
                 and event['previous'] == current['event_sha256'] and event['sequence'] == current['sequence']+1,
                 'Recovered native intent does not continue its original verified head')
        _watch(files, path); found.append(projection)
    _require(len(found) <= 1, 'Conflicting durable native events for one commit intent')
    return found[0] if found else None


def validate(broker, operation, payload, task, *, intent_id=None, recovery=False):
    from research.record_reads import operation as record_operation
    with record_operation(broker.root) as reads:
        proof = _validate(broker, operation, payload, task, intent_id=intent_id, recovery=recovery)
    proof['record_reads'] = reads.proof
    return proof


def _validate(broker, operation, payload, task, *, intent_id=None, recovery=False):
    _require(operation in ('update', 'horizon', 'sample_access', 'checkpoint'), 'Unknown native mutation')
    _require(isinstance(payload, dict), 'Native mutation needs bounded control metadata')
    allowed = {'request_id', 'expected_checkpoint'} | ({'changes'} if operation == 'update' else
              {'horizon', 'changes'} if operation == 'horizon' else
              {'phase', 'horizon', 'plan', 'direction_binding'} if operation == 'sample_access' else set())
    _require(not set(payload)-allowed, 'Unknown native mutation payload field')
    job_path = broker.jobs._job_path(task['request_id'])
    submission_path = broker.root/'storage/catalog/submissions'/(task['request_id']+'.json')
    files = {str(job_path): witness(job_path), str(submission_path): witness(submission_path)}
    event_directory = broker.root/'storage/catalog/attempts'/task['attempt_id']/'events'
    directory_before = _directory_witness(event_directory)
    original, job = broker._research(task, payload); plan = original['frozen_plan']
    _head_paths(broker, original, job, files)
    authoritative = broker.jobs._read_job(task['request_id'])
    _require(_directory_witness(event_directory) == directory_before, 'Native event generation changed during head validation')
    _head_paths(broker, original, job, files)
    _require(recovery or authoritative == job, 'Native projection is behind its authoritative event head; reconcile before execution')
    changes = payload.get('changes', {})
    _require(isinstance(changes, dict), 'Mutation changes must be an object')
    if operation in ('update', 'horizon'):
        _require(not set(changes)-(UPDATE_FIELDS if operation == 'update' else BRANCH_FIELDS),
                 'Worker cannot change frozen/native-owned fields')
    for name in ('stage', 'message'):
        _require(name not in changes or isinstance(changes[name], str) and len(changes[name]) <= 4096,
                 'Invalid bounded job text')
    if operation == 'update':
        stage = changes.get('stage', '')
        _require(not stage.startswith('P1') or task['phase'] == 'P1', 'P2 task cannot enter P1 preparation')
        _require(not stage.startswith('P2') or task['phase'] == 'P2', 'P1 task cannot enter P2 preparation')
        if 'blockers' in changes:
            value = changes['blockers']
            _require(isinstance(value, list) and len(value) <= 256
                     and all(isinstance(row, dict) and isinstance(row.get('code'), str)
                             and isinstance(row.get('message'), str) for row in value)
                     and len(canonical(value)) <= 64*1024, 'Invalid bounded operational blockers')
    proof = {'operation': operation, 'payload': deepcopy(payload), 'task_id': task['id'],
             'attempt_id': task['attempt_id'], 'intent_id': intent_id, 'job': deepcopy(job),
             'files': files, 'proposed': deepcopy(job), 'exposure': None, 'replay': False, 'noop': False}
    proof['directories'] = {str(event_directory): directory_before}
    def relations():
        if 'relationship_context' not in proof:
            proof['relationship_context'] = broker._relationship_context(original)
        return proof['relationship_context']
    if (intent_id is not None and job.get('pool_commit_intent') == intent_id
            and job.get('pool_commit_sequence') == job['sequence'] and authoritative == job):
        proof['replay'] = True
        if operation == 'update' and payload.get('changes', {}).get('status') == 'succeeded':
            state = phase_state(broker.jobs, task['request_id'], results=job['results'], relationship_context=relations())
            _require(state['complete'], 'Recovered success lacks its full native closure'); files.update(state['file_witnesses'])
        return proof
    if job['status'] in TERMINAL:
        if (job['status'] == 'cancelled' and operation == 'update' and changes.get('status') == 'cancelled'
                and not set(changes)-{'status','stage','message'}):
            proof['noop'] = True; return proof
        raise PoolConflict('Terminal native jobs cannot be changed by a late worker')
    if job.get('cancel_requested'):
        _require(operation == 'update' and changes.get('status') == 'cancelled' and not set(changes)-{'status','stage','message'},
                 'Cancelled request cannot become scientific success')
    if operation == 'checkpoint':
        proof['noop'] = True; return proof
    if operation == 'sample_access':
        from research.paired_returns import branch_plan
        from runtime.input_preparation import validate_admission
        from research.direction import discovery_binding
        phase, h, supplied = payload['phase'], payload['horizon'], payload['plan']
        family = supplied.get('paired_execution', {}).get('family')
        _require(family in plan['paired_returns']['families'] if 'paired_returns' in plan else family is None,
                 'Sample access must name its exact frozen Target family')
        expected = branch_plan(plan, family) if family else plan
        _require(phase == task['phase'] and supplied == expected and h in plan['horizons'], 'Sample access leaves the frozen own phase')
        if phase == 'P2':
            state = phase_state(broker.jobs, task['request_id'], results=job['results'], relationship_context=relations())
            _require(state['p1_complete'], 'P2 access precedes the complete own P1 barrier'); files.update(state['file_witnesses'])
            authority = validate_admission(broker.root, plan, h,
                requirement_kind='total_target_phase' if family == 'total_return' else 'spot_target_phase', request_id=task['request_id'],
                admission={'plan_id': plan['plan_id'], 'admitted_horizons': [h], 'target_family': family or 'price_return'})
            if plan['intent']['expected_direction'] == DISCOVERY_DIRECTION:
                binding = {k: authority[k] for k in ('policy','direction','discovery_trial','admission')}
                _require(payload.get('direction_binding') == binding, 'Sample direction is not its exact originating P1 binding')
            else: _require(payload.get('direction_binding') is None, 'Fixed-direction sample cannot import another discovery binding')
        else: _require(payload.get('direction_binding') is None, 'P1 sample cannot inherit a P2 direction binding')
        body = {'event': 'sample_access_started', 'plan_id': supplied['plan_id'], 'period': period_for(supplied, phase, h),
                'classification': supplied['profile']['exposure_classification'],
                'description': 'Access intent recorded before loading; interruption means exposure is possible, not certified untouched.'}
        if payload.get('direction_binding') is not None: body['direction_binding'] = payload['direction_binding']
        key = {'request_id': task['request_id'], 'attempt_id': task['attempt_id'], 'phase': phase, 'horizon': h}
        if family: key['target_family'] = family; body['paired_execution'] = supplied['paired_execution']
        record = record_value('exposure', key, body); path = broker.jobs.store.path('exposure', record['id'])
        if path.exists():
            _require(broker.jobs.store.get('exposure', record['id']) == record, 'Existing sample exposure conflicts')
            _watch(files, path)
        proof['exposure'] = {'path': str(path), 'record': record, 'bytes': canonical(record)+b'\n'}
    else:
        _require(not set(changes)-(UPDATE_FIELDS if operation == 'update' else BRANCH_FIELDS), 'Worker cannot change frozen/native-owned fields')
        proposed = proof['proposed']
        if operation == 'update':
            for name in ('stage','message'):
                _require(name not in changes or isinstance(changes[name], str) and len(changes[name]) <= 4096, 'Invalid bounded job text')
            _require('mode' not in changes or changes['mode'] == plan['mode'], 'Worker changed the frozen mode')
            if 'plan' in changes:
                value = broker.jobs.store.resolve('plan', changes['plan'])
                _require(value['body'] == plan, 'Worker changed the frozen plan'); _watch(files, broker.jobs.store.path('plan', value['id']))
            status = changes.get('status', job['status'])
            _require(status in ('resolving','preparing','p1','p2','waiting_for_inputs','succeeded','blocked','failed','cancelled'), 'Unknown native job status')
            _require(status != 'p2' or task['phase'] == 'P2', 'P1 task cannot enter P2')
            _require(status != 'p1' or task['phase'] == 'P1', 'P2 task cannot reenter P1')
            _require(status != 'cancelled' or job.get('cancel_requested'), 'Worker cannot invent external cancellation')
            proposed.update(deepcopy(changes))
        else:
            h = payload['horizon']; _require(type(h) is int and h in plan['horizons'], 'Unknown frozen horizon')
            for row in proposed['horizons']:
                if row['horizon'] == h: row.update(deepcopy(changes))
        _result_links(broker, original, task, job['results'], proposed['results'], files, relations())
        branches, links = _evidence(broker, original, task, [*job['results'], *proposed['results']], files, relations())
        complete = proposed['status'] == 'succeeded'
        if complete or task['phase'] == 'P2' and proposed['status'] not in ('blocked','failed','cancelled'):
            state = phase_state(broker.jobs, task['request_id'], results=proposed['results'], relationship_context=relations())
            _require(state['complete'] if complete else state['p1_complete'], 'Success/P2 requires its complete native phase closure')
            files.update(state['file_witnesses'])
        proposed['horizons'] = _horizons(proposed['horizons'], job['horizons'], plan, branches, task, complete=complete)
        progress = _progress(proposed['horizons'])
        if operation == 'update' and 'progress' in changes:
            supplied = changes['progress']
            _require(supplied == progress or supplied == {'completed_horizons': progress['completed'], 'total_horizons': progress['total']},
                     'Worker progress differs from native horizon states')
        proposed['progress'] = progress
        if 'shared_inputs_wait' in changes and changes['shared_inputs_wait'] is not None:
            wait = changes['shared_inputs_wait']
            _require(isinstance(wait, dict) and wait.get('phase') == task['phase']
                     and isinstance(wait.get('horizons'), list) and all(type(h) is int for h in wait['horizons'])
                     and set(wait['horizons']) <= set(plan['horizons']),
                     'Input wait leaves the own frozen phase/horizons')
    if recovery and intent_id:
        proof['orphan'] = _recover_event(broker, task, intent_id, job, proof['proposed'], files)
        _require(authoritative == job or proof['orphan'] == authoritative,
                 'Another authoritative native event precedes this recovery; preserve it for review')
    return proof


def apply(broker, operation, payload, task, intent_id, proof):
    """Call only under native research writer and the claim/revocation guard."""
    _require(proof is not None and proof['operation'] == operation and proof['payload'] == payload
             and proof['task_id'] == task['id'] and proof['attempt_id'] == task['attempt_id']
             and proof['intent_id'] in (None, intent_id), 'Missing/mismatched trusted mutation validation proof')
    proof['record_reads'].recheck()
    recheck(proof['files'])
    _require(all(_directory_witness(path) == value for path, value in proof['directories'].items()),
             'Native event generation changed before mutation acceptance')
    job = deepcopy(proof['job'])
    if not proof['replay'] and not proof['noop']:
        if proof['exposure'] is not None:
            install_bytes(Path(proof['exposure']['path']), proof['exposure']['bytes'])
        if proof.get('orphan') is not None:
            job = proof['orphan']
            install_bytes(broker.jobs._job_path(task['request_id']), canonical(job)+b'\n', mutable=True)
        else:
            job = deepcopy(proof['proposed']); job['pool_commit_intent'] = intent_id
            job['pool_commit_sequence'] = job['sequence']+1
            job = broker.jobs._append(job)
    previous = task.get('checkpoint') or {}
    return {'checkpoint': {'operation_sequence': previous.get('operation_sequence', 0)+1,
                          'job': {k: job[k] for k in ('attempt_id','sequence','event_sha256')}}, 'job': job}


def _recovery_groups(broker, task_ids):
    if task_ids is not None:
        task = broker.registry.task(task_ids[0])
        _require(task is not None and task['kind'] == 'research', 'Scoped recovery needs its own research phase')
        yield task['request_id'], [task]
        return
    seen, after = set(), None
    while True:
        page = broker.registry.tasks(states=('ready','waiting','running','suspect','paused','failed'), limit=128, after=after)
        if not page: return
        for task in page:
            rid = task['request_id']
            if task['kind'] != 'research' or rid in seen: continue
            seen.add(rid)
            db = sqlite3.connect(broker.registry.path.resolve().as_uri()+'?mode=ro', uri=True)
            db.row_factory = sqlite3.Row
            try:
                own = [_decode(row) for row in db.execute("SELECT * FROM tasks WHERE request_id=? AND state NOT IN ('completed','cancelled') ORDER BY phase LIMIT 3", (rid,))]
            finally: db.close()
            _require(len(own) <= 2, 'Conflicting canonical phase tasks for one request')
            yield rid, own
        after = page[-1]['id']


def _dead_claim(broker, claim, identity, db=None):
    from services.worker_pool_os import same_process
    if db is None:
        connection = sqlite3.connect(broker.registry.path.resolve().as_uri()+'?mode=ro', uri=True)
        connection.row_factory = sqlite3.Row
    else: connection = db
    try:
        row = connection.execute('SELECT * FROM claims WHERE task_id=?', (claim['task_id'],)).fetchone()
        worker = connection.execute('SELECT session_id,body FROM workers WHERE id=?', (claim['worker_id'],)).fetchone()
        fields = ('task_id','token','epoch','worker_id','session_id','attempt_id')
        _require(row is not None and all(row[k] == claim[k] for k in fields)
                 and row['epoch'] == broker.registry.epoch and row['state'] in ('active','suspect'),
                 'Scoped recovery claim was revoked/reassigned')
        _require(worker is not None and worker['session_id'] == claim['session_id']
                 and json.loads(worker['body'])['process_identity'] == identity and not same_process(identity),
                 'Scoped recovery requires the exact registered ended process')
    finally:
        if db is None: connection.close()


def recover_native_projections(broker, *, task_ids=None, claim=None, process_identity=None):
    """Project already accepted same-attempt links; never execute missing science.

    Global caller proves all processes ended after intent reconciliation; mode
    must stay paused. Scoped mode permits only one exact current claim whose
    registered process is independently proved ended, while unrelated work runs.
    Returns compact repair receipts, and [] when no native projection needs repair.
    """
    scoped = task_ids is not None
    if scoped:
        _require(isinstance(task_ids, (list, tuple)) and len(task_ids) == 1 and claim is not None
                 and process_identity is not None and task_ids[0] == claim['task_id'], 'Scoped recovery requires one exact ended claim')
        _dead_claim(broker, claim, process_identity)
    else:
        _require(claim is None and process_identity is None and broker.registry.mode() == 'paused',
                 'Global native projection recovery requires a paused coordinator')
    repaired = []
    for rid, tasks in _recovery_groups(broker, task_ids):
        from runtime.input_preparation import _job_evidence
        original, job = _job_evidence(broker.root, rid)
        if job['status'] in TERMINAL or job.get('cancel_requested'): continue
        tasks = [task for task in tasks if task['attempt_id'] == job['attempt_id']
                 and task['body']['submission_sha256'] == original['record_sha256']]
        if not tasks: continue
        task = next((value for value in tasks if value['phase'] == 'P2'), tasks[0])
        relationship_context = broker._relationship_context(original)
        by_relation, order = {}, []
        candidates = list(job['results'])
        for value in tasks:
            candidates.extend(binding for binding in _committed_refs(broker, value)
                              if binding.get('id', '').startswith(PREFIX['link']+'_'))
        for binding in candidates:
            link = broker.jobs.store.resolve('link', binding)
            broker._bound_record('link', link, original, task, relationship_context=relationship_context)
            key = digest(link['body']['relationship'])
            if key not in by_relation:
                by_relation[key] = link; order.append(key); continue
            previous = by_relation[key]
            old, new = _link_evidence(previous), _link_evidence(link)
            _require(old <= new or new <= old, 'Conflicting accepted native link closures require review')
            if old < new: by_relation[key] = link
        merged = [ref(by_relation[key]) for key in order]
        current_head = {k: job[k] for k in ('attempt_id','sequence','event_sha256')}
        checkpoint_repair = (str(job.get('pool_commit_intent', '')).startswith('RECOVER_LINKS_')
            and job.get('pool_commit_sequence') == job['sequence']
            and any((value['checkpoint'] or {}).get('job') != current_head for value in tasks))
        if merged == job['results'] and not checkpoint_repair: continue
        intent_id = (job['pool_commit_intent'] if checkpoint_repair else
            'RECOVER_LINKS_'+digest({'request_id': rid, 'attempt_id': job['attempt_id'],
                                   'previous': job['event_sha256'], 'results': merged}))
        payload = {'request_id': rid, 'changes': {'results': merged}}
        proof = validate(broker, 'update', payload, task, intent_id=intent_id, recovery=True)
        # All accepted available closures are verified outside serial guards.
        state = phase_state(broker.jobs, rid, results=merged,
                            relationship_context=proof.get('relationship_context') or relationship_context,
                            read_proof=proof['record_reads'])
        proof['files'].update(state['file_witnesses'])
        with broker._writer(), broker.registry.guard() as guard:
            db = guard.connection; broker.registry._coordinator(db)
            if scoped: _dead_claim(broker, claim, process_identity, db)
            else: _require(broker.registry._meta(db, 'mode') == 'paused', 'Pool resumed during native projection recovery')
            for value in tasks:
                current = db.execute('SELECT attempt_id,checkpoint,body FROM tasks WHERE id=?', (value['id'],)).fetchone()
                _require(current is not None and current['attempt_id'] == value['attempt_id']
                         and json.loads(current['checkpoint']) == value['checkpoint'] and json.loads(current['body']) == value['body'],
                         'Native phase binding changed during projection recovery')
                _require(db.execute("SELECT 1 FROM commit_intents WHERE task_id=? AND state NOT IN ('committed','aborted') LIMIT 1",
                                    (value['id'],)).fetchone() is None, 'Finish accepted native intents before projecting links')
            result = apply(broker, 'update', payload, task, intent_id, proof)
            head = {k: result['job'][k] for k in ('attempt_id','sequence','event_sha256')}
            for value in tasks:
                checkpoint = deepcopy(value['checkpoint'] or {})
                checkpoint.update(operation_sequence=checkpoint.get('operation_sequence', 0)+1, job=head)
                guard.checkpoint(value['id'], checkpoint)
                guard.event('native_projection_recovered', value['id'], {'request_id': rid,
                    'attempt_id': job['attempt_id'], 'marker': intent_id, 'job': head, 'results': merged})
        repaired.append({'request_id': rid, 'attempt_id': job['attempt_id'], 'marker': intent_id,
                         'job': head, 'results': merged, 'tasks': [v['id'] for v in tasks],
                         'reused_original_event': proof.get('orphan') is not None or proof['replay']})
    return repaired
