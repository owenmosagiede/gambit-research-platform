"""Sealed, fenced file-before-index publication and bounded local RPC.

Workers have no writable authority paths. The coordinator owns this broker and
the registry. Native adapters validate scientific identity/admission and provide
idempotent index/event acknowledgement; the generic broker never invents science.
"""
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath
import socket
import stat
import struct
import tempfile
import uuid

from .worker_pool_registry import PoolError, PoolConflict, StaleClaim, canonical, identity, _decode

CHUNK_BYTES = 1024 * 1024
MAX_FRAME_BYTES = 16 * 1024 * 1024
MUTATIONS = frozenset(('update', 'horizon', 'sample_access', 'publish_files', 'checkpoint', 'feature_records'))
READS = frozenset(('job_snapshot', 'check_cancel'))


def mutation_id(claim, operation, payload, expected_checkpoint=None):
    """Stable delivery identity shared by native validation and accepted intent."""
    return 'COMMIT_' + identity([claim['task_id'], claim['token'], operation,
                                 expected_checkpoint, payload])


def hash_file(path):
    sha, size = hashlib.sha256(), 0
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(CHUNK_BYTES), b''):
            sha.update(block)
            size += len(block)
    return sha.hexdigest(), size


def witness(path):
    value = Path(path).stat(follow_symlinks=False)
    if not stat.S_ISREG(value.st_mode):
        raise PoolConflict('Proposal member is not a regular file')
    return [value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns]


def _fsync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _contained(root, relative):
    if not isinstance(relative, str) or PurePosixPath(relative).as_posix() != relative:
        raise PoolConflict('Publication path must use canonical POSIX spelling')
    relative = PurePosixPath(relative)
    if relative.is_absolute() or not relative.parts or any(v in ('..', '.', '') for v in relative.parts):
        raise PoolConflict('Publication path must be a confined relative path')
    root = Path(root).resolve()
    path = root.joinpath(*relative.parts)
    for parent in [path, *path.parents]:
        if parent == root:
            break
        if parent.is_symlink():
            raise PoolConflict('Symlink in publication path')
    if not path.resolve().is_relative_to(root):
        raise PoolConflict('Publication path escapes authority root')
    return path


def _ensure_directories(root,path):
    """Make new namespace entries durable without touching existing parents."""
    root=Path(root).resolve();path=Path(path)
    if path!=root:
        path=_contained(root,path.relative_to(root).as_posix())
    missing=[];current=path
    while not current.exists():
        if current==root:raise PoolConflict('Qualified publication root disappeared')
        missing.append(current);current=current.parent
    expected=root.stat().st_dev
    if not current.is_dir() or current.is_symlink() or current.stat().st_dev!=expected:
        raise PoolConflict('Publication namespace is not on its qualified filesystem')
    for directory in reversed(missing):
        try:directory.mkdir(mode=0o750)
        except FileExistsError:pass
        if (_contained(root,directory.relative_to(root).as_posix())!=directory
                or not directory.is_dir() or directory.is_symlink() or directory.stat().st_dev!=expected):
            raise PoolConflict('Publication namespace changed during creation')
        _fsync_directory(directory.parent)


