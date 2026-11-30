"""Versioned phase-safe common label series and exact, job-authorized views.

Only explicit producer tasks build artifacts. A task builds one key; dependencies
are metadata-only descriptors so the scheduler can release capacity while waiting.
The original exact-window verifier remains independent and unchanged.
"""
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import date
import gzip
import io
import re
import zlib

from data.alfred_onboarding import stable_read, strict_json
from data.targets.store import TargetStore
from data.transformations.identity import canonical_bytes, digest, reference
from . import current
from . import store, targets, funding
from .contracts import InvalidInput, MissingInput, descriptor, key_for, validate_descriptor

FORMAT = 'phase_safe_target_series_v2'
PRICE = 'price_source_foundation_v2'
INDEX = 'target_source_index_v2'
CHUNK = 'phase_return_chunk_v2'
SERIES = 'phase_return_series_v2'
VIEW = 'job_target_view_v2'
KINDS = (PRICE, INDEX, CHUNK, SERIES, VIEW)
_DATES = {k: re.compile(rb'"'+k.encode()+rb'":"(\d{4}-\d{2}-\d{2})"')
          for k in ('prediction_anchor', 'entry_time', 'exit_time')}
_SOURCES = ContextVar('shared_series_phase_sources',default=None)
_VIEWS = ContextVar('shared_series_exact_views', default=None)


def _need(value, message):
    if not value: raise InvalidInput(message)


def _period(value):
    _need(type(value) is dict and set(value)=={'start_inclusive','end_exclusive'}, 'Invalid series coverage fields')
    try:
        _need(all(date.fromisoformat(x).isoformat()==x for x in value.values())
              and value['start_inclusive']<value['end_exclusive'], 'Invalid series coverage interval')
    except (TypeError, ValueError): raise InvalidInput('Invalid series coverage interval') from None
    return deepcopy(value)


def windows(values):
    result={canonical_bytes(_period(v)): _period(v) for v in values}
    _need(result, 'Series requires explicitly authorized coverage')
    return sorted(result.values(), key=lambda p:(p['start_inclusive'],p['end_exclusive']))


def canonical_coverage(values):
    result=[]
    for p in windows(values):
        if result and p['start_inclusive']<=result[-1]['end_exclusive']:
            result[-1]['end_exclusive']=max(result[-1]['end_exclusive'],p['end_exclusive'])
        else: result.append(deepcopy(p))
    return result


def _inside(row, period):
    return all(period['start_inclusive']<=row[k]<period['end_exclusive'] for k in _DATES)


def _allowed(row, periods):
    # A union cannot invent an admission for a label spanning two windows.
    return any(_inside(row,p) for p in periods)


def _base(requirement):
    item={k:deepcopy(requirement[k]) for k in ('kind','inputs')}
    targets._check_request(item)
    return {'kind':item['kind'],'inputs':{k:v for k,v in item['inputs'].items() if k!='period'}}


def _requirement(base, period):
    return {'kind':base['kind'],'inputs':dict(deepcopy(base['inputs']),period=_period(period))}


def _desc(kind, inputs, implementation):
    return descriptor(kind,dict(format=FORMAT,**inputs),implementation)


def source_descriptor(base, implementation):
    source=deepcopy(base);source['inputs'].pop('phase',None)
    return _desc(INDEX, {'base':source}, implementation)


def price_descriptor(base, implementation):
    b=base['inputs']
    return _desc(PRICE, {k:deepcopy(b[k]) for k in ('instrument_id','price_snapshot','batch_policy','knowledge_cutoff')}, implementation)


def chunk_descriptor(base, anchors, implementation):
    anchors=sorted(set(anchors))
    _need(anchors and len({a[:4] for a in anchors})==1
          and all(date.fromisoformat(a).isoformat()==a for a in anchors), 'A Target chunk requires one exact calendar-year anchor set')
    return _desc(CHUNK, {'base':deepcopy(base),'anchors':anchors}, implementation)


