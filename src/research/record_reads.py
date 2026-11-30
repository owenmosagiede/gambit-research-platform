"""Positive immutable ResearchStore reuse for one trusted verification operation.

This scope never activates generic input/event caches. Values die at scope exit;
only a precise read proof survives until the caller's existing acceptance fence.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
import json
import fcntl
import os
import stat
import sys
from threading import get_ident
from pathlib import Path

from data.verified_inputs import _signature, _WitnessPaths
from research.contracts import ResearchError

_CURRENT = ContextVar('immutable_research_record_reads', default=None)


def _size(value):
    if isinstance(value, dict):
        return sys.getsizeof(value)+sum(_size(k)+_size(v) for k,v in value.items())
    if isinstance(value, (tuple,list)):
        return sys.getsizeof(value)+sum(_size(v) for v in value)
    return sys.getsizeof(value)


class ChangedRecord(ResearchError):
    pass


@dataclass
class ReadProof:
    files: dict = field(default_factory=dict)
    ancestors: dict = field(default_factory=dict)
    max_bytes: int = field(default=8*1024*1024, compare=False)
    max_paths: int = field(default=65536, compare=False)
    retained_bytes: int = field(default=0, compare=False)

    def recheck(self):
        try:
            valid = (all(_signature(path) == value for path, value in self.files.items())
                     and all(_WitnessPaths.ancestor_identity(Path(path)) == value
                             for path, value in self.ancestors.items()))
        except OSError:
            valid = False
        if not valid:
            raise ChangedRecord('Immutable research authority changed during verification')

    def merge(self, other):
        for target, source in ((self.files, other.files), (self.ancestors, other.ancestors)):
            for path, value in source.items():
                if path in target and target[path] != value:
                    raise ChangedRecord('Immutable research authority changed during verification')
                if path not in target:
                    size=_size(path)+_size(value)+128
                    if (self.retained_bytes+size > self.max_bytes
                            or len(self.files)+len(self.ancestors) >= self.max_paths):
                        raise ResearchError('Immutable research verification read-proof budget exceeded')
                    target[path]=value;self.retained_bytes+=size


class RecordReads:
    def __init__(self, root, *, max_bytes=32*1024*1024, max_entries=1024,
                 max_entry_paths=4096, max_proof_paths=65536, max_proof_bytes=8*1024*1024):
        self.root = Path(root).resolve()
        self.owner_thread = get_ident()
        self.active = True
        self.max_bytes, self.max_entries = max_bytes, max_entries
        self.max_entry_paths, self.max_proof_paths = max_entry_paths, max_proof_paths
        self.values, self.bytes = {}, 0
        self.proof = ReadProof(max_bytes=max_proof_bytes,max_paths=max_proof_paths)
        self._loads = []

    def observe(self, path):
        path = Path(path).absolute()
        if str(path) not in self.proof.files and path.stat().st_nlink > 1:
            self._settle_publication()
        proof = ReadProof({str(path): _signature(path)},
            {str(p): _WitnessPaths.ancestor_identity(p) for p in path.parents})
        self.proof.merge(proof)
        for local in self._loads: local.merge(proof)

    def _settle_publication(self):
        """Wait for a publisher's final hardlink retirement, before first proof.

        All operation scopes run outside writer/registry guards. This shared
        barrier is never used for hits, retained-proof checks, or acceptance.
        Normal single-link immutable files do not acquire a lock.
        """
        lock=self.root/'storage/catalog/operations/research-writer.lock'
        if lock.resolve()!=lock or any(p.is_symlink() for p in (lock,*lock.parents)):
            raise ResearchError('Unsafe immutable publication settlement lock')
        fd=os.open(lock,os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or (info.st_dev,info.st_ino)!=(lock.stat().st_dev,lock.stat().st_ino):
                raise ResearchError('Unsafe immutable publication settlement lock')
            fcntl.flock(fd,fcntl.LOCK_SH)
            try:
                after=lock.stat(follow_symlinks=False)
                if (info.st_dev,info.st_ino,info.st_mode)!=(after.st_dev,after.st_ino,after.st_mode):
                    raise ResearchError('Immutable publication settlement lock changed')
            finally:fcntl.flock(fd,fcntl.LOCK_UN)
        finally:os.close(fd)

    def read(self, key, loader, reference):
        entry = self.values.get(key)
        if entry is not None:
            data, binding, proof = entry
            proof.recheck()
            # Hits remain visible to any independently enclosing input/UI proof.
            from data.catalog_reads import reading
            for path in proof.files:
                with reading(Path(path)): pass
            for local in self._loads: local.merge(proof)
            return json.loads(data), deepcopy(binding)
        proof = ReadProof(); self._loads.append(proof)
        try:
            value = loader()
            proof.recheck()
            binding = reference(value)
            # Ordinary JSON preserves the exact returned numeric/container types;
            # scientific canonicalization is exclusively the native verifier's job.
            data = json.dumps(value, ensure_ascii=True, allow_nan=False,
                              separators=(',', ':')).encode('utf-8')
            size = _size(data)+_size(binding)+_size(key)+proof.retained_bytes+256
            if (len(self.values) < self.max_entries and self.bytes+size <= self.max_bytes
                    and len(proof.files)+len(proof.ancestors) <= self.max_entry_paths):
                self.values[key] = (data, deepcopy(binding), proof); self.bytes += size
            return value, binding
        finally:
            self._loads.pop()


def current(root):
    value = _CURRENT.get()
    return value if (value is not None and value.active and value.owner_thread == get_ident()
                     and Path(root).resolve() == value.root) else None


@contextmanager
def reading(root, path):
    value = current(root)
    if value is None:
        yield
        return
    from data.catalog_reads import reading as outer_reading
    value.observe(path)
    with outer_reading(path):
        try: yield
        finally: value.observe(path)


@contextmanager
def operation(root, **limits):
    """Join this operation/root only; enter OUTSIDE writer/registry guards."""
    active = current(root)
    if active is not None:
        yield active
        return
    value = RecordReads(root, **limits); token = _CURRENT.set(value)
    try:
        yield value
        value.proof.recheck()
    finally:
        value.active = False; value.values.clear(); value.bytes = 0
        _CURRENT.reset(token)
