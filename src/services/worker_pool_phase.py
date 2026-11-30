"""Native durable request-phase barriers, independent of worker status messages."""
from copy import deepcopy
from pathlib import Path

from research.contracts import DISCOVERY_DIRECTION, ref
from runtime.worker_pool_registry import PoolConflict
from runtime.worker_pool_broker import witness


def relationships(plan):
    from research.paired_returns import branch_plan
    from research.store import record_value
    families = plan.get('paired_returns', {}).get('families', ['price_return'])
    for family in families:
        branch = branch_plan(plan, family) if 'paired_returns' in plan else plan
        for horizon in plan['horizons']:
            value = {'recipe': branch['recipe'], 'scope': branch['scope'], 'mode': branch['mode'],
                'target_family': family, 'horizon': horizon, 'horizon_unit': 'scheduled_weekdays',
                'members': [m['instrument_id'] for m in branch['members']],
                'targets': [m['targets'][str(horizon)]['definition'] for m in branch['members']],
                'expected_direction': branch['intent']['expected_direction']}
            if 'feature_application' in branch: value['feature_application'] = branch['feature_application']
            yield horizon, family, record_value('relationship', value, value), branch


def relationship_map(plan):
    return {record['id']: (record, branch) for _, _, record, branch in relationships(plan)}


class RelationshipContext:
    """One trusted operation's immutable scope, never cached evidence or heads."""
    def __init__(self, original, build):
        self._request = original.get('request_id')
        self._submission = original.get('record_sha256')
        self._plan = deepcopy(original['frozen_plan'])
        self._values = build(self._plan)

    def for_original(self, original):
        if (original.get('request_id') != self._request or original.get('record_sha256') != self._submission
                or original['frozen_plan'] != self._plan):
            raise PoolConflict('Relationship context differs from its verified request/submission/plan')
        return self._values


def phase_state(jobs, rid, *, results=None, relationship_context=None, read_proof=None):
    from research.record_reads import operation
    with operation(jobs.root) as reads:
        value = _phase_state(jobs, rid, results=results, relationship_context=relationship_context)
    if read_proof is not None: read_proof.merge(reads.proof)
    return value


def _phase_state(jobs, rid, *, results=None, relationship_context=None):
    """Verify original phase closures; no sample loading, reconstruction or kernel."""
    from research.direction import discovery_binding
    original = jobs._submission(rid); plan = original['frozen_plan']
    relations = (relationship_context.for_original(original) if relationship_context is not None
                 else relationship_map(plan))
    snapshot = getattr(jobs._execution_snapshot, 'value', None)
    bindings = jobs._read_job(rid).get('results', []) if results is None else results
    jobs._execution_snapshot.value = {'request_id': rid, 'results': deepcopy(bindings)}
    pending, missing, files = [], [], {}
    try:
        for relationship, branch in relations.values():
            horizon, family = relationship['body']['horizon'], relationship['body']['target_family']
            saved = jobs._saved_phase_result(rid, relationship, 'P1')
            if saved is None:
                missing.append({'horizon': horizon, 'target_family': family}); continue
            first, admission = saved['trial'], saved['admission']
            records = [('link', saved['link']), ('trial', first), ('admission', admission)]
            if first['body']['admission'] == 'admitted':
                direction = discovery_binding(first, admission) if plan['intent']['expected_direction'] == DISCOVERY_DIRECTION else None
                needs = direction is not None if plan['intent']['expected_direction'] == DISCOVERY_DIRECTION else True
                validations = [jobs.store.resolve('validation', value) for value in saved['link']['body'].get('validation_results', [])]
                precheck = next((value for value in validations if value['body'].get('evaluation_trial') is None), None)
                if precheck:
                    needs = False; records.append(('validation', precheck))
                elif plan['intent']['expected_direction'] == DISCOVERY_DIRECTION and direction is None:
                    # An admitted trial with no usable effect still requires its
                    # native UNRESOLVED precheck. A crash before that publication
                    # must resume P1, never silently close the request.
                    missing.append({'horizon': horizon, 'target_family': family,
                                    'reason': 'native_precheck_missing'})
                if needs:
                    second = jobs._saved_phase_result(rid, relationship, 'P2')
                    if second is None:
                        pending.append({'horizon': horizon, 'target_family': family,
                            'direction': direction['direction'] if direction else plan['intent']['expected_direction'],
                            'discovery_trial': ref(first), 'admission': ref(admission)})
                    else:
                        records.extend([('link', second['link']), ('trial', second['trial']), ('validation', second['validation'])])
            for kind, record in records:
                path = jobs.store.path(kind, record['id']); files[str(path)] = witness(path)
                if kind == 'trial':
                    implementation = jobs.store.path('implementation', record['scientific_key']['implementation']['id'])
                    files[str(implementation)] = witness(implementation)
                    for binding in record['body']['artifact_manifests']:
                        manifest = jobs.root/'storage/catalog/trial_artifacts'/binding['id']/'manifest.json'
                        files[str(manifest)] = witness(manifest)
                        artifact = jobs.store.verify_artifact(binding)
                        for member in artifact['members']:
                            sha = member['blob_sha256']; path = jobs.root/f'storage/payloads/sha256/{sha[:2]}/{sha}.json'
                            files[str(path)] = witness(path)
        return {'p1_complete': not missing, 'missing_p1': missing, 'pending_p2': pending,
                'complete': not missing and not pending, 'file_witnesses': files}
    finally:
        if snapshot is None: jobs._execution_snapshot.__dict__.pop('value', None)
        else: jobs._execution_snapshot.value = snapshot


def recheck(files):
    if any(witness(Path(path)) != expected for path, expected in files.items()):
        raise PoolConflict('A validated native phase closure changed before acceptance')