def series_descriptor(requirements, implementation):
    items=list(requirements);_need(items,'Empty shared series')
    base=_base(items[0]);_need(all(_base(r)==base for r in items),'Incompatible Target series inputs')
    periods=windows(r['inputs']['period'] for r in items)
    return _desc(SERIES, {'base':base,'windows':periods,'coverage':canonical_coverage(periods)}, implementation)


def view_descriptor(requirement, implementation, *, request_id, plan_id, series, admission=None):
    _need(isinstance(request_id,str) and request_id and isinstance(plan_id,str) and plan_id,'Exact views require their frozen request and plan')
    _need(series['kind']==SERIES and _base(requirement)==series['inputs']['base'], 'View and series bindings differ')
    p=_period(requirement['inputs']['period'])
    _need(any(x['start_inclusive']<=p['start_inclusive'] and p['end_exclusive']<=x['end_exclusive']
              for x in series['inputs']['windows']), 'View leaves one authorized series window; extend coverage explicitly')
    return _desc(VIEW, {'requirement':deepcopy(requirement),'request_id':request_id,'plan_id':plan_id,
                       'series':deepcopy(series),'admission':deepcopy(admission)},implementation)



def validate(desc):
    """Closed identities: reject forged coverage/fields before reading sources."""
    validate_descriptor(desc)
    try:
        b=desc['inputs'];kind=desc['kind'];impl=desc['implementation']
        _need(kind in KINDS and b.get('format')==FORMAT,'Unsupported versioned series task')
        if kind==PRICE:
            expected=_desc(PRICE,{k:deepcopy(b[k]) for k in ('instrument_id','price_snapshot','batch_policy','knowledge_cutoff')},impl)
        elif kind==INDEX:
            base=deepcopy(b['base']);_need('phase' not in base['inputs'],'Source index has phase-dependent identity')
            base['inputs']['phase']='P1';base=_base(_requirement(base,{'start_inclusive':'2000-01-01','end_exclusive':'2000-01-02'}))
            expected=source_descriptor(base,impl)
        elif kind in (CHUNK,SERIES):
            base=_base(_requirement(b['base'],{'start_inclusive':'2000-01-01','end_exclusive':'2000-01-02'}))
            expected=(chunk_descriptor(base,b['anchors'],impl) if kind==CHUNK else
                      series_descriptor([_requirement(base,p) for p in b['windows']],impl))
        else:
            validate(b['series'])
            expected=view_descriptor(b['requirement'],impl,request_id=b['request_id'],plan_id=b['plan_id'],series=b['series'],admission=b['admission'])
        _need(desc==expected,'Noncanonical or unexpected series descriptor fields')
    except (KeyError,TypeError,ValueError) as exc:
        if isinstance(exc,InvalidInput):raise
        raise InvalidInput('Malformed versioned series descriptor') from None
    return desc


def make_view(root, requirement, implementation, *, plan, request_id, series, admission=None):
    """Coordinator metadata operation: record canonical current own-job authority."""
    targets._authorize(root,requirement,plan=plan,request_id=request_id,admission=admission)
    evidence=targets._authorize(root,requirement,plan=plan,request_id=request_id)
    return view_descriptor(requirement,implementation,request_id=request_id,
                           plan_id=plan['plan_id'],series=series,admission=evidence)


def prepare_view(root, requirement, implementation, *, series_manifest, plan, request_id, admission=None, check_cancelled=None):
    desc=make_view(root,requirement,implementation,plan=plan,request_id=request_id,
                   series=series_manifest.get('descriptor',series_manifest),admission=admission)
    return build(root,desc,authorities=[{'requirement':requirement,'plan':plan,
        'request_id':request_id,'admission':admission}],check_cancelled=check_cancelled)