class Broker:
    def __init__(self, registry, *, destinations=None, staging=None, worker_staging=None,
                 max_proposal_bytes=4*1024**3, max_files=10000, crash_hook=None):
        self.registry = registry
        self.destinations = {key: Path(value).resolve() for key, value in
                             (destinations or {'research': registry.root}).items()}
        staging_path = Path(staging or registry.root/'storage/temporary/worker-pool-broker').absolute()
        staging_path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if staging_path.is_symlink():
            raise PoolConflict('Broker staging cannot be a symlink')
        self.staging = staging_path.resolve()
        value = self.staging.stat()
        if value.st_uid != os.geteuid() or stat.S_IMODE(value.st_mode) & 0o077:
            raise PoolConflict('Broker staging must be private to its trusted owner')
        for root in self.destinations.values():
            root.mkdir(parents=True, exist_ok=True)
            if root.stat().st_dev != self.staging.stat().st_dev:
                raise PoolConflict('Staging and final authority must share a qualified filesystem')
        # Coordinator-provided map/callable; a worker never chooses its allowed root.
        self.worker_staging = worker_staging or {}
        self.max_proposal_bytes, self.max_files = max_proposal_bytes, max_files
        self.crash_hook = crash_hook or (lambda point, intent: None)

    def _source(self, claim, source):
        allowed = self.worker_staging(claim) if callable(self.worker_staging) else self.worker_staging.get(claim['worker_id'])
        if allowed is None:
            raise PoolConflict('No coordinator-bound worker staging directory')
        allowed_path = Path(allowed).absolute()
        root, source = allowed_path.resolve(), Path(source)
        if not source.is_absolute() or not source.resolve().is_relative_to(root):
            raise PoolConflict('Proposal source escapes worker staging')
        # Coordinator-provided roots may themselves have a platform alias
        # (/var -> /private/var on macOS); reject symlinks *within* that root.
        for parent in [source, *source.parents]:
            if parent in (allowed_path, root):
                break
            if parent.is_symlink():
                raise PoolConflict('Symlink within worker staging')
        relative = source.resolve().relative_to(root)
        return _contained(root, relative.as_posix())

    def seal(self, claim, files, *, expected_checkpoint=None, metadata=None, atomic_tree=None):
        """Copy bytes away from every worker alias/FD before native validation."""
        task = self.registry.verify(claim, expected_checkpoint)
        if not files or len(files) > self.max_files:
            raise PoolConflict('Invalid proposal member count')
        seal_id = 'SEALED_' + uuid.uuid4().hex
        directory = self.staging/seal_id
        directory.mkdir(mode=0o700)
        if atomic_tree:
            if atomic_tree.get('area') not in self.destinations:
                raise PoolConflict('Unknown atomic tree authority area')
            _contained(self.destinations[atomic_tree['area']], atomic_tree['destination'])
            (directory/'tree').mkdir(mode=0o750)
        sealed, seen, total = [], set(), 0
        try:
            for number, raw in enumerate(files):
                area, relative = raw.get('area', 'research'), raw['destination']
                if area not in self.destinations:
                    raise PoolConflict('Unknown authority area')
                destination = _contained(self.destinations[area], relative)
                if (area, relative) in seen:
                    raise PoolConflict('Duplicate proposal destination')
                seen.add((area, relative))
                source = self._source(claim, raw['source'])
                before = witness(source)
                checksum = raw.get('sha256')
                if (type(raw.get('bytes')) is not int or raw['bytes'] != before[2]
                        or not isinstance(checksum, str) or len(checksum) != 64
                        or any(value not in '0123456789abcdef' for value in checksum)):
                    raise PoolConflict('Proposal size/checksum descriptor mismatch')
                total += before[2]
                if total > self.max_proposal_bytes:
                    raise PoolConflict('Proposal exceeds bounded staging budget')
                if atomic_tree:
                    prefix = PurePosixPath(atomic_tree['destination'])
                    if area != atomic_tree['area'] or not PurePosixPath(relative).is_relative_to(prefix):
                        raise PoolConflict('Proposal member escapes atomic tree')
                    target = _contained(directory/'tree', PurePosixPath(relative).relative_to(prefix).as_posix())
                    _ensure_directories(directory/'tree',target.parent)
                else:
                    target = directory/str(number)
                sha, size = hashlib.sha256(), 0
                source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    with os.fdopen(source_fd, 'rb') as incoming, target.open('xb') as outgoing:
                        os.chmod(target, 0o600)
                        for block in iter(lambda: incoming.read(CHUNK_BYTES), b''):
                            size += len(block)
                            if size > before[2]:
                                raise PoolConflict('Worker changed proposal while sealing')
                            sha.update(block)
                            outgoing.write(block)
                        outgoing.flush()
                        os.fsync(outgoing.fileno())
                        opened = os.fstat(incoming.fileno())
                        if [opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns] != before:
                            raise PoolConflict('Worker changed proposal while sealing')
                except BaseException:
                    # fdopen owns source_fd after entry.
                    raise
                if witness(source) != before or size != raw['bytes'] or sha.hexdigest() != raw['sha256']:
                    raise PoolConflict('Worker proposal witness/checksum changed')
                mode = raw.get('mode', 0o600)
                if mode not in (0o600, 0o640, 0o440, 0o400):
                    raise PoolConflict('Unsupported immutable publication mode')
                os.chmod(target, mode)
                _fsync_directory(target.parent)
                sealed.append({'area': area, 'destination': relative, 'sealed_path': str(target),
                               'sha256': sha.hexdigest(), 'bytes': size, 'mode': mode,
                               'witness': witness(target)})
            _fsync_directory(directory)
            _fsync_directory(self.staging)
            proposal = {'schema': 'gambit_worker_pool_proposal_v1', 'id': seal_id,
                        'claim': dict(claim), 'files': sealed, 'metadata': metadata or {},
                        'expected_checkpoint': expected_checkpoint}
            if atomic_tree:
                proposal['tree'] = {**atomic_tree, 'sealed_path': str(directory/'tree')}
            proposal['sha256'] = identity(proposal)
            return proposal, task
        except BaseException:
            # Failed private staging is intentionally retained for inspection.
            raise

    def _sealed_member_path(self, proposal, member):
        path = Path(member['sealed_path'])
        if not path.exists() and 'tree' in proposal:
            tree = proposal['tree']
            source = Path(tree['sealed_path'])
            relative = path.relative_to(source)
            path = _contained(self.destinations[tree['area']],
                              str(PurePosixPath(tree['destination'])/relative.as_posix()))
        return path

    def _sealed_unchanged(self, proposal, *, full=False):
        content = {key: value for key, value in proposal.items() if key != 'sha256'}
        if identity(content) != proposal['sha256']:
            raise PoolConflict('Sealed proposal metadata changed')
        for member in proposal['files']:
            original = Path(member['sealed_path'])
            path = self._sealed_member_path(proposal, member)
            if not original.is_relative_to(self.staging) or witness(path) != member['witness']:
                raise PoolConflict('Sealed proposal bytes changed')
            if full and hash_file(path) != (member['sha256'], member['bytes']):
                raise PoolConflict('Sealed proposal checksum changed')

    def _prepare_install(self, proposal, *, recovery=False):
        """Hash/copy outside the serial fence; only link/rename remains inside."""
        prepared = {'members': [], 'conflict': None}
        saved=proposal.get('installation')
        if recovery and (type(saved) is not dict or len(saved.get('members',[]))!=len(proposal['files'])):
            raise PoolConflict('Accepted publication lacks its exact installation candidate journal')
        tree_destination = None
        if 'tree' in proposal:
            tree = proposal['tree']
            tree_destination = _contained(self.destinations[tree['area']], tree['destination'])
        for number,member in enumerate(proposal['files']):
            destination = _contained(self.destinations[member['area']], member['destination'])
            journal=saved['members'][number] if recovery else None
            if journal is not None and journal['destination']!=str(destination):
                raise PoolConflict('Installation journal destination differs from accepted bytes')
            item = {'destination': str(destination), 'existing': None, 'candidate': None}
            if destination.exists():
                before = witness(destination)
                content = hash_file(destination)
                if witness(destination) != before:
                    # A concurrent publisher may retire its temporary hardlink,
                    # changing only the final inode ctime while we hash it. An
                    # unstable proof is not evidence of different bytes. Require
                    # a fresh stable hash under the native publication guard.
                    item['needs_revalidation'] = True
                elif content != (member['sha256'], member['bytes']):
                    prepared['conflict'] = 'Conflicting bytes under immutable scientific identity'
                item['existing'] = before
            elif 'tree' not in proposal and recovery:
                candidate=self._candidate_path(proposal,member,journal)
                if candidate is None or not candidate.exists() or witness(candidate)!=journal['candidate_witness'] or hash_file(candidate)!=(member['sha256'],member['bytes']):
                    raise PoolConflict('Original accepted installation candidate is missing or changed; no replacement was made')
                item['candidate']=str(candidate);item['candidate_witness']=witness(candidate)
            elif 'tree' not in proposal:
                fd, temporary = tempfile.mkstemp(prefix='.pool-install-', dir=self.staging/proposal['id'])
                try:
                    with os.fdopen(fd, 'wb') as out, Path(member['sealed_path']).open('rb') as incoming:
                        for block in iter(lambda: incoming.read(CHUNK_BYTES), b''):
                            out.write(block)
                        out.flush()
                        os.fchmod(out.fileno(), member['mode'])
                        os.fsync(out.fileno())
                    item['candidate'] = temporary
                    item['candidate_witness'] = witness(temporary)
                except BaseException:
                    # Preserve bounded unpublished bytes for diagnosis.
                    raise
            elif tree_destination.exists():
                prepared['conflict'] = 'Incomplete/conflicting immutable tree already exists'
            prepared['members'].append(item)
        if not recovery and any(item['candidate'] for item in prepared['members']):
            _fsync_directory(self.staging/proposal['id'])
        return prepared

    def _refresh_installation(self, proposal, prepared, *, recovery=False):
        """Adopt an equal immutable file installed during parallel validation.

        Caller holds the native publication guard, before the registry fence.
        Only a changed destination proof needs another bounded content hash.
        Atomic shared-input trees retain their single-claim publication rules.
        """
        if 'tree' in proposal:return
        for index,(member,item) in enumerate(zip(proposal['files'],prepared['members'])):
            path=_contained(self.destinations[member['area']],member['destination'])
            before=witness(path) if path.exists() else None
            if recovery and before is not None:
                saved=proposal['installation']['members'][index]
                if (saved['existing'] is not None and before!=saved['existing']
                        or saved['existing'] is None and saved.get('candidate') is not None
                        and before[:2]!=saved['candidate_witness'][:2]):
                    raise PoolConflict('Accepted installation no longer matches its original final proof or candidate inode; review required')
            if before==item['existing'] and not item.get('needs_revalidation'):continue
            if before is None:
                raise PoolConflict('An existing immutable publication disappeared during validation')
            content=hash_file(path)
            if witness(path)!=before:
                raise PoolConflict('Destination changed while revalidating immutable publication')
            if content!=(member['sha256'],member['bytes']):
                prepared['conflict']='Conflicting bytes under immutable scientific identity'
            # Keep the exact unused private candidate and its original witness
            # in the durable journal. Only committed retirement may remove it.
            item['existing']=before
            item.pop('needs_revalidation',None)

    def _candidate_path(self,proposal,member,item):
        """Only the exact journalled candidate inside its owning private seal."""
        candidate=item.get('candidate')
        if candidate is None:return None
        seal=_contained(self.staging,proposal['id'])
        path=Path(candidate)
        if (not path.is_absolute() or path.parent!=seal
                or not re.fullmatch(r'\.pool-install-[A-Za-z0-9_-]+',path.name)
                or _contained(self.staging,path.relative_to(self.staging).as_posix())!=path):
            raise PoolConflict('Installation candidate escaped its owning private seal')
        return path

    def _retire_committed(self,intent_id):
        """Retire only a durably acknowledged proposal, never final artifacts.

        Caller retains its native publication guard across this operation. In
        particular removing a candidate hardlink changes the final inode ctime,
        so Feature readers cannot observe the temporary two-link state.
        """
        with self.registry._read() as db:
            intent=_decode(db.execute('SELECT * FROM commit_intents WHERE id=?',(intent_id,)).fetchone())
        if not intent or intent['state']!='committed' or intent['operation']!='publish_files':
            raise PoolConflict('Only a durably committed file proposal can retire staging')
        proposal=intent['proposal']
        if identity({k:v for k,v in proposal.items() if k!='sha256'})!=proposal['sha256']:
            raise PoolConflict('Committed proposal metadata changed before retirement')
        installation=proposal.get('installation')
        if type(installation) is not dict or len(installation.get('members',[]))!=len(proposal['files']):
            raise PoolConflict('Committed proposal has no exact installation retirement journal')
        if not re.fullmatch(r'SEALED_[a-f0-9]{32}',proposal['id']):raise PoolConflict('Invalid committed seal identity')
        seal=_contained(self.staging,proposal['id'])
        candidates=[];sealed=[]
        for member,item in zip(proposal['files'],installation['members']):
            destination=_contained(self.destinations[member['area']],member['destination'])
            if item['destination']!=str(destination):raise PoolConflict('Retirement destination differs from its original journal')
            path=self._candidate_path(proposal,member,item)
            if path is not None and (path.exists() or path.is_symlink()):
                current=witness(path);expected=item['candidate_witness'];info=path.lstat()
                if item['existing'] is not None:
                    # Another producer installed identical immutable bytes before
                    # our fence. This candidate was never linked into authority;
                    # its full original witness and the adopted final proof stay
                    # exact, including ctime, through committed retirement.
                    unchanged=(current==expected and destination.exists()
                        and witness(destination)==item['existing'])
                else:
                    # link(2) necessarily changes ctime. Retain stable inode/
                    # size/mtime plus the accepted final hardlink alias.
                    unchanged=(current[:4]==expected[:4] and destination.exists()
                        and witness(destination)[:2]==current[:2])
                if (not unchanged or info.st_uid!=os.geteuid()
                        or stat.S_IMODE(info.st_mode)!=member['mode']
                        or hash_file(path)!=(member['sha256'],member['bytes'])):
                    raise PoolConflict('Committed installation candidate changed; retained for review')
                candidates.append((path,current))
            original=Path(member['sealed_path'])
            if (not original.is_absolute() or not original.is_relative_to(seal)
                    or _contained(self.staging,original.relative_to(self.staging).as_posix())!=original):
                raise PoolConflict('Retirement member escaped its original private seal')
            # NEVER use _sealed_member_path here: an atomic tree may now live in
            # final immutable storage. Its original private path is just absent.
            if original.exists() or original.is_symlink():
                if witness(original)!=member['witness']:raise PoolConflict('Committed private seal changed; retained for review')
                sealed.append((original,member['witness']))
        for path,signature in candidates:
            if witness(path)!=signature:raise PoolConflict('Installation candidate changed during retirement')
            path.unlink();_fsync_directory(path.parent)
            self.crash_hook('installation_candidate_retired',str(path))
        for path,signature in sealed:
            if witness(path)!=signature:raise PoolConflict('Private seal changed during retirement')
            path.unlink();_fsync_directory(path.parent)
            self.crash_hook('sealed_member_retired',str(path))
        if seal.exists():
            if seal.is_symlink() or not seal.is_dir():raise PoolConflict('Committed seal directory changed')
            # Remove only empty, ordinary directories. Unknown files are never
            # erased merely because the surrounding proposal was committed.
            directories=[path for path in seal.rglob('*') if path.is_dir() and not path.is_symlink()]
            for path in sorted(directories,key=lambda p:len(p.parts),reverse=True):path.rmdir()
            seal.rmdir();_fsync_directory(self.staging)
        self.crash_hook('staging_retired',intent_id)

    @staticmethod
    def _ack_result(intent):
        return {'intent_id':intent['id'],'acknowledgement':intent['acknowledgement'],
                'installed':[{'area':m['area'],'path':m['destination'],'sha256':m['sha256'],'bytes':m['bytes']}
                             for m in intent['proposal']['files']]}

    def _installation_unchanged(self, prepared):
        for item in prepared['members']:
            path = Path(item['destination'])
            if item.get('needs_revalidation') or (witness(path) if path.exists() else None) != item['existing']:
                raise PoolConflict('Destination changed during publication validation; retry required')
            if item['candidate'] and witness(item['candidate']) != item['candidate_witness']:
                raise PoolConflict('Broker installation candidate changed')

    def _install(self, proposal, prepared):
        if prepared['conflict']:
            raise PoolConflict(prepared['conflict'])
        if 'tree' in proposal:
            tree = proposal['tree']
            destination = _contained(self.destinations[tree['area']], tree['destination'])
            source = Path(tree['sealed_path'])
            _ensure_directories(self.destinations[tree['area']],destination.parent)
            if not destination.exists():
                # The parent is broker-only writable; no worker can race this
                # no-clobber check. The registry fence excludes other brokers.
                _fsync_directory(source)
                os.rename(source, destination)
                os.chmod(destination, 0o550)
                _fsync_directory(destination.parent)
            return [{'area': m['area'], 'path': m['destination'], 'sha256': m['sha256'],
                     'bytes': m['bytes']} for m in proposal['files']]
        installed = []
        for member, item in zip(proposal['files'], prepared['members']):
            destination = _contained(self.destinations[member['area']], member['destination'])
            _ensure_directories(self.destinations[member['area']],destination.parent)
            # Re-check after mkdir so no parent substitution is accepted.
            destination = _contained(self.destinations[member['area']], member['destination'])
            source = Path(item['candidate']) if item['candidate'] else None
            if source and source.stat().st_dev != destination.parent.stat().st_dev:
                raise PoolConflict('Atomic publication crosses filesystems')
            if not destination.exists():
                try:
                    os.link(source, destination, follow_symlinks=False)
                except FileExistsError as exc:
                    raise PoolConflict('Destination raced a legacy publication; revalidate') from exc
                _fsync_directory(destination.parent)
            installed.append({'area': member['area'], 'path': member['destination'],
                              'sha256': member['sha256'], 'bytes': member['bytes']})
            self.crash_hook('file_installed', member['destination'])
        return installed

    def publish(self, claim, files, *, expected_checkpoint=None, metadata=None,
                validate, acknowledge, publication_guard=None, atomic_tree=None, reseal=None,
                fenced_validate=None):
        metadata=json.loads(canonical(metadata or {}))
        delivery=[{'area':v.get('area','research'),'destination':v['destination'],'sha256':v['sha256'],
                   'bytes':v['bytes'],'mode':v.get('mode',0o600)} for v in files]
        intent_id='COMMIT_'+identity([claim['task_id'],claim['token'],'publish_files',expected_checkpoint,delivery,metadata,atomic_tree])
        with self.registry.guard() as guard:
            guard.verify(claim)
            previous=_decode(guard.connection.execute('SELECT * FROM commit_intents WHERE id=?',(intent_id,)).fetchone())
            if previous and previous['state']!='committed':raise PoolConflict('Publication requires crash reconciliation')
        if previous:
            with publication_guard() if publication_guard else nullcontext():self._retire_committed(intent_id)
            return self._ack_result(previous)
        proposal,task=self.seal(claim,files,expected_checkpoint=expected_checkpoint,metadata=metadata,atomic_tree=atomic_tree)
        if reseal:
            reseal(proposal,task)
            for member in proposal['files']:
                path=Path(member['sealed_path']);member['sha256'],member['bytes']=hash_file(path);member['witness']=witness(path)
            proposal['sha256']=identity({k:v for k,v in proposal.items() if k!='sha256'})
        validated=validate(proposal,task)
        self._sealed_unchanged(proposal,full=True)
        prepared=self._prepare_install(proposal)
        with publication_guard() if publication_guard else nullcontext():
            self._refresh_installation(proposal,prepared)
            proposal['installation']=prepared
            proposal['validated']=validated
            proposal['sha256']=identity({k:v for k,v in proposal.items() if k!='sha256'})
            with self.registry.guard() as guard:
                task=guard.verify(claim)
                previous=_decode(guard.connection.execute('SELECT * FROM commit_intents WHERE id=?',(intent_id,)).fetchone())
                if previous:
                    if previous['state']!='committed':raise PoolConflict('Publication requires crash reconciliation')
                    result=self._ack_result(previous)
                else:
                    guard.verify(claim,expected_checkpoint)
                    self._sealed_unchanged(proposal);self._installation_unchanged(prepared)
                    if fenced_validate:fenced_validate(proposal,task)
                    db,now=guard.connection,self.registry.clock()
                    if db.execute("SELECT 1 FROM commit_intents WHERE task_id=? AND state NOT IN ('committed','aborted') LIMIT 1",(claim['task_id'],)).fetchone():
                        raise PoolConflict('Earlier durable commit requires reconciliation')
                    db.execute('INSERT INTO commit_intents VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                        (intent_id,claim['task_id'],claim['token'],claim['epoch'],'publish_files',canonical(proposal),
                         canonical(expected_checkpoint),'accepted',None,None,now,now))
                    guard.durable();self.crash_hook('intent_durable',intent_id)
                    try:
                        installed=self._install(proposal,prepared);self.crash_hook('files_installed',intent_id)
                        ack=acknowledge(proposal,task,installed);self.crash_hook('acknowledgement_written',intent_id)
                        self._close(guard,intent_id,claim['task_id'],ack)
                        result={'intent_id':intent_id,'installed':installed,'acknowledgement':ack}
                    except Exception as exc:
                        db.execute("UPDATE commit_intents SET state='blocked',error=?,updated=? WHERE id=?",
                            (type(exc).__name__+': '+str(exc),self.registry.clock(),intent_id));guard.durable();raise
            # The registry transaction has COMMITTED before any recovery bytes
            # are removed, while the native writer guard still excludes readers.
            self.crash_hook('commit_durable',intent_id)
            self._retire_committed(intent_id)
            return result

    def _close(self, guard, intent_id, task_id, ack):
        now = self.registry.clock()
        guard.connection.execute("UPDATE commit_intents SET state='committed',acknowledgement=?,error=NULL,updated=? WHERE id=?",
                                 (canonical(ack), now, intent_id))
        if isinstance(ack, dict) and 'checkpoint' in ack:
            guard.checkpoint(task_id, ack['checkpoint'])
        guard.event('commit_acknowledged', task_id, {'intent_id': intent_id, 'acknowledgement': ack})

    def execute(self, claim, operation, payload, *, callback, expected_checkpoint=None, validate=None,
                publication_guard=None):
        """Short native mutation. Callback MUST be idempotent by intent_id.

        Sample exposure/event append uses native idempotency, not worker messages
        as success. Recovery supplies the identical frozen payload and intent ID.
        """
        if operation not in MUTATIONS - {'publish_files'}:
            raise PoolError('Unapproved broker mutation')
        payload = json.loads(canonical(payload))  # discard caller-owned mutable aliases
        proposal = {'payload': payload, 'claim': dict(claim)}
        intent_id = mutation_id(claim, operation, payload, expected_checkpoint)
        with self.registry.guard() as guard:
            task = guard.verify(claim)
            previous = _decode(guard.connection.execute('SELECT * FROM commit_intents WHERE id=?', (intent_id,)).fetchone())
            if previous:
                if previous['state'] == 'committed':
                    return previous['acknowledgement']
                raise PoolConflict('Mutation requires crash reconciliation')
        if validate:
            validate(operation, payload, task)
        with publication_guard() if publication_guard else nullcontext():
            return self._execute_mutation(claim, operation, payload, callback,
                                          expected_checkpoint, proposal, intent_id)

    def _execute_mutation(self, claim, operation, payload, callback, expected_checkpoint,
                          proposal, intent_id):
        with self.registry.guard() as guard:
            task = guard.verify(claim)
            db = guard.connection
            previous = _decode(db.execute('SELECT * FROM commit_intents WHERE id=?', (intent_id,)).fetchone())
            if previous:
                if previous['state'] == 'committed':
                    return previous['acknowledgement']
                raise PoolConflict('Mutation requires crash reconciliation')
            guard.verify(claim, expected_checkpoint)
            if db.execute("SELECT 1 FROM commit_intents WHERE task_id=? AND state NOT IN ('committed','aborted')", (claim['task_id'],)).fetchone():
                raise PoolConflict('Earlier durable commit requires reconciliation')
            now = self.registry.clock()
            db.execute('INSERT INTO commit_intents VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                       (intent_id, claim['task_id'], claim['token'], claim['epoch'], operation,
                        canonical(proposal), canonical(expected_checkpoint), 'accepted', None, None, now, now))
            guard.durable()
            self.crash_hook('intent_durable', intent_id)
            try:
                ack = callback(operation, payload, task, intent_id)
                self.crash_hook('acknowledgement_written', intent_id)
                self._close(guard, intent_id, claim['task_id'], ack)
                return ack
            except Exception as exc:
                db.execute("UPDATE commit_intents SET state='blocked',error=?,updated=? WHERE id=?",
                           (type(exc).__name__+': '+str(exc), self.registry.clock(), intent_id))
                guard.durable()
                raise

    def reconcile(self, *, validate, acknowledge, mutate=None, publication_guard=None,
                  validate_mutation=None, fenced_validate=None, retirement_guard=None):
        """Finish already accepted outputs before any reassignment/new claims.

        Valid intents survive a coordinator restart. They are not new permission
        for science: replay installs only the previously sealed immutable bytes.
        Invalid/conflicting outputs remain blocked with the error visible.
        """
        results = []
        with self.registry.guard() as guard:
            self.registry._coordinator(guard.connection)
            intents = [_decode(r) for r in guard.connection.execute(
                "SELECT * FROM commit_intents WHERE state NOT IN ('committed','aborted') ORDER BY created,id")]
        for intent in intents:
            proposal = intent['proposal']
            task = self.registry.task(intent['task_id'])
            try:
                if intent['operation'] == 'publish_files':
                    self._sealed_unchanged(proposal, full=True)
                    if validate(proposal, task) != proposal['validated']:
                        raise PoolConflict('Native validation changed during recovery')
                    prepared = self._prepare_install(proposal,recovery=True)
                elif validate_mutation is not None:
                    mutation_proof = validate_mutation(intent['operation'], proposal['payload'], task, intent['id'])
                with publication_guard() if publication_guard else nullcontext():
                    if intent['operation'] == 'publish_files':
                        self._refresh_installation(proposal,prepared,recovery=True)
                    with self.registry.guard() as guard:
                        self.registry._coordinator(guard.connection)
                        current = _decode(guard.connection.execute('SELECT * FROM commit_intents WHERE id=?', (intent['id'],)).fetchone())
                        if current['state'] == 'committed':
                            continue
                        if intent['operation'] == 'publish_files':
                            self._sealed_unchanged(proposal)
                            self._installation_unchanged(prepared)
                            if fenced_validate:
                                fenced_validate(proposal, task)
                            installed = self._install(proposal, prepared)
                            ack = acknowledge(proposal, task, installed)
                        else:
                            if mutate is None:
                                raise PoolConflict('No native mutation recovery adapter')
                            ack = (mutate(intent['operation'], proposal['payload'], task, intent['id'], mutation_proof)
                                   if validate_mutation is not None else
                                   mutate(intent['operation'], proposal['payload'], task, intent['id']))
                        self._close(guard, intent['id'], intent['task_id'], ack)
                    if intent['operation']=='publish_files':
                        self.crash_hook('commit_durable',intent['id'])
                        self._retire_committed(intent['id'])
                results.append({'intent_id': intent['id'], 'state': 'committed'})
            except Exception as exc:
                with self.registry.guard() as guard:
                    guard.connection.execute("UPDATE commit_intents SET state='blocked',error=?,updated=? WHERE id=? AND state!='committed'",
                                             (type(exc).__name__+': '+str(exc), self.registry.clock(), intent['id']))
                results.append({'intent_id': intent['id'], 'state': 'blocked', 'error': str(exc)})
        # A process can die after registry COMMIT but before retirement/reply.
        # Inspect only remaining private seal directories in bounded batches;
        # never materialize years of committed scientific proposals in memory.
        batch=[]
        def retire_batch(paths):
            states=self.registry.sealed_states([path.name for path in paths])
            for path in paths:
                state=states.get(path.name)
                if not state or state['state']!='committed':continue
                with self.registry._read() as db:
                    intent=_decode(db.execute('SELECT * FROM commit_intents WHERE id=?',(state['intent_id'],)).fetchone())
                task=self.registry.task(intent['task_id'])
                try:
                    context=(retirement_guard(intent['proposal'],task) if retirement_guard else
                             publication_guard() if publication_guard else nullcontext())
                    with context:self._retire_committed(intent['id'])
                except Exception as exc:
                    results.append({'intent_id':intent['id'],'state':'retirement_blocked','error':str(exc)})
        for path in self.staging.iterdir():
            if re.fullmatch(r'SEALED_[a-f0-9]{32}',path.name):batch.append(path)
            if len(batch)==256:retire_batch(batch);batch.clear()
        if batch:retire_batch(batch)
        return results


