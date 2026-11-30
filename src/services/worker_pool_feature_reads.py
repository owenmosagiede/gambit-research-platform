"""Coherent native Feature reads without worker writes or broad execution locks.

Only the derived pack locator and its directory-generation witness are omitted
from a *persisted prepared Feature* dependency set. Every actual native read
still validates its complete read set under the publication reader lock. Exact
immutable pack catalogs, payloads, row references and sources remain dependencies.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import fcntl
import os
import stat

from data.shared_inputs import InvalidInput

_READS=ContextVar('worker_pool_feature_read_roots',default=())
LOCK='storage/temporary/feature-store-publication.lock'


def active(root):return str(Path(root).resolve()) in _READS.get()


@contextmanager
def read_guard(root):
    root=Path(root).resolve();name=str(root)
    if name in _READS.get():
        yield;return
    path=root/LOCK
    if path.resolve()!=path or any(p.is_symlink() for p in (path,*path.parents)):
        raise InvalidInput('Feature reader lock must be the existing canonical publication lock')
    try:fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC)
    except FileNotFoundError as exc:
        raise InvalidInput('Coordinator must prepare the Feature publication lock before worker reads') from exc
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):raise InvalidInput('Feature publication lock is not an ordinary file')
        fcntl.flock(fd,fcntl.LOCK_SH)
        current=path.lstat()
        if (current.st_dev,current.st_ino)!=(info.st_dev,info.st_ino):raise InvalidInput('Feature publication lock changed before read')
        token=_READS.set((*_READS.get(),name))
        try:yield
        finally:_READS.reset(token)
        current=path.lstat()
        if (current.st_dev,current.st_ino)!=(info.st_dev,info.st_ino):raise InvalidInput('Feature publication lock changed during read')
    finally:
        fcntl.flock(fd,fcntl.LOCK_UN);os.close(fd)


@contextmanager
def verified_read(root):
    """Keep original full read witnesses coherent through read acceptance."""
    from data.verified_inputs import _DEPENDENCIES,_unchanged,_remember,ChangedInput
    dependencies={}
    with read_guard(root):
        token=_DEPENDENCIES.set(dependencies)
        try:yield
        finally:_DEPENDENCIES.reset(token)
        if not _unchanged(dependencies):raise ChangedInput('Native Feature read changed before guarded acceptance')
        for path,signature in dependencies.items():_remember(path,signature)


@contextmanager
def prepared_capture(root):
    """Persist scientific inputs, never mutable coordinator locator maintenance.

    This is an outer publication capture, not a verification exemption. Nested
    native reads use ordinary complete captures and validate them before their
    immutable witnesses propagate here. Exactly two known operational paths are
    excluded; individual pack catalogs/payloads and missing lineage aliases stay.
    """
    from data.verified_inputs import _DEPENDENCIES,_remember
    root=Path(root).resolve()
    excluded={str(root/'storage/temporary/lineage-packs.sqlite3'),str(root/'storage/catalog/lineage_packs')}
    class ImmutableDependencies(dict):
        def __setitem__(self,path,value):
            if path not in excluded:super().__setitem__(path,value)
    dependencies=ImmutableDependencies();token=_DEPENDENCIES.set(dependencies)
    try:yield
    finally:_DEPENDENCIES.reset(token)
    for path,signature in dependencies.items():_remember(path,signature)