def reusable_chunks(root, manifest):
    """Metadata-only references for a coordinator-selected compatible series."""
    if manifest['descriptor']['kind']==CHUNK:chunks=[manifest]
    elif manifest['descriptor']['kind']==SERIES:
        chunks=[]
        for item in store.read_json(root,manifest,'chunks'):
            value=store.open_artifact(root,item['descriptor'])
            _need(store.manifest_reference(value)==item['reference'],'Reusable series chunk reference changed')
            chunks.append(value)
    else:raise InvalidInput('Not a reusable phase series or chunk')
    result={key_for(m['descriptor']):m for m in chunks}
    for m in chunks:
        b=m['descriptor']['inputs']
        if b['base']['kind']==targets.TOTAL:
            child=store.open_artifact(root,chunk_descriptor(_spot_base(b['base']),b['anchors'],m['descriptor']['implementation']))
            result[key_for(child['descriptor'])]=child
    return list(result.values())

def _spot_base(base):
    return {'kind':targets.SPOT,'inputs':{k:deepcopy(v) for k,v in base['inputs'].items()
             if k not in ('total_target','funding_snapshot','funding_model')}}


def _record(root, base):
    """Original immutable Target authority, including full original references."""
    from research import inputs
    s=TargetStore(root);b=base['inputs']
    if base['kind']==targets.SPOT:
        binding=b['spot_target'];m=inputs.validate_target_manifest(strict_json(stable_read(s.path(
            'storage/catalog/target_store/'+binding['materialization']['id']+'/manifest.json'))))
        _need(reference(m)==binding['materialization'] and m['definition']==binding['definition']
              and m['price_snapshot']==b['price_snapshot'] and m['input_key']['batch_policy']==b['batch_policy']
              and m['input_key']['knowledge_cutoff']==b['knowledge_cutoff'],'Series Target source differs from frozen inputs')
        s.verify_closure([m]);definition=s.resolve(binding['definition'])
        return s,m,definition
    from data.targets import fx_total
    from data.targets.store import materialization_path
    binding=b['total_target'];m=fx_total.validate_manifest(strict_json(stable_read(s.path(materialization_path(binding['materialization']['id'])))))
    definition=s.resolve(m['definition']);fx_total.validate_record(definition)
    _need(reference(m)==binding['materialization'] and reference(definition)==binding['definition']
          and m['spot_materialization']==b['spot_target']['materialization']
          and m['funding_snapshot']==b['funding_snapshot'] and m['funding_model']==b['funding_model'],
          'Series total-return source differs from frozen inputs')
    return s,m,definition


def _raw_lines(s, manifest, base):
    # Original partitions are hash-checked compressed payloads. Stream their
    # rows with a hard line bound rather than inflating a whole year at once.
    for partition in manifest['partitions']:
        member=partition if base['kind']==targets.SPOT else partition['payload']
        count=0
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(s.payload(member))) as stream:
                while line:=stream.readline(store.MAX_ROW_BYTES+1):
                    _need(len(line)<=store.MAX_ROW_BYTES,'Original Target row exceeds bounded size')
                    count+=1;yield line.rstrip(b'\n')
        except (OSError,EOFError,zlib.error) as exc:
            raise InvalidInput('Invalid original compressed Target partition') from exc
        _need(count==partition['row_count'],'Series source partition count differs')


def _dates(line):
    result={}
    for key,pattern in _DATES.items():
        found=pattern.findall(line)
        _need(len(found)==1,'Ambiguous source Target boundary metadata')
        value=found[0].decode('ascii');_need(date.fromisoformat(value).isoformat()==value,'Malformed source Target date')
        result[key]=value
    return result


def _index(root, base, implementation):
    m=store.open_artifact(root,source_descriptor(base,implementation))
    return m,list(store.read_rows(root,m,'endpoints'))


def _chunk_descriptors(root, desc):
    b=desc['inputs'];_,index=_index(root,b['base'],desc['implementation']);groups=defaultdict(list)
    for row in index:
        if _allowed(row,b['windows']):groups[row['prediction_anchor'][:4]].append(row['prediction_anchor'])
    return [chunk_descriptor(b['base'],a,desc['implementation']) for _,a in sorted(groups.items())]


