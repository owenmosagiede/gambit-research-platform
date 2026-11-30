"""Explicit Feature preparation tasks using the unchanged native adapter.

Transformation/causal checks execute in a confined producer. Publication is
intercepted into native proposals; a missed route is denied by the OS boundary.
"""
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import gzip
import hashlib
from pathlib import Path
from unittest.mock import patch

from data.shared_inputs import store, targets, current, InvalidInput
from data.shared_inputs.contracts import descriptor, key_for
from data.transformations.identity import canonical_bytes, digest, reference
from research.schedule import period_for

FEATURE = 'request_feature_phase_v1'


def dependencies(root, desc, authority):
    from data.shared_inputs import series, funding
    plan = authority['plan']; horizon = authority['horizon']; phase = desc['inputs']['phase']
    result = [series.price_descriptor(series._base(item), desc['implementation'])
              for item in targets.requirements(plan, phase, [horizon], families=('price_return',))]
    binding = plan.get('carry_source', {}).get('funding_snapshot')
    if binding is not None: result.append(funding.descriptor(binding, desc['implementation']))
    return list({key_for(item): item for item in result}.values())


def requirement(root, plan, phase, horizon, implementation, *, request_id, admission=None):
    # Exact producer authority is separate from the immutable prepared value.
    native = targets.requirements(plan, phase, [horizon], families=('price_return',))[0]
    targets._authorize(root, native, plan=plan, request_id=request_id, admission=admission)
    return descriptor(FEATURE, {'plan_id': plan['plan_id'],
        'phase': phase, 'period': period_for(plan, phase, horizon)}, implementation)


def authorize(root, desc, authority):
    expected = requirement(root, authority['plan'], desc['inputs']['phase'], authority['horizon'],
        desc['implementation'], request_id=authority['request_id'], admission=authority.get('admission'))
    if expected != desc: raise InvalidInput('Feature producer differs from its frozen phase authority')


@contextmanager
def brokered_features(root, channel):
    """Only data publication adapters change; native arithmetic stays unchanged."""
    from data.alfred_onboarding import Store
    from data.feature_store import FeatureStore
    from data import lineage_packs,fx_feature_store
    from research import inputs
    from services.worker_pool_feature_reads import active,verified_read,prepared_capture
    root = Path(root).resolve()
    original_read=fx_feature_store.read_fx_materialization
    original_closure=FeatureStore.verify_closure
    original_lookup=inputs._feature_lookup
    def read(source,*args,**kwargs):
        if Path(source).resolve()!=root:raise InvalidInput('Feature verifier crossed its frozen source root')
        with verified_read(root):return original_read(source,*args,**kwargs)
    def lookup(source,*args,**kwargs):
        if Path(source).resolve()!=root:raise InvalidInput('Feature lookup crossed its frozen source root')
        with verified_read(root):return original_lookup(source,*args,**kwargs)
    def closure(source,*args,**kwargs):
        if source.root!=root:raise InvalidInput('Feature closure crossed its frozen source root')
        with verified_read(root):return original_closure(source,*args,**kwargs)
    def install(source, relative, data):
        if source.root != root: raise InvalidInput('Feature output crossed its source root')
        if active(root):raise InvalidInput('Feature publication cannot hold its verification reader lock')
        channel.publish(relative, data, metadata={'native_kind': 'feature_bytes'}, mode=0o640)
        return relative
    def rows(source, values, *, fail_at=None):
        if fail_at: raise InvalidInput('Injected publication faults require the broker fault harness')
        if source.root != root: raise InvalidInput('Feature lineage crossed its source root')
        if active(root):raise InvalidInput('Feature pack publication cannot hold its verification reader lock')
        result = None
        # Native pack size is retained. Physical packs do not change row IDs.
        for start in range(0, len(values), lineage_packs.MAX_ROWS):
            ordered = sorted(values[start:start + lineage_packs.MAX_ROWS],
                             key=lambda row: (row['id'], row['version'], reference(row)['content_sha256']))
            for row in ordered: lineage_packs.validate_record(row)
            raw = b''.join(canonical_bytes(row) + b'\n' for row in ordered)
            packed = gzip.compress(raw, mtime=0); sha = hashlib.sha256(packed).hexdigest()
            if len(raw) > lineage_packs.MAX_BYTES or len(packed) > lineage_packs.MAX_BYTES:
                raise InvalidInput('Native Feature pack exceeds its retained byte bound')
            member = {'role': 'fx_row_lineage_pack', 'blob_sha256': sha, 'format': 'bin',
                      'byte_count': len(packed), 'row_count': len(ordered)}
            catalog = {'format': 'fx_row_lineage_pack_v1', 'payload': member, 'raw_bytes': len(raw),
                       'raw_sha256': hashlib.sha256(raw).hexdigest(), 'references': [reference(row) for row in ordered]}
            result = digest(catalog)
            files = [channel.stage(f'storage/payloads/sha256/{sha[:2]}/{sha}.bin', packed, mode=0o640),
                     channel.stage(f'{lineage_packs.CATALOG}/{result}.json', canonical_bytes(catalog) + b'\n', mode=0o640)]
            channel.call('publish_files', {'files': files,
                'metadata': {'native_kind': 'feature_lineage_pack', 'pack_id': result}})
        return result
    with prepared_capture(root), patch.object(Store, 'install', install), patch.object(FeatureStore, 'writer', lambda source: nullcontext()), \
            patch.object(lineage_packs, 'install_records', rows), patch.object(fx_feature_store,'read_fx_materialization',read), \
            patch.object(FeatureStore,'verify_closure',closure),patch.object(inputs,'_feature_lookup',lookup):
        yield


def build(root, desc, *, authority, channel, check_cancelled=None):
    context = current(root)
    if context is None or context.role != 'producer': raise InvalidInput('Feature preparation requires a producer claim')
    authorize(root, desc, authority)
    plan = authority['plan']; phase = desc['inputs']['phase']; horizon = authority['horizon']
    manifests = [store.open_artifact(root, item) for item in dependencies(root, desc, authority)]
    def produce(writer):
        from research import inputs
        from data.shared_inputs import series
        for manifest in manifests:targets._inherit(writer, manifest)
        if check_cancelled: check_cancelled()
        options = {'admission': authority.get('admission'), 'cancelled': check_cancelled,
                   'progress': lambda *args, **kwargs: check_cancelled() if check_cancelled else None}
        if period_for(plan, phase, horizon) != plan['periods'][phase]: options['horizon'] = horizon
        with brokered_features(root, channel), series.source_context(root, plan, phase, horizon,
                request_id=authority['request_id'], admission=authority.get('admission')):
            prepared = inputs.prepare_phase(root, plan, phase, **options)
        writer.write_json('prepared', prepared)
        return {'plan_id': plan['plan_id'], 'phase': phase, 'period': desc['inputs']['period']}
    return store.build(root, desc, produce)


def read(root, desc, *, plan, phase, horizon, request_id, admission=None):
    authority = {'plan': plan, 'request_id': request_id, 'admission': admission, 'horizon': horizon}
    authorize(root, desc, authority)
    prepared = store.read_json(root, store.open_artifact(root, desc), 'prepared')
    if (prepared['plan_id'] != plan['plan_id'] or prepared['phase'] != phase
            or prepared['period'] != period_for(plan, phase, horizon)):
        raise InvalidInput('Prepared Feature view changed its exact request phase')
    return deepcopy(prepared)