def _read_exact(stream, size):
    data = bytearray()
    while len(data) < size:
        block = stream.recv(size-len(data))
        if not block:
            raise PoolError('Truncated worker RPC frame')
        data.extend(block)
    return bytes(data)


def _receive(stream):
    size = struct.unpack('!I', _read_exact(stream, 4))[0]
    if size > MAX_FRAME_BYTES:
        raise PoolError('Worker RPC frame exceeds control metadata budget')
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise PoolError('Duplicate worker RPC key')
            value[key] = item
        return value
    return json.loads(_read_exact(stream, size), object_pairs_hook=pairs,
                      parse_constant=lambda value: (_ for _ in ()).throw(PoolError('Nonfinite worker RPC value')))


def _send(stream, value):
    data = canonical(value).encode()
    if len(data) > MAX_FRAME_BYTES:
        raise PoolError('Worker RPC response exceeds control metadata budget')
    stream.sendall(struct.pack('!I', len(data))+data)


class RPCServer:
    """Local transport; handler is coordinator-owned and scope-validates every op.

    Linux SO_PEERCRED binds UID/PID to the coordinator's registered worker. A
    caller-supplied role or session string alone never grants access.
    """
    def __init__(self, path, *, allowed_uids, handler, peer_validator, timeout=60):
        self.path, self.allowed_uids = Path(path), frozenset(allowed_uids)
        self.handler, self.peer_validator, self.timeout = handler, peer_validator, timeout
        self.socket = None

    def open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            raise PoolConflict('Existing broker socket requires ownership reconciliation')
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.bind(str(self.path))
        os.chmod(self.path, 0o660)
        self.socket.listen(64)
        self.socket.settimeout(0.2)
        return self

    def serve_one(self):
        try:
            connection, _ = self.socket.accept()
        except socket.timeout:
            return False
        self._handle(connection)
        return True

    def _handle(self, connection):
        with connection:
            connection.settimeout(self.timeout)
            try:
                if not hasattr(socket, 'SO_PEERCRED'):
                    raise PoolError('Qualified Linux peer credentials required')
                pid, uid, gid = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
                if uid not in self.allowed_uids:
                    raise PoolError('Worker peer UID denied')
                request = _receive(connection)
                if not isinstance(request, dict) or request.get('op') not in READS | MUTATIONS | {'renew', 'release'}:
                    raise PoolError('Unapproved worker RPC operation')
                claim = request.get('claim')
                if not isinstance(claim, dict) or not self.peer_validator(pid, uid, gid, claim):
                    raise StaleClaim('Worker process/session identity denied')
                result = self.handler(request['op'], request.get('payload', {}), claim)
                _send(connection, {'ok': True, 'result': result})
            except Exception as exc:
                _send(connection, {'ok': False, 'type': type(exc).__name__, 'error': str(exc)})

    def serve(self, stop):
        # Long native validation/copy must not block unrelated worker heartbeats.
        # The accept loop submits a bounded number of concurrent control requests.
        import threading
        slots = threading.BoundedSemaphore(32)
        with ThreadPoolExecutor(max_workers=32, thread_name_prefix='pool-broker') as executor:
            def handle(connection):
                try: self._handle(connection)
                finally: slots.release()
            while not stop.is_set():
                if not slots.acquire(timeout=.2):
                    continue
                try:
                    connection, _ = self.socket.accept()
                except socket.timeout:
                    slots.release()
                    continue
                except BaseException:
                    slots.release()
                    raise
                executor.submit(handle, connection)

    def close(self):
        if self.socket is not None:
            self.socket.close()
            self.socket = None
            self.path.unlink(missing_ok=True)


class RPCClient:
    def __init__(self, path, claim, *, timeout=120):
        self.path, self.claim, self.timeout = str(path), claim, timeout

    def call(self, operation, payload=None):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(self.timeout)
            stream.connect(self.path)
            _send(stream, {'op': operation, 'claim': self.claim, 'payload': payload or {}})
            response = _receive(stream)
        if not response.get('ok'):
            error = {'StaleClaim': StaleClaim, 'PoolConflict': PoolConflict}.get(response.get('type'), PoolError)
            if response.get('type') == 'AuthorityChanged':
                from services.worker_pool_authority import AuthorityChanged
                error = AuthorityChanged
            raise error(response.get('error', 'Worker RPC failed'))
        return response['result']