def dependencies(root, desc):
    """No labels are decoded and no child is built while discovering this graph."""
    validate(desc)
    kind=desc['kind'];b=desc['inputs'];impl=desc['implementation']
    _need(kind in KINDS and b.get('format')==FORMAT,'Unsupported versioned series task')
    if kind==PRICE:return []
    if kind==INDEX:return []
    if kind==VIEW:return [b['series']]
    if kind==SERIES:
        index=source_descriptor(b['base'],impl)
        foundation=[index,price_descriptor(b['base'],impl)]
        if b['base']['kind']==targets.TOTAL:foundation.append(funding.descriptor(b['base']['inputs']['funding_snapshot'],impl))
        try:chunks=_chunk_descriptors(root,desc)
        except MissingInput:return foundation
        return [*foundation,*chunks]
    result=[source_descriptor(b['base'],impl),price_descriptor(b['base'],impl)]
    if b['base']['kind']==targets.TOTAL:
        result.extend([funding.descriptor(b['base']['inputs']['funding_snapshot'],impl),
                       chunk_descriptor(_spot_base(b['base']),b['anchors'],impl)])
    return result


def _authorize(root, desc, authorities, check_cancelled=None):
    if check_cancelled is not None:check_cancelled()
    b=desc['inputs'];base=b.get('base')
    if desc['kind']==VIEW:
        base=_base(b['requirement']);periods=[b['requirement']['inputs']['period']]
    elif desc['kind']==SERIES:periods=b['windows']
    elif desc['kind']==CHUNK:periods=None
    else:return []
    allowed=[]
    for authority in authorities:
        item=authority['requirement']
        if _base(item)!=base:continue
        _need(authority.get('plan') is not None and authority.get('request_id'), 'Series preparation requires an exact frozen requesting authority')
        evidence=targets._authorize(root,item,plan=authority.get('plan'),request_id=authority.get('request_id'),admission=authority.get('admission'))
        if desc['kind']==VIEW:
            _need(authority.get('request_id')==b['request_id'] and authority.get('plan',{}).get('plan_id')==b['plan_id'],
                  'Job view authority belongs to another frozen request')
            canonical=targets._authorize(root,item,plan=authority['plan'],request_id=authority['request_id'])
            _need(canonical==b['admission'],'Exact P2 view admission changed')
        allowed.append(item['inputs']['period'])
    allowed=windows(allowed)
    if periods is not None:_need(all(p in allowed for p in periods),'Series coverage lacks an exact authorized frozen window')
    return allowed


def _inherit(writer, manifests):
    for manifest in manifests:targets._inherit(writer,manifest)


def _rows(root, manifest, *, allowed, anchors=None):
    """Filter every endpoint BEFORE JSON/value decoding, even within a chunk."""
    folder,entry=store._member(root,manifest,'observations')
    _need(entry.get('format')=='jsonl_gzip','Invalid shared Target chunk representation')
    for chunk in entry['chunks']:
        compressed=store._bytes(root,folder,chunk,store.MAX_ROW_BYTES+store.CHUNK_BYTES)
        dec=zlib.decompressobj(16+zlib.MAX_WBITS);raw=dec.decompress(compressed,store.MAX_ROW_BYTES+store.CHUNK_BYTES+1)
        _need(dec.eof and not dec.unused_data and not dec.unconsumed_tail and len(raw)==chunk['raw_bytes']
              and len(raw)<=store.MAX_ROW_BYTES+store.CHUNK_BYTES,'Invalid bounded Target chunk')
        lines=raw.splitlines();_need(len(lines)==chunk['rows'],'Target chunk row count differs')
        for line in lines:
            dates=_dates(line)
            if (anchors is not None and dates['prediction_anchor'] not in anchors) or not _allowed(dates,allowed):continue
            row=store._json(line);_need(canonical_bytes(row)==line,'Target chunk row is not canonical');yield row
    _need(store.open_artifact(root,manifest['descriptor'])==manifest,'Series chunk changed during consumption')


