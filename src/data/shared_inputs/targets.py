"""Prepared phase-safe return labels, shared across compatible research jobs.

The original independent verifiers remain the producer/audit oracle. Consumers
only read sealed phase artifacts and retain their own admission/period checks.
"""
from contextvars import ContextVar
from copy import deepcopy
from datetime import date

from data.alfred_onboarding import strict_json
from data.targets.store import TargetStore
from data.transformations.identity import canonical_bytes, reference
from research.schedule import period_for

from . import current, producer
from . import store
from .contracts import InvalidInput, MissingInput, descriptor

SPOT = 'spot_target_phase'
TOTAL = 'total_target_phase'
PRICES = 'price_inputs_phase'
_BUILDING_PRICES = ContextVar('building_shared_price_inputs', default=False)


def building_prices():
    return _BUILDING_PRICES.get()


def _phase(plan, period, horizon=None):
    declared = plan.get('_shared_input_phase')
    if declared is not None:
        if plan['periods'][declared] != period:
            raise InvalidInput('Shared Target period differs from its producer phase')
        return declared
    horizons = plan['horizons'] if horizon is None else [horizon]
    matches = [phase for phase in ('P1', 'P2')
               if any(period_for(plan, phase, h) == period for h in horizons)]
    if len(matches) != 1:
        raise InvalidInput('Shared Target requires one exact frozen phase and period')
    return matches[0]


def _spot_request(member, plan, phase, period, horizon):
    return {'kind': SPOT, 'inputs': {
        'instrument_id': member['instrument_id'], 'phase': phase,
        'period': deepcopy(period), 'horizon': horizon,
        'price_snapshot': deepcopy(member['price_snapshot']),
        'spot_target': deepcopy(member['targets'][str(horizon)]),
        'batch_policy': deepcopy(plan['batch_policy']),
        'knowledge_cutoff': deepcopy(plan['knowledge_cutoff'])}}


def _total_binding(plan, member, horizon):
    paired = plan['paired_returns']
    values = paired['total_targets']
    if plan['mode'] == 'CS':
        values = values[member['instrument_id']]
    return values[str(horizon)]


def _total_request(member, plan, phase, period, horizon):
    value = _spot_request(member, plan, phase, period, horizon)
    value['kind'] = TOTAL
    value['inputs'].update(
        total_target=deepcopy(_total_binding(plan, member, horizon)),
        funding_snapshot=deepcopy(plan['paired_returns']['funding_snapshot']),
        funding_model=deepcopy(plan['paired_returns']['funding_model']))
    return value


def requirements(plan, phase, horizons=None, *, families=None):
    """Recipe/request-independent requirements in deterministic dependency order."""
    if phase not in ('P1', 'P2'):
        raise InvalidInput('Shared Target phase must be P1 or P2')
    selected = list(plan['horizons'] if horizons is None else horizons)
    if len(set(selected)) != len(selected) or any(h not in plan['horizons'] for h in selected):
        raise InvalidInput('Shared Target horizons differ from the frozen plan')
    families = tuple((('price_return', 'total_return')
                      if 'paired_returns' in plan else ('price_return',))
                     if families is None else families)
    if not families or set(families) - {'price_return', 'total_return'}:
        raise InvalidInput('Unsupported shared Target family')
    if 'total_return' in families and 'paired_returns' not in plan:
        raise InvalidInput('Total-return requirement has no frozen paired binding')
    requests = []
    for horizon in sorted(selected):
        period = period_for(plan, phase, horizon)
        for member in plan['members']:
            # A total-return bundle has the exact spot bundle as a dependency.
            requests.append(_spot_request(member, plan, phase, period, horizon))
            if 'total_return' in families:
                requests.append(_total_request(member, plan, phase, period, horizon))
    return requests


def descriptors(plan, phase, implementation, horizons=None, *, families=None):
    return [descriptor(r['kind'], r['inputs'], implementation)
            for r in requirements(plan, phase, horizons, families=families)]


def require_ready(root, plan, phase, implementation, horizons=None, *, families=None):
    missing = []
    manifests = []
    for item in descriptors(plan, phase, implementation, horizons, families=families):
        try:
            manifests.append(store.open_artifact(root, item))
        except MissingInput as error:
            missing.extend(error.requirements)
    if missing:
        error = MissingInput(missing[0])
        error.requirements = missing
        error.phase = phase
        raise error
    return manifests


def _compact(item):
    values = item['inputs']; horizon = values['horizon']; phase = values['phase']
    member = {'instrument_id': values['instrument_id'],
              'price_snapshot': deepcopy(values['price_snapshot']),
              'targets': {str(horizon): deepcopy(values['spot_target'])}}
    plan = {'batch_policy': deepcopy(values['batch_policy']),
            'knowledge_cutoff': deepcopy(values['knowledge_cutoff']),
            '_shared_input_phase': phase,
            'periods': {phase: deepcopy(values['period'])}}
    return member, plan


