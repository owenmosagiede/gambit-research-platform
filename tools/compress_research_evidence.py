#!/usr/bin/env python3
"""Finite, reviewed, additive evidence conversion; never retires source files.

Run only in a coordinated maintenance window. The separate retirement operation
must establish recovery coverage first; this tool deliberately has no delete mode.
"""
from contextlib import ExitStack
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from data.alfred_onboarding import strict_json
from research.contracts import canonical, digest, ref, ResearchError
from research.store import lock, read_json, ResearchStore, install_bytes
from research.evidence_storage import Payload, encode_file, path, file_digest, MIN_BYTES, enabled

MAX_CATALOG = 8*1024*1024


def nodes(value):
    if isinstance(value,dict):
        yield value
        for child in value.values(): yield from nodes(child)
    elif isinstance(value,list):
        for child in value: yield from nodes(child)


def plan(root, maximum_bytes=256*1024*1024, *, resuming=frozenset()):
    """Read-only complete reference separation; unknown catalogues fail closed."""
    root=Path(root).resolve(); research={}; other=set(); basis=hashlib.sha256()
    for folder in ('definitions','config','storage/catalog'):
        for p in sorted((root/folder).rglob('*.json')):
            relative=p.relative_to(root).as_posix();path(root,relative)
            if p.stat().st_size>MAX_CATALOG: raise ResearchError('Unparsed oversized catalogue: '+relative)
            before=file_digest(p)
            with p.open('rb') as stream: data=stream.read(MAX_CATALOG+1)
            if len(data)>MAX_CATALOG:raise ResearchError('Catalogue exceeded bound while planning')
            value=strict_json(data)
            if file_digest(p)!=before: raise ResearchError('Catalogue changed while planning')
            # Mutable progress does not identify scientific payloads, but still
            # inspect it for references. Exclude its bytes from plan stability.
            if not relative.startswith(('storage/catalog/operations/','storage/catalog/research_payload_encodings/')):
                basis.update(canonical([relative,*before])+b'\n')
            is_artifact=relative.startswith('storage/catalog/trial_artifacts/') and p.name=='manifest.json'
            if is_artifact:
                artifact=ResearchStore(root).verify_artifact(ref(value))
                for member in artifact['members']:
                    sha=member['blob_sha256']
                    entry=research.setdefault(sha,{'member':member,'artifacts':[]})
                    if entry['member']['byte_count']!=member['byte_count']:raise ResearchError('Ambiguous evidence length')
                    entry['artifacts'].append(ref(artifact))
            else:
                for node in nodes(value):
                    if {'blob_sha256','format','byte_count'}<=node.keys():other.add(node['blob_sha256'])
                    if set(node)=={'sha256','byte_count','row_count'}:other.add(node['sha256'])
    selected=[]; total=0
    for sha, entry in sorted(research.items()):
        member=entry['member'];payload=Payload(root,member)
        if sha in other or member['byte_count']<MIN_BYTES or (payload.catalog_witness is not None and sha not in resuming):continue
        if total+member['byte_count']>maximum_bytes:continue
        selected.append(entry);total+=member['byte_count']
    result={'protocol':'gambit_evidence_conversion_plan_v1','root':str(root),
            'catalogue_basis_sha256':basis.hexdigest(),'maximum_bytes':maximum_bytes,
            'selected_decoded_bytes':total,'entries':selected,'shared_hashes_excluded':len(set(research)&other),
            'additive_only':True}
    result['plan_sha256']=digest(result)
    return result


def convert(root, reviewed, work):
    """Review hash + complete fresh plan + existing exclusive execution locks."""
    root=Path(root).resolve();work=Path(work).resolve()
    if work.is_relative_to(root) or root.is_relative_to(work):raise ResearchError('Recovery proof must be outside authority')
    if reviewed.get('plan_sha256')!=digest({k:v for k,v in reviewed.items() if k!='plan_sha256'}):raise ResearchError('Conversion plan checksum mismatch')
    if not enabled(root):raise ResearchError('Compatible storage protocol must be explicitly activated first')
    with ExitStack() as stack:
        for name in ('research-worker-service','research-executor','research-writer'):
            if not stack.enter_context(lock(root,name,nonblocking=True)):raise ResearchError('Stop services and drain execution first: '+name)
        for p in (root/'storage/catalog/operations/jobs').glob('*.json'):
            if read_json(p).get('status') in {'queued','resolving','preparing','p1','p2','waiting_for_inputs'}:raise ResearchError('Drain accepted work before conversion')
        current=plan(root,reviewed['maximum_bytes'],resuming={entry['member']['blob_sha256'] for entry in reviewed['entries']})
        if current!=reviewed:raise ResearchError('Reviewed conversion plan changed')
        work.mkdir(mode=0o700,parents=True,exist_ok=True)
        install_bytes(work/'reviewed-plan.json',canonical(reviewed)+b'\n')
        attempt=Path(tempfile.mkdtemp(prefix='attempt-',dir=work))
        try:
            for entry in reviewed['entries']:
                member=entry['member'];sha=member['blob_sha256']
                original=path(root,f'storage/payloads/sha256/{sha[:2]}/{sha}.json')
                converted=encode_file(root,original,member)
                if converted is None:continue
                # Independent recovery namespace contains the committed encoded
                # closure only, never a link or fallback to the source loose file.
                recovered=work/'recovered'/member['blob_sha256'];recovered.mkdir(parents=True,exist_ok=True)
                for source in converted.closure():
                    target=recovered/source.relative_to(root);target.parent.mkdir(parents=True,exist_ok=True)
                    if target.exists():
                        if file_digest(source)!=file_digest(target):raise ResearchError('Recovery copy mismatch')
                    else:shutil.copyfile(source,target)
                restored=Payload(recovered,member).verify()
                with original.open('rb') as raw:
                    for block in restored.chunks():
                        if raw.read(len(block))!=block:raise ResearchError('Recovered bytes differ')
                    if raw.read(1):raise ResearchError('Recovered length differs')
                for reference in entry['artifacts']:ResearchStore(root).verify_artifact(reference)
                install_bytes(work/(member['blob_sha256']+'.verified.json'),canonical({'member':member,'artifacts':entry['artifacts'],'source_retained':True,'exact_reconstruction':True,'independent_recovery':True})+b'\n')
            install_bytes(attempt/'COMPLETE.json',canonical({'plan_sha256':reviewed['plan_sha256'],'success':True,'source_files_retired':0})+b'\n')
        except BaseException as exc:
            install_bytes(attempt/'FAILED.json',canonical({'plan_sha256':reviewed['plan_sha256'],'error_type':type(exc).__name__,'error':str(exc),'source_files_retired':0})+b'\n')
            raise


def main():
    p=argparse.ArgumentParser();p.add_argument('action',choices=('plan','convert'));p.add_argument('--root',type=Path,required=True);p.add_argument('--plan',type=Path,required=True);p.add_argument('--work',type=Path);p.add_argument('--maximum-bytes',type=int,default=256*1024*1024);p.add_argument('--reviewed-sha256');a=p.parse_args()
    if a.action=='plan':
        if a.maximum_bytes<MIN_BYTES:raise ResearchError('Invalid conversion budget')
        install_bytes(a.plan,canonical(plan(a.root,a.maximum_bytes))+b'\n')
    else:
        value=read_json(a.plan)
        if not a.work or a.reviewed_sha256!=value['plan_sha256']:raise ResearchError('Exact reviewed plan and separate recovery directory required')
        convert(a.root,value,a.work)


if __name__=='__main__':main()