def _price_values(root, base, impl, period):
    m=store.open_artifact(root,price_descriptor(base,impl))
    return m,store.read_json(root,m,'snapshot'),list(store.read_rows(root,m,'prices',
        start_inclusive=period['start_inclusive'],end_exclusive=period['end_exclusive'],date_field='reference_time')),store.read_json(root,m,'schedule')


def _new_spot_rows(root, base, impl, selected, allowed):
    """Same independent source/endpoint/arithmetic checks as the full oracle,
    restricted to newly requested anchors. The full oracle is never modified.
    """
    from research import inputs
    from data.targets.scheduling import resolve_intervals
    s,m,definition=_record(root,base);saved=[]
    for line in _raw_lines(s,m,base):
        dates=_dates(line)
        if dates['prediction_anchor'] not in selected or not _allowed(dates,allowed):continue
        row=strict_json(line);_need(canonical_bytes(row)==line,'Noncanonical original Target row');inputs.validate_target_row(row);saved.append(row)
    saved.sort(key=lambda r:r['prediction_anchor'])
    _need(len(saved)==len(selected) and len({r['prediction_anchor'] for r in saved})==len(saved),'Missing or duplicated original Target anchors')
    expected=[];b=base['inputs']
    for period in allowed:
        anchors=[r['prediction_anchor'] for r in saved if r['prediction_anchor'] not in {x['prediction_anchor'] for x in expected} and _inside(r,period)]
        if not anchors:continue
        _,snapshot,prices,payload=_price_values(root,base,impl,period)
        schedule,marks,policy=payload['schedule'],payload['anchors'],payload['policy']
        schedule_payload=strict_json(s.payload(m['schedule']))
        _need(schedule_payload=={'schedule':schedule,'anchors':marks} and digest(schedule)==m['input_key']['schedule_sha256']
              and digest(marks)==m['input_key']['anchors_sha256']
              and reference(inputs._definition(s,snapshot,b['batch_policy'],b['horizon'],policy,install=False))==b['spot_target']['definition'],
              'Series schedule/definition differs from original independent verifier')
        intervals=resolve_intervals(schedule,marks,definition['body']['entry'],definition['body']['horizon'],definition['body']['endpoint'])
        safe={i['prediction_anchor'] for i in intervals if _inside(i,period)}
        _need(set(anchors)<=safe,'Selected anchors leave original permitted schedule')
        expected.extend(inputs.construct_rows(definition,prices,schedule,{'mode':'market_schedule','mark_ids':['DATE_'+a for a in anchors]},b['knowledge_cutoff']))
    expected.sort(key=lambda r:r['prediction_anchor']);_need(expected==saved,'Series rows do not reproduce original spot endpoints/arithmetic')
    return saved


def _new_total_rows(root, base, impl, selected, allowed, *, spot_anchors=None):
    from data.targets import fx_total
    s,m,definition=_record(root,base)
    spot_desc=chunk_descriptor(_spot_base(base),selected if spot_anchors is None else spot_anchors,impl)
    spot_manifest=store.open_artifact(root,spot_desc)
    spot=list(_rows(root,spot_manifest,allowed=allowed,anchors=set(selected)))
    saved=[]
    for line in _raw_lines(s,m,base):
        dates=_dates(line)
        if dates['prediction_anchor'] not in selected or not _allowed(dates,allowed):continue
        row=strict_json(line);_need(canonical_bytes(row)==line,'Noncanonical original total-return row');saved.append(row)
    saved.sort(key=lambda r:r['prediction_anchor']);expected=[]
    for period in allowed:
        used={r['prediction_anchor'] for r in expected};part=[r for r in spot if r['prediction_anchor'] not in used and _inside(r,period)]
        if not part:continue
        pair=base['inputs']['instrument_id'];snapshot,rates=funding.read(root,base['inputs']['funding_snapshot'],impl,
            currencies=sorted({pair[:3],pair[3:],'SGD'}),end_exclusive=period['end_exclusive'])
        expected.extend(fx_total.construct(definition,part,rates,base['inputs']['funding_snapshot']))
    expected.sort(key=lambda r:r['prediction_anchor']);_need(len(saved)==len(selected) and expected==saved,'Series rows do not reproduce original funding/spot arithmetic')
    return saved


