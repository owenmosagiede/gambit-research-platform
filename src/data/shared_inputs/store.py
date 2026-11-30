"""Immutable bounded publications; consumers never create files or invoke builders."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from datetime import date
from pathlib import Path
import builtins
import fcntl
import gzip
import hashlib
import json
import os
import re
import shutil
import stat
import uuid
import zlib

from data.transformations.identity import canonical_bytes, digest
from . import directory
from .contracts import InvalidInput, MissingInput, key_for

SCHEMA = 'gambit_shared_input_artifact_v1'
CHUNK_BYTES = 1024 * 1024
MAX_ROW_BYTES = 8 * 1024 * 1024
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_MANIFEST_BYTES = 32 * 1024 * 1024
_NAME = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,95}\Z')
_HEX = re.compile(r'[a-f0-9]{64}\Z')
_PUBLICATION = ContextVar('shared_input_private_publication',default=None)


def _json(value):
    def pairs(items):
        out = {}
        for k, v in items:
            if k in out: raise InvalidInput('Duplicate shared-input JSON key')
            out[k] = v
        return out
    try:
        return json.loads(value, object_pairs_hook=pairs,
                          parse_constant=lambda x: (_ for _ in ()).throw(InvalidInput('Nonfinite shared-input JSON')))
    except (ValueError, TypeError, UnicodeError) as error:
        raise InvalidInput('Invalid shared-input JSON') from error


def _signature(path):
    from data.verified_inputs import _signature as signature
    return _json(json.dumps(signature(str(path))))


def _file_signature(path):
    info=path.lstat()
    return [info.st_dev,info.st_ino,info.st_mode,info.st_size,info.st_mtime_ns,info.st_ctime_ns]


def _ancestor_signature(path):
    try:info=path.lstat()
    except FileNotFoundError:return None
    return (_file_signature(path) if stat.S_ISLNK(info.st_mode)
            else [info.st_dev,info.st_ino,info.st_mode])


def _ancestors(dependencies):
    result={}
    for name in dependencies:
        for parent in Path(name).parents:
            result[str(parent)]=_ancestor_signature(parent)
    return result


def _trusted(path, base, *, is_directory=False):
    try:
        info = path.lstat()
        owner = base.lstat()
    except FileNotFoundError as error:
        raise InvalidInput('Published shared-input path is missing') from error
    if (stat.S_ISLNK(info.st_mode) or (stat.S_ISDIR(info.st_mode) if is_directory else stat.S_ISREG(info.st_mode)) is False
            or info.st_mode & 0o022 or info.st_uid != owner.st_uid
            or path.resolve() != path or not path.is_relative_to(base)):
        raise InvalidInput('Shared-input publication permissions or path are unsafe')
    return info


def _read(path, limit, base):
    _trusted(path, base)
    before = _signature(path)
    if path.stat().st_size > limit: raise InvalidInput('Shared-input file exceeds its read bound')
    with path.open('rb') as stream: raw = stream.read(limit + 1)
    if len(raw) > limit or _signature(path) != before:
        raise InvalidInput('Shared-input file changed during read')
    return raw


def _fsync(directory_path):
    fd = os.open(directory_path, os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)


def _write(path, raw):
    if _PUBLICATION.get() is not None:
        # Confined producers cannot change file metadata. Private output is
        # created read-only (possibly narrowed by umask); the coordinator sets
        # final publication modes after taking its exclusive copy.
        fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_CLOEXEC,0o440)
        with os.fdopen(fd,'wb') as stream:
            stream.write(raw);stream.flush();os.fsync(stream.fileno())
        return
    with path.open('xb') as stream:
        stream.write(raw); stream.flush(); os.fsync(stream.fileno())
    os.chmod(path, 0o440)


def _semantic(manifest):
    return {k: manifest[k] for k in ('schema', 'id', 'version', 'descriptor', 'metadata', 'files')}


def manifest_reference(manifest):
    return {k: manifest[k] for k in ('id', 'version', 'content_sha256')}


def _dependencies_unchanged(dependencies):
    try: return all(_signature(Path(path)) == value for path, value in dependencies.items())
    except (OSError, ValueError, TypeError): return False


def _artifact(root, desc):
    base = directory(root)
    return base, base / 'artifacts' / key_for(desc)


def open_artifact(root, desc):
    base, folder = _artifact(root, desc)
    if base.exists():_trusted(base,base,is_directory=True)
    if folder.parent.exists():_trusted(folder.parent,base,is_directory=True)
    if folder.is_symlink():raise InvalidInput('Shared-input artifact directory is a symlink')
    revoked = base / 'revoked' / (key_for(desc) + '.json')
    if revoked.exists() or revoked.is_symlink():
        raise InvalidInput('Shared input is revoked; external investigation is required')
    if not folder.exists(): raise MissingInput(desc)
    _trusted(base, base, is_directory=True)
    _trusted(folder.parent, base, is_directory=True)
    _trusted(folder, base, is_directory=True)
    manifest = _json(_read(folder / 'manifest.json', MAX_MANIFEST_BYTES, base))
    required = {'schema','id','version','descriptor','source_root','metadata','files','file_witnesses','dependencies','ancestor_witnesses','created_at','content_sha256','manifest_sha256'}
    if (type(manifest) is not dict or set(manifest) != required or manifest['schema'] != SCHEMA
            or manifest['id'] != 'SHAREDINPUT_' + key_for(desc) or manifest['version'] != '1.0.0'
            or manifest['descriptor'] != desc or manifest['source_root'] != str(Path(root).resolve())
            or manifest['content_sha256'] != digest(_semantic(manifest))
            or manifest['manifest_sha256'] != digest({k:v for k,v in manifest.items() if k != 'manifest_sha256'})
            or type(manifest['files']) is not dict or type(manifest['dependencies']) is not dict
            or type(manifest['file_witnesses']) is not dict
            or type(manifest['ancestor_witnesses']) is not dict
            or not _dependencies_unchanged(manifest['dependencies'])):
        raise InvalidInput('Shared-input manifest or source dependencies differ')
    try:
        if _ancestors(manifest['dependencies'])!=manifest['ancestor_witnesses']:
            raise InvalidInput('Shared-input source ancestry changed')
    except OSError as error:raise InvalidInput('Shared-input source ancestry is unavailable') from error
    for name,signature in manifest['file_witnesses'].items():
        if not isinstance(name,str) or Path(name).name!=name or name in ('.','..'):
            raise InvalidInput('Shared-input publication witness path differs')
        path=folder/name;_trusted(path,base)
        if _file_signature(path)!=signature:
            raise InvalidInput('Shared-input publication file changed')
    return manifest


# Deliberate service-facing alias; all filesystem I/O in this module uses Path.open.
open = open_artifact


class Writer:
    def __init__(self, root, stage, *, reserve=None):
        self.root, self.stage = Path(root).resolve(), stage
        self.reserve=reserve;self.reserved_bytes=0
        self.files = {}
        self.dependencies = {}

    def write_member(self,path,raw):
        # Task capacity is reserved before the first filesystem byte is written.
        # On failure the reservation remains attached to retained private files.
        if self.reserve is not None:self.reserve(len(raw))
        self.reserved_bytes+=len(raw)
        _write(path,raw)

    def dependency(self, path, *, allow_absent=False):
        path = Path(path).absolute()
        if not path.is_relative_to(self.root):
            project=Path(__file__).resolve().parents[3]
            label=('runtime_project/'+path.relative_to(project).as_posix() if path.is_relative_to(project) else 'external/'+path.name)[:240]
            try:
                info=path.lstat();kind='symlink' if stat.S_ISLNK(info.st_mode) else 'directory' if stat.S_ISDIR(info.st_mode) else 'regular' if stat.S_ISREG(info.st_mode) else 'special'
            except OSError:kind='unavailable'
            raise InvalidInput('Shared-input dependency escaped source root ('+kind+': '+label+')')
        value = _signature(path)
        if value is None and not allow_absent:raise InvalidInput('A declared source dependency is missing')
        previous = self.dependencies.get(str(path), value)
        if previous != value: raise InvalidInput('Source changed during preparation')
        self.dependencies[str(path)] = value

    def _name(self, name):
        if not isinstance(name, str) or not _NAME.fullmatch(name) or name in self.files:
            raise InvalidInput('Invalid or duplicate shared-input member name')

    def write_json(self, name, value):
        self._name(name); raw = canonical_bytes(value)
        if len(raw) > MAX_JSON_BYTES: raise InvalidInput('Shared JSON exceeds read bound')
        filename = name + '.json'; self.write_member(self.stage / filename, raw)
        self.files[name] = {'format':'json','file':filename,'sha256':hashlib.sha256(raw).hexdigest(),'bytes':len(raw)}

    def write_rows(self, name, rows, *, date_field=None):
        self._name(name)
        if date_field is not None and not isinstance(date_field, str): raise InvalidInput('Invalid date field')
        chunks=[]; pending=[]; size=0; count=0
        def flush():
            nonlocal pending, size
            if not pending:return
            raw=b''.join(line for line,_ in pending); compressed=gzip.compress(raw,mtime=0)
            filename=name+'-'+str(len(chunks)).zfill(6)+'.jsonl.gz';self.write_member(self.stage/filename,compressed)
            chunk={'file':filename,'sha256':hashlib.sha256(compressed).hexdigest(),'bytes':len(compressed),'raw_bytes':len(raw),'rows':len(pending)}
            if date_field is not None:
                dates=[row[date_field] for _,row in pending]
                try:
                    if any(not isinstance(value,str) or date.fromisoformat(value).isoformat()!=value for value in dates):
                        raise ValueError()
                except (ValueError,TypeError):raise InvalidInput('Invalid date-indexed row') from None
                chunk.update(date_start=min(dates),date_end=max(dates))
            chunks.append(chunk);pending=[];size=0
        for row in rows:
            line=canonical_bytes(row)+b'\n'
            if len(line)>MAX_ROW_BYTES:raise InvalidInput('Shared row exceeds read bound')
            if pending and (size+len(line)>CHUNK_BYTES or len(pending)>=1024):flush()
            pending.append((line,row));size+=len(line);count+=1
        flush()
        self.files[name]={'format':'jsonl_gzip','row_count':count,'date_field':date_field,'chunks':chunks}


def build(root, desc, producer):
    from data.verified_inputs import _DEPENDENCIES
    from .witnesses import precise_definition_witnesses
    from . import current
    context=current(root)
    if context is not None and context.role=='consumer':
        raise InvalidInput('Research consumers cannot build shared inputs; request external preparation')
    if _PUBLICATION.get() is not None:
        return _proposal_build(root,desc,producer,*_PUBLICATION.get())
    base, folder=_artifact(root,desc)
    base.mkdir(parents=True,exist_ok=True,mode=0o750)
    _trusted(base,base,is_directory=True)
    for name in ('artifacts','locks','staging','revoked'):
        p=base/name;p.mkdir(exist_ok=True,mode=0o750);_trusted(p,base,is_directory=True)
    lock_path=base/'locks'/(key_for(desc)+'.lock')
    with lock_path.open('a+b') as lease:
        os.chmod(lock_path,0o640);fcntl.flock(lease,fcntl.LOCK_EX)
        if folder.exists() or (base/'revoked'/(key_for(desc)+'.json')).exists():
            return open_artifact(root,desc)
        stage=base/'staging'/(key_for(desc)+'-'+uuid.uuid4().hex);stage.mkdir(mode=0o750)
        writer=Writer(root,stage);captured={};token=_DEPENDENCIES.set(captured)
        try:
            with precise_definition_witnesses():metadata=producer(writer)
            if type(metadata) is not dict:raise InvalidInput('Shared-input producer must return metadata')
            for path,value in captured.items():
                value=_json(json.dumps(value))
                if path in writer.dependencies and writer.dependencies[path]!=value:
                    raise InvalidInput('Source changed during shared-input preparation')
                writer.dependencies[path]=value
            if not _dependencies_unchanged(writer.dependencies):raise InvalidInput('Source changed during shared-input preparation')
            manifest={'schema':SCHEMA,'id':'SHAREDINPUT_'+key_for(desc),'version':'1.0.0','descriptor':desc,'source_root':str(Path(root).resolve()),'metadata':metadata,'files':writer.files,'file_witnesses':{p.name:_file_signature(p) for p in stage.iterdir()},'dependencies':writer.dependencies,'ancestor_witnesses':_ancestors(writer.dependencies),'created_at':datetime.now(timezone.utc).isoformat()}
            manifest['content_sha256']=digest(_semantic(manifest));manifest['manifest_sha256']=digest(manifest)
            raw=canonical_bytes(manifest)
            if len(raw)>MAX_MANIFEST_BYTES:raise InvalidInput('Shared-input manifest exceeds read bound')
            _write(stage/'manifest.json',raw);_fsync(stage)
            if folder.exists():raise InvalidInput('Conflicting shared-input publication')
            os.rename(stage,folder);os.chmod(folder,0o550);_fsync(folder.parent)
            return open_artifact(root,desc)
        finally:
            _DEPENDENCIES.reset(token)
            if stage.exists():
                shutil.rmtree(stage)


def _member(root, manifest, name):
    fresh=open_artifact(root,manifest['descriptor'])
    if fresh != manifest:raise InvalidInput('Shared-input manifest changed during consumption')
    if name not in manifest['files']:raise InvalidInput('Shared-input member is missing')
    return directory(root)/'artifacts'/key_for(manifest['descriptor']),manifest['files'][name]


def _bytes(root, folder, entry, limit):
    name=entry.get('file')
    if not isinstance(name,str) or Path(name).name!=name or name in ('.','..'):
        raise InvalidInput('Shared-input member path is invalid')
    raw=_read(folder/name,limit,directory(root))
    if len(raw)!=entry.get('bytes') or hashlib.sha256(raw).hexdigest()!=entry.get('sha256'):
        raise InvalidInput('Shared-input member checksum differs')
    return raw


def read_json(root, manifest, name):
    folder,entry=_member(root,manifest,name)
    if entry.get('format')!='json':raise InvalidInput('Shared-input member format differs')
    raw=_bytes(root,folder,entry,MAX_JSON_BYTES);value=_json(raw)
    if canonical_bytes(value)!=raw:raise InvalidInput('Shared-input JSON is not canonical')
    return value


def read_rows(root, manifest, name, *, start_inclusive=None, end_exclusive=None, date_field=None):
    folder,entry=_member(root,manifest,name)
    if entry.get('format')!='jsonl_gzip' or type(entry.get('chunks')) is not list:
        raise InvalidInput('Shared-input row format differs')
    if date_field is not None and entry.get('date_field')!=date_field:
        raise InvalidInput('Shared-input date selector differs')
    expression=(re.compile(rb'"'+re.escape(date_field.encode('ascii'))+rb'":"(\d{4}-\d{2}-\d{2})"')
                if date_field is not None else None)
    total=0
    for chunk in entry['chunks']:
        if date_field is not None:
            if start_inclusive is not None and chunk['date_end']<start_inclusive:continue
            if end_exclusive is not None and chunk['date_start']>=end_exclusive:continue
        compressed=_bytes(root,folder,chunk,MAX_ROW_BYTES+CHUNK_BYTES)
        decoder=zlib.decompressobj(16+zlib.MAX_WBITS)
        raw=decoder.decompress(compressed,MAX_ROW_BYTES+CHUNK_BYTES+1)
        if (len(raw)>MAX_ROW_BYTES+CHUNK_BYTES or not decoder.eof or decoder.unused_data
                or decoder.unconsumed_tail or len(raw)!=chunk.get('raw_bytes')):
            raise InvalidInput('Shared-input decompression bound or size differs')
        lines=raw.splitlines()
        if len(lines)!=chunk.get('rows'):raise InvalidInput('Shared-input row count differs')
        total+=len(lines)
        for line in lines:
            # Date selection precedes value decoding, preserving the existing
            # P1/P2 rule even when a boundary bisects a compressed chunk.
            if expression is not None:
                matches=expression.findall(line)
                if len(matches)!=1:raise InvalidInput('Shared-input row date is ambiguous')
                when=matches[0].decode('ascii')
                if start_inclusive is not None and when<start_inclusive:continue
                if end_exclusive is not None and when>=end_exclusive:continue
            value=_json(line)
            if canonical_bytes(value)!=line:raise InvalidInput('Shared-input row is not canonical')
            if date_field is not None:
                if value.get(date_field)!=when:raise InvalidInput('Shared-input row date differs')
            yield value
    if date_field is None and total!=entry.get('row_count'):
        raise InvalidInput('Shared-input member total count differs')
    if open_artifact(root,manifest['descriptor'])!=manifest:
        raise InvalidInput('Shared input changed before read acceptance')


@contextmanager
def proposal_publication(staging_root, publish, *, reserve=None, release=None):
    """Worker-only private output route; the callback talks to a trusted broker.

    No shared directory, lock, or final record is created by this route. The
    coordinator binds the callback/claim; a worker cannot grant itself a role.
    """
    staging_root=Path(staging_root)
    if (not staging_root.is_absolute() or staging_root.resolve()!=staging_root
            or staging_root.is_symlink() or not staging_root.is_dir() or not callable(publish)):
        raise InvalidInput('Invalid claim-private shared-input staging route')
    if (reserve is None)!=(release is None) or (reserve is not None and (not callable(reserve) or not callable(release))):
        raise InvalidInput('Private staging needs paired reserve/release capacity callbacks')
    token=_PUBLICATION.set((staging_root,publish,reserve,release))
    try:yield
    finally:_PUBLICATION.reset(token)


def _proposal_build(root,desc,producer,staging_root,publish,reserve=None,release=None):
    from data.verified_inputs import _DEPENDENCIES
    from .witnesses import precise_definition_witnesses
    from . import current
    context=current(root)
    if context is None or context.role!='producer' or context.implementation!=desc['implementation']:
        raise InvalidInput('Private publication requires its explicit producer implementation')
    base,folder=_artifact(root,desc)
    if folder.exists() or (base/'revoked'/(key_for(desc)+'.json')).exists():
        return open_artifact(root,desc)
    if staging_root.is_relative_to(base) or staging_root.is_relative_to(Path(root).resolve()):
        raise InvalidInput('Worker staging cannot be an authoritative source/publication directory')
    stage=staging_root/(key_for(desc)+'-'+uuid.uuid4().hex);stage.mkdir(mode=0o750)
    writer=Writer(root,stage,reserve=reserve);captured={};token=_DEPENDENCIES.set(captured);success=False
    try:
        with precise_definition_witnesses():metadata=producer(writer)
        if type(metadata) is not dict:raise InvalidInput('Shared producer must return bounded metadata')
        for path,value in captured.items():
            value=_json(json.dumps(value))
            if path in writer.dependencies and writer.dependencies[path]!=value:
                raise InvalidInput('Source changed during private shared-input preparation')
            writer.dependencies[path]=value
        if not _dependencies_unchanged(writer.dependencies):raise InvalidInput('Source changed during private preparation')
        manifest={'schema':SCHEMA,'id':'SHAREDINPUT_'+key_for(desc),'version':'1.0.0','descriptor':desc,
            'source_root':str(Path(root).resolve()),'metadata':metadata,'files':writer.files,
            'file_witnesses':{p.name:_file_signature(p) for p in stage.iterdir()},
            'dependencies':writer.dependencies,'ancestor_witnesses':_ancestors(writer.dependencies),
            'created_at':datetime.now(timezone.utc).isoformat()}
        manifest['content_sha256']=digest(_semantic(manifest));manifest['manifest_sha256']=digest(manifest)
        raw=canonical_bytes(manifest)
        if len(raw)>MAX_MANIFEST_BYTES:raise InvalidInput('Shared-input manifest exceeds read bound')
        writer.write_member(stage/'manifest.json',raw);_fsync(stage)
        publish(desc,stage,manifest)
        result=open_artifact(root,desc)
        if result['content_sha256']!=manifest['content_sha256']:
            raise InvalidInput('Broker acknowledged different shared scientific content')
        success=True;return result
    finally:
        _DEPENDENCIES.reset(token)
        # Failed private proposals remain visible to claim recovery. A consumer
        # never reads them, and no age-based deletion policy is introduced.
        if success and stage.exists():
            shutil.rmtree(stage)
            if release is not None:release(writer.reserved_bytes)


def publication_proposal(desc,stage,manifest):
    """Bounded wire metadata; source bytes remain in claim-private staging."""
    prefix='artifacts/'+key_for(desc)
    if manifest['descriptor']!=desc or manifest['content_sha256']!=digest(_semantic(manifest)):
        raise InvalidInput('Shared proposal descriptor/scientific content differs')
    files=[]
    for path in sorted(Path(stage).iterdir()):
        if path.is_symlink() or not path.is_file():raise InvalidInput('Shared proposal contains a special path')
        raw=path.read_bytes()
        if len(raw)>MAX_MANIFEST_BYTES:raise InvalidInput('Shared proposal member exceeds bounded size')
        files.append({'area':'inputs','source':str(path),'destination':prefix+'/'+path.name,
                      'sha256':hashlib.sha256(raw).hexdigest(),'bytes':len(raw),'mode':0o440})
    return {'files':files,'atomic_tree':{'area':'inputs','destination':prefix},
            'metadata':{'shared_descriptor':desc,'shared_content_sha256':manifest['content_sha256']}}


def proposal_callbacks(root,broker,proposal,*,authorize):
    """Trusted coordinator adapter. Workers never invoke authoritative I/O.

    `authorize(task, descriptor)` revalidates the registry artifact claim and
    current P2 authorities. It runs before any value decoding/installation.
    Operational inode witnesses are rebound after the broker takes exclusive
    copies; the scientific content hash and original dependencies never change.
    """
    if not callable(authorize):raise InvalidInput('A trusted current task authorizer is required')
    desc=proposal['metadata']['shared_descriptor'];content=proposal['metadata']['shared_content_sha256']
    prefix='artifacts/'+key_for(desc)
    tree=proposal.get('atomic_tree',proposal.get('tree',{}))
    if {k:tree.get(k) for k in ('area','destination')}!={'area':'inputs','destination':prefix}:
        raise InvalidInput('Shared proposal tree differs from its exact artifact key')
    base=directory(root);owner=base.stat()
    if owner.st_uid!=os.geteuid():
        raise InvalidInput('Worker-pool shelf must already be owned by the coordinator; migrate to a separate v2 shelf')
    if broker.destinations.get('inputs')!=base:
        raise InvalidInput('Broker shared shelf differs from the configured read shelf')
    def manifest_path(sealed):
        matches=[broker._sealed_member_path(sealed,m) for m in sealed['files'] if m['destination']==prefix+'/manifest.json']
        if len(matches)!=1:raise InvalidInput('Shared proposal needs exactly one complete manifest')
        return matches[0]
    def checked(sealed,task):
        if task.get('kind')!='preparation' or task.get('artifact_key')!=key_for(desc):
            raise InvalidInput('Claim does not own this exact shared artifact key')
        authorize(task,desc)
        path=manifest_path(sealed);m=_json(path.read_bytes())
        if (m.get('schema')!=SCHEMA or m.get('descriptor')!=desc or m.get('id')!='SHAREDINPUT_'+key_for(desc)
                or m.get('source_root')!=str(Path(root).resolve()) or m.get('content_sha256')!=content
                or digest(_semantic(m))!=content):
            raise InvalidInput('Sealed shared proposal scientific/source identity differs')
        return path,m
    def reseal(sealed,task):
        path,m=checked(sealed,task)
        tree=Path(sealed['tree']['sealed_path'])
        if tree.stat().st_uid!=owner.st_uid:
            raise InvalidInput('Broker private tree owner differs from the qualified v2 shelf')
        witnesses={}
        for member in sealed['files']:
            target=Path(member['sealed_path'])
            if target.stat().st_uid!=owner.st_uid:
                raise InvalidInput('Broker private file owner differs from the qualified v2 shelf')
            os.chmod(target,0o440)
            if target!=path:witnesses[target.name]=_file_signature(target)
        if set(witnesses)!=set(m['file_witnesses']):raise InvalidInput('Unmanifested shared proposal member')
        m['file_witnesses']=witnesses;m['manifest_sha256']=digest({k:v for k,v in m.items() if k!='manifest_sha256'})
        os.chmod(path,0o640)
        with path.open('wb') as out:out.write(canonical_bytes(m));out.flush();os.fsync(out.fileno())
        os.chmod(path,0o440)
    def validate(sealed,task):
        path,m=checked(sealed,task)
        if (m['manifest_sha256']!=digest({k:v for k,v in m.items() if k!='manifest_sha256'})
                or not _dependencies_unchanged(m['dependencies'])
                or _ancestors(m['dependencies'])!=m['ancestor_witnesses']):
            raise InvalidInput('Shared source changed before fenced publication')
        known={broker._sealed_member_path(sealed,x).name:x for x in sealed['files'] if broker._sealed_member_path(sealed,x)!=path}
        declared=[]
        for entry in m['files'].values():
            declared.extend([entry] if entry.get('format')=='json' else entry.get('chunks',[]))
        if {e['file'] for e in declared}!=set(known):raise InvalidInput('Incomplete shared artifact file set')
        for entry in declared:
            target=broker._sealed_member_path(sealed,known[entry['file']]);raw=target.read_bytes()
            if len(raw)!=entry['bytes'] or hashlib.sha256(raw).hexdigest()!=entry['sha256']:
                raise InvalidInput('Sealed shared artifact member checksum differs')
            if _file_signature(target)!=m['file_witnesses'][target.name]:raise InvalidInput('Sealed shared file witness changed')
        for entry in m['files'].values():
            if entry.get('format')=='json':
                raw=broker._sealed_member_path(sealed,known[entry['file']]).read_bytes()
                if len(raw)>MAX_JSON_BYTES or canonical_bytes(_json(raw))!=raw:
                    raise InvalidInput('Sealed shared JSON is not canonical/bounded')
            elif entry.get('format')=='jsonl_gzip':
                count=0
                for chunk in entry['chunks']:
                    raw=broker._sealed_member_path(sealed,known[chunk['file']]).read_bytes()
                    dec=zlib.decompressobj(16+zlib.MAX_WBITS)
                    values=dec.decompress(raw,MAX_ROW_BYTES+CHUNK_BYTES+1)
                    if (not dec.eof or dec.unused_data or dec.unconsumed_tail or len(values)!=chunk['raw_bytes']
                            or len(values)>MAX_ROW_BYTES+CHUNK_BYTES):
                        raise InvalidInput('Sealed shared row compression/size differs')
                    lines=values.splitlines();count+=len(lines)
                    if len(lines)!=chunk['rows'] or any(len(line)>MAX_ROW_BYTES or canonical_bytes(_json(line))!=line for line in lines):
                        raise InvalidInput('Sealed shared row format/count differs')
                if count!=entry['row_count']:raise InvalidInput('Sealed shared total row count differs')
            else:raise InvalidInput('Unsupported sealed shared representation')
        return manifest_reference(m)
    def acknowledge(sealed,task,installed):
        # Final fence already owns publication; recheck current P2 authority at
        # acknowledgement as well as the broker's claim/uncancelled check.
        authorize(task,desc)
        m=open_artifact(root,desc)
        if m['content_sha256']!=content:raise InvalidInput('Installed shared artifact differs from sealed proposal')
        return {'shared_input':manifest_reference(m),'artifact_key':key_for(desc)}
    def fenced_validate(sealed,task):
        _,m=checked(sealed,task)
        if not _dependencies_unchanged(m['dependencies']) or _ancestors(m['dependencies'])!=m['ancestor_witnesses']:
            raise InvalidInput('Source witnesses changed before the publication fence')
    return {'reseal':reseal,'validate':validate,'acknowledge':acknowledge,'fenced_validate':fenced_validate}


def commit_proposal(root,broker,claim,proposal,*,authorize,expected_checkpoint=None):
    callbacks=proposal_callbacks(root,broker,proposal,authorize=authorize)
    return broker.publish(claim,proposal['files'],expected_checkpoint=expected_checkpoint,
        metadata=proposal['metadata'],atomic_tree=proposal['atomic_tree'],**callbacks)