def _check_request(item):
    if type(item) is not dict or set(item) != {'kind', 'inputs'} or item['kind'] not in (SPOT, TOTAL):
        raise InvalidInput('Invalid shared Target requirement fields')
    values = item['inputs']
    expected = {'instrument_id', 'phase', 'period', 'horizon', 'price_snapshot',
                'spot_target', 'batch_policy', 'knowledge_cutoff'}
    if item['kind'] == TOTAL:
        expected |= {'total_target', 'funding_snapshot', 'funding_model'}
    if (type(values) is not dict or set(values) != expected or values['phase'] not in ('P1', 'P2')
            or type(values['horizon']) is not int or values['horizon'] not in (1, 7, 21, 63, 252)):
        raise InvalidInput('Invalid shared Target input contract')
    period = values['period']
    if type(period) is not dict or set(period) != {'start_inclusive', 'end_exclusive'}:
        raise InvalidInput('Invalid shared Target period')
    try:
        if (any(date.fromisoformat(value).isoformat() != value for value in period.values())
                or period['start_inclusive'] >= period['end_exclusive']):
            raise ValueError()
    except (ValueError, TypeError):
        raise InvalidInput('Invalid shared Target phase dates') from None


def _inherit(writer, manifest):
    # Parent artifacts must invalidate when an original dependency of a reused
    # child changes; the child's derived files alone are not the source truth.
    for path, signature in manifest['dependencies'].items():
        writer.dependency(path, allow_absent=signature is None)
        if canonical_bytes(writer.dependencies[path]) != canonical_bytes(signature):
            raise InvalidInput('Shared Target dependency changed after child verification')


def _price_request(member, plan, phase, period):
    return {'kind': PRICES, 'inputs': {
        'instrument_id': member['instrument_id'], 'phase': phase,
        'period': deepcopy(period), 'price_snapshot': deepcopy(member['price_snapshot']),
        'batch_policy': deepcopy(plan['batch_policy']),
        'knowledge_cutoff': deepcopy(plan['knowledge_cutoff'])}}


def _implementation(root):
    binding = current(root)
    if binding is None:
        raise InvalidInput('Shared Target reads require an explicit execution context')
    return binding.implementation


def _authorize(root, item, *, plan, request_id, admission=None):
    values = item['inputs']
    if plan is not None:
        expected = [r for r in requirements(plan, values['phase'], [values['horizon']])
                    if r['kind'] == item['kind'] and r['inputs']['instrument_id'] == values['instrument_id']]
        if item not in expected:
            raise InvalidInput('Shared requirement differs from its frozen request')
    if values['phase'] == 'P1':
        return None
    if plan is None or request_id is None:
        raise InvalidInput('P2 shared preparation/read requires its authoritative request')
    from runtime.input_preparation import validate_admission
    return validate_admission(root, plan, values['horizon'],
                              requirement_kind=item['kind'], request_id=request_id,
                              admission=admission)


def _consumer_authorize(root, item):
    binding = current(root)
    if binding is None:
        raise InvalidInput('Shared Target reads require an execution context')
    return _authorize(root, item, plan=binding.plan,
                      request_id=getattr(binding, 'request_id', None))


def _prepare_prices(root, item, implementation):
    """Internal dependency: parent spot Target already passed admission checks."""
    member, plan = _compact(item)
    phase, period = item['inputs']['phase'], item['inputs']['period']
    wanted = _price_request(member, plan, phase, period)
    wanted = descriptor(wanted['kind'], wanted['inputs'], implementation)

    def produce(writer):
        from research import inputs
        token = _BUILDING_PRICES.set(True)
        try:
            values = inputs._target_prices(root, member, plan, period)
            snapshot = strict_json(values['snapshot'])
            schedule, anchors, policy = inputs._schedule(
                TargetStore(root), plan['batch_policy'], snapshot['body']['coverage']['start'],
                snapshot['body']['coverage']['end'], install=False)
        finally:
            _BUILDING_PRICES.reset(token)
        writer.write_json('snapshot', snapshot)
        writer.write_rows('prices', (dict(row) for row in values['prices']))
        writer.write_json('schedule', {'schedule': schedule, 'anchors': anchors, 'policy': policy})
        return {'row_count': len(values['prices'])}
    return store.build(root, wanted, produce)


def price_inputs(root, member, plan, period):
    from . import series
    if series.source_active(root):return series.phase_prices(root,member,plan,period)
    phase = _phase(plan, period)
    request = _price_request(member, plan, phase, period)
    manifest = store.open_artifact(root, descriptor(request['kind'], request['inputs'], _implementation(root)))
    return {'snapshot': canonical_bytes(store.read_json(root, manifest, 'snapshot')),
            'prices': list(store.read_rows(root, manifest, 'prices'))}