def build(root, desc, *, authorities=(), previous=(), check_cancelled=None, stats=None):
    """One explicitly claimed producer artifact. No child builds or lock waits."""
    validate(desc)
    context=current(root);_need(context is not None and context.role=='producer','Series construction requires an explicit producer task')
    _need(desc['implementation']==context.implementation,'Series producer implementation differs')
    allowed=_authorize(root,desc,authorities,check_cancelled)
    deps=dependencies(root,desc);manifests=[store.open_artifact(root,d) for d in deps]
    b=desc['inputs'];kind=desc['kind'];impl=desc['implementation']
    if kind==SERIES:
        # dependencies may have stopped at the metadata index on first planning.
        required=_chunk_descriptors(root,desc)
        for d in required:
            if d not in deps:manifests.append(store.open_artifact(root,d))
    def produce(writer):
        if check_cancelled is not None:check_cancelled()
        _inherit(writer,manifests)
        if kind==PRICE:
            from research import inputs
            from data.verified_inputs import verified_prices
            snapshot,prices=verified_prices(TargetStore(root),b['price_snapshot'],b['batch_policy'],inputs._price_snapshot)
            schedule,anchors,policy=inputs._schedule(TargetStore(root),b['batch_policy'],snapshot['body']['coverage']['start'],snapshot['body']['coverage']['end'],install=False)
            writer.write_json('snapshot',snapshot);writer.write_json('schedule',{'schedule':schedule,'anchors':anchors,'policy':policy})
            # Feature prefix lineage hashes every original price row; the full
            # source representation must remain exact even when Target readers
            # need only a compact bounded endpoint projection.
            writer.write_rows('source_prices',prices,date_field='reference_time')
            fields=('id','reference_time','value','status','original_ingested_at')
            writer.write_rows('prices',({k:r[k] for k in fields if k in r} for r in prices),date_field='reference_time')
            return {'row_count':len(prices)}
        if kind==INDEX:
            s,m,definition=_record(root,b['base']);index=[_dates(line) for line in _raw_lines(s,m,b['base'])]
            _need(len({r['prediction_anchor'] for r in index})==len(index),'Duplicate immutable Target source anchor')
            index.sort(key=lambda r:r['prediction_anchor']);writer.write_rows('endpoints',index,date_field='prediction_anchor')
            writer.write_json('original',{'manifest':m,'definition':definition})
            return {'row_count':len(index)}
        if kind==CHUNK:
            base=b['base'];_,index=_index(root,base,impl);byanchor={r['prediction_anchor']:r for r in index}
            _need(all(a in byanchor and _allowed(byanchor[a],allowed) for a in b['anchors']), 'A chunk anchor is outside actual authorized view intervals')
            known={}
            for prior in previous:
                if prior['descriptor']['kind']!=CHUNK or prior['descriptor']['inputs']['base']!=base:continue
                _need(prior['descriptor']['implementation']==impl,'Reusable Target chunk has a different implementation/runtime identity')
                for row in _rows(root,prior,allowed=allowed,anchors=set(b['anchors'])):
                    old=known.get(row['prediction_anchor']);_need(old is None or old==row,'Conflicting overlapping verified Target rows');known[row['prediction_anchor']]=row
                _inherit(writer,[prior])
            missing=[a for a in b['anchors'] if a not in known]
            if missing:
                if base['kind']==targets.SPOT:new=_new_spot_rows(root,base,impl,missing,allowed)
                else:
                    # The dependency spot chunk may cover a larger canonical set;
                    # select missing anchors without constructing a second chunk.
                    new=_new_total_rows(root,base,impl,missing,allowed,spot_anchors=b['anchors'])
                known.update((r['prediction_anchor'],r) for r in new)
            _need(set(known)==set(b['anchors']),'Incomplete Target chunk')
            writer.write_rows('observations',(known[a] for a in b['anchors']),date_field='prediction_anchor')
            if stats is not None:stats.update(reused_rows=len(b['anchors'])-len(missing),verified_rows=len(missing))
            return {'row_count':len(known)}
        if kind==SERIES:
            index_manifest,index=_index(root,b['base'],impl)
            covered=[r for r in index if any(p['start_inclusive']<=r['prediction_anchor']<p['end_exclusive'] for p in b['coverage'])]
            chunks=[store.open_artifact(root,d) for d in _chunk_descriptors(root,desc)]
            writer.write_rows('endpoints',covered,date_field='prediction_anchor')
            writer.write_json('chunks',[{'descriptor':m['descriptor'],'reference':store.manifest_reference(m)} for m in chunks])
            writer.write_json('original',store.read_json(root,index_manifest,'original'))
            return {'row_count':sum(m['metadata']['row_count'] for m in chunks)}
        if kind==VIEW:
            series=store.open_artifact(root,b['series']);writer.write_json('series',{'descriptor':series['descriptor'],'reference':store.manifest_reference(series)})
            return {'phase':b['requirement']['inputs']['phase'],'plan_id':b['plan_id'],'request_id':b['request_id']}
        raise InvalidInput('Unsupported series producer kind')
    def checked_produce(writer):
        value=produce(writer)
        if check_cancelled is not None:check_cancelled()
        return value
    return store.build(root,desc,checked_produce)


