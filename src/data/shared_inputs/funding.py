"""Verify funding captures once externally; read bounded exact currency histories."""
from copy import deepcopy
from datetime import date

from data.transformations.contracts import normalize_reference
from .contracts import InvalidInput, descriptor as make_descriptor
from . import store


def descriptor(binding, implementation):
    return make_descriptor('funding', {'funding_snapshot':normalize_reference(binding)}, implementation)


def requirement(binding, implementation=None):
    if implementation is not None:return descriptor(binding,implementation)
    return {'kind':'funding','inputs':{'funding_snapshot':normalize_reference(binding)}}


def prepare(root, binding, implementation):
    from data import fx_funding
    desc=descriptor(binding,implementation)
    def produce(writer):
        # Explicit legacy verifier is the oracle; never route through load().
        snapshot,rows=fx_funding._load(root,binding)
        writer.write_json('snapshot',snapshot)
        for currency,values in sorted(rows.items()):
            writer.write_rows('rates_'+currency,values,date_field='date')
        return {'funding_snapshot':deepcopy(binding),'currencies':sorted(rows),
                'row_count':sum(len(values) for values in rows.values())}
    return store.build(root,desc,produce)


def read(root, binding, implementation, *, currencies=None, end_exclusive=None):
    desc=descriptor(binding,implementation);manifest=store.open_artifact(root,desc)
    snapshot=store.read_json(root,manifest,'snapshot')
    from data.transformations.identity import reference
    if reference(snapshot)!=binding or manifest['metadata'].get('funding_snapshot')!=binding:
        raise InvalidInput('Prepared funding snapshot differs from its frozen reference')
    available=manifest['metadata'].get('currencies')
    if type(available) is not list or available!=snapshot['body']['currencies']:
        raise InvalidInput('Prepared funding currencies differ')
    selected=available if currencies is None else list(currencies)
    if len(set(selected))!=len(selected) or any(c not in available for c in selected):
        raise InvalidInput('Requested funding currencies are unsupported or duplicated')
    if end_exclusive is not None:
        try:
            if date.fromisoformat(end_exclusive).isoformat()!=end_exclusive:raise ValueError()
        except (ValueError,TypeError):raise InvalidInput('Invalid funding cutoff') from None
    result={}
    for currency in selected:
        values=list(store.read_rows(root,manifest,'rates_'+currency,end_exclusive=end_exclusive,date_field='date'))
        if end_exclusive is not None and currency=='SGD':
            following=store.read_rows(root,manifest,'rates_'+currency,start_inclusive=end_exclusive,date_field='date')
            successor=next(following,None)
            if successor is not None:values.append(dict(successor,rate_pct=None))
            following.close()
        result[currency]=values
    if store.open_artifact(root,desc)!=manifest:
        raise InvalidInput('Prepared funding changed before acceptance')
    return snapshot,result