def schedule(root, member, plan, period):
    from . import series
    if series.source_active(root):return series.phase_prices(root,member,plan,period,schedule_only=True)
    phase = _phase(plan, period)
    request = _price_request(member, plan, phase, period)
    manifest = store.open_artifact(root, descriptor(request['kind'], request['inputs'], _implementation(root)))
    value = store.read_json(root, manifest, 'schedule')
    return value['schedule'], value['anchors'], value['policy']


def prepare(root, requirement, implementation, *, plan=None, request_id=None, admission=None):
    """Prepare one shared Target with the original independent verifier."""
    item = {k: deepcopy(requirement[k]) for k in ('kind', 'inputs')}
    _check_request(item)
    _authorize(root, item, plan=plan, request_id=request_id, admission=admission)
    wanted = descriptor(item['kind'], item['inputs'], implementation)
    member, compact = _compact(item)
    values = item['inputs']; period = values['period']; horizon = values['horizon']
    spot_manifest = funding_manifest = None
    if item['kind'] == TOTAL:
        # Authorization reads belong outside the data producer's dependency
        # capture. A mutable requesting-job projection is not a shared input.
        # Each consumer still validates its own current admission separately.
        from . import funding
        spot_request = {'kind': SPOT, 'inputs': {k: deepcopy(v) for k,v in values.items()
                                               if k not in ('total_target', 'funding_snapshot', 'funding_model')}}
        prepare(root, spot_request, implementation, plan=plan,
                request_id=request_id, admission=admission)
        spot_manifest = store.open_artifact(root, descriptor(SPOT, spot_request['inputs'], implementation))
        funding_manifest = funding.prepare(root, values['funding_snapshot'], implementation)

    def produce(writer):
        from research import inputs
        with producer(root, implementation, plan=plan):
            if item['kind'] == SPOT:
                prices = _prepare_prices(root, item, implementation)
                _inherit(writer, prices)
                rows, exclusions = inputs._load_target_verified(root, member, compact, period, horizon)
                writer.write_rows('observations', rows)
                writer.write_json('exclusions', exclusions)
                return {'row_count': len(rows), 'price_artifact': store.manifest_reference(prices)}
            _inherit(writer, spot_manifest)
            spot = list(store.read_rows(root, spot_manifest, 'observations'))
            _inherit(writer, funding_manifest)
            from data.targets import fx_total
            result = fx_total.read(root, values['total_target']['materialization']['id'],
                                   period=period, spot_rows=spot)
            if (reference(result['manifest']) != values['total_target']['materialization']
                    or reference(result['definition']) != values['total_target']['definition']
                    or result['source_metadata']['funding_snapshot'] != values['funding_snapshot']
                    or result['source_metadata']['funding_model'] != values['funding_model']):
                raise InvalidInput('Prepared total-return dependencies differ from their frozen inputs')
            rows = result.pop('observations')
            writer.write_rows('observations', rows)
            writer.write_json('result', result)
            return {'row_count': len(rows), 'spot_artifact': store.manifest_reference(spot_manifest)}
    return store.build(root, wanted, produce)


def read(root, member, plan, period, horizon):
    phase = _phase(plan, period, horizon)
    request = _spot_request(member, plan, phase, period, horizon)
    from . import series
    if series.active():return series.read(root,request)
    _consumer_authorize(root, request)
    manifest = store.open_artifact(root, descriptor(request['kind'], request['inputs'], _implementation(root)))
    return list(store.read_rows(root, manifest, 'observations')), store.read_json(root, manifest, 'exclusions')


def read_total(root, member, plan, period, horizon):
    phase = _phase(plan, period, horizon)
    request = _total_request(member, plan, phase, period, horizon)
    from . import series
    if series.active():return series.read(root,request)
    _consumer_authorize(root, request)
    manifest = store.open_artifact(root, descriptor(request['kind'], request['inputs'], _implementation(root)))
    value = store.read_json(root, manifest, 'result')
    value['observations'] = list(store.read_rows(root, manifest, 'observations'))
    return value


def read_total_identifier(root, identifier, *, period=None, spot_rows=None):
    binding = current(root)
    if binding is None or binding.plan is None or period is None:
        raise InvalidInput('Shared total-return reads require a frozen phase execution context')
    plan = binding.plan
    for phase in ('P1', 'P2'):
        for horizon in plan['horizons']:
            if period_for(plan, phase, horizon) != period:
                continue
            for member in plan['members']:
                target = _total_binding(plan, member, horizon)
                if target['materialization']['id'] == identifier:
                    result = read_total(root, member, plan, period, horizon)
                    if spot_rows is not None and {r['spot_target_row_id'] for r in result['observations']} != {r['id'] for r in spot_rows}:
                        raise InvalidInput('Shared total-return labels differ from supplied spot operands')
                    return result
    raise InvalidInput('Total-return read differs from the frozen phase bindings')