prepare=build


def _source_authorize(root, requirement, *, plan, request_id, admission=None):
    # Current requesting-job projections are permission, not immutable source
    # dependencies. They are checked afresh on every access, outside source
    # capture, so ordinary job progress cannot poison a READY source artifact.
    from data.verified_inputs import _DEPENDENCIES
    token=_DEPENDENCIES.set(None)
    try:return targets._authorize(root,requirement,plan=plan,request_id=request_id,admission=admission)
    finally:_DEPENDENCIES.reset(token)


@contextmanager
def source_context(root, plan, phase, horizon, *, request_id, admission=None):
    """Use READY verified sources in native Feature arithmetic/verification.

    Original source rows are retained for the native source digest and lineage;
    the native causal Feature prefix and exact phase endpoint projection remain
    unchanged. Source verification and price construction are never replayed.
    """
    from pathlib import Path
    from unittest.mock import patch
    from data import fx_feature_store
    context=current(root)
    _need(context is not None and context.implementation,'Prepared source access requires an explicit task context')
    requirements=targets.requirements(plan,phase,[horizon],families=('price_return',))
    for requirement in requirements:
        _source_authorize(root,requirement,plan=plan,request_id=request_id,admission=admission)
    data={'root':Path(root).resolve(),'plan':plan,'phase':phase,'horizon':horizon,
          'request_id':request_id,'admission':admission,'requirements':requirements}
    def verified(source,binding,policy,loader):
        _need(source.root==data['root'],'Prepared source crossed the exact task root')
        choices=[r for r in requirements if r['inputs']['price_snapshot']==binding and r['inputs']['batch_policy']==policy]
        _need(len(choices)==1,'Prepared source differs from this exact frozen member')
        requirement=choices[0]
        _source_authorize(root,requirement,plan=plan,request_id=request_id,admission=admission)
        manifest=store.open_artifact(root,price_descriptor(_base(requirement),context.implementation))
        return store.read_json(root,manifest,'snapshot'),list(store.read_rows(root,manifest,'source_prices'))
    token=_SOURCES.set(data)
    try:
        with patch.object(fx_feature_store,'verified_prices',verified):yield
    finally:_SOURCES.reset(token)


def source_active(root):
    from pathlib import Path
    value=_SOURCES.get()
    return value is not None and value['root']==Path(root).resolve()


def phase_prices(root,member,plan,period,*,schedule_only=False):
    """Read a bounded phase projection; never create a missing foundation."""
    _need(source_active(root),'Prepared source projection has no task authority')
    data=_SOURCES.get();context=current(root)
    _need(plan['plan_id']==data['plan']['plan_id'],'Prepared source belongs to another frozen plan')
    choices=[r for r in data['requirements'] if r['inputs']['instrument_id']==member['instrument_id'] and r['inputs']['period']==period]
    _need(len(choices)==1,'Prepared source interval differs from its authorized phase')
    requirement=choices[0]
    _source_authorize(root,requirement,plan=plan,request_id=data['request_id'],admission=data['admission'])
    manifest=store.open_artifact(root,price_descriptor(_base(requirement),context.implementation))
    if schedule_only:
        payload=store.read_json(root,manifest,'schedule')
        return payload['schedule'],payload['anchors'],payload['policy']
    return {'snapshot':canonical_bytes(store.read_json(root,manifest,'snapshot')),
            'prices':list(store.read_rows(root,manifest,'prices',start_inclusive=period['start_inclusive'],end_exclusive=period['end_exclusive'],date_field='reference_time'))}


@contextmanager
def view_context(views):
    token=_VIEWS.set(tuple(deepcopy(list(views))))
    try:yield
    finally:_VIEWS.reset(token)


def active():return _VIEWS.get() is not None


def read(root, requirement):
    context=current(root);_need(context is not None and context.role=='consumer','Exact series view requires its consumer context')
    candidates=[d for d in (_VIEWS.get() or ()) if d['kind']==VIEW and d['inputs']['requirement']==requirement]
    _need(len(candidates)==1,'Exact requesting job view is absent or ambiguous')
    desc=validate(candidates[0]);b=desc['inputs']
    _need(desc['implementation']==context.implementation and b['request_id']==context.request_id
          and context.plan is not None and b['plan_id']==context.plan['plan_id'],'Another job cannot consume this view')
    _authorize(root,desc,[{'requirement':requirement,'plan':context.plan,'request_id':context.request_id}],None)
    view=store.open_artifact(root,desc);binding=store.read_json(root,view,'series');series=store.open_artifact(root,binding['descriptor'])
    _need(store.manifest_reference(series)==binding['reference'],'Exact view source series changed')
    period=requirement['inputs']['period'];rows=[]
    for ref in store.read_json(root,series,'chunks'):
        chunk=store.open_artifact(root,ref['descriptor']);_need(store.manifest_reference(chunk)==ref['reference'],'Series chunk ancestry differs')
        rows.extend(_rows(root,chunk,allowed=[period]))
    rows.sort(key=lambda r:r['prediction_anchor']);_need(len({r['prediction_anchor'] for r in rows})==len(rows),'Duplicate exact-view anchors')
    exclusions=Counter()
    for endpoint in store.read_rows(root,series,'endpoints',start_inclusive=period['start_inclusive'],end_exclusive=period['end_exclusive'],date_field='prediction_anchor'):
        if not _inside(endpoint,period):exclusions['ENDPOINT_OUTSIDE_PHASE']+=1
    if requirement['kind']==targets.SPOT:return rows,dict(exclusions)
    original=store.read_json(root,series,'original');base=b['series']['inputs']['base']['inputs']
    return {'definition':original['definition'],'manifest':original['manifest'],'observations':rows,
            'source_metadata':{'funding_snapshot':base['funding_snapshot'],'funding_model':base['funding_model']}}
