"""Read-only pool drain checks for separately installed maintenance controllers.

Do not import application code into the privileged backup/release controller.
The application registry's versioned SQL contract is checked under its existing
commit/revocation fence after all standard service/executor/writer locks.
"""
from contextlib import contextmanager
import fcntl
import hashlib
import json
from pathlib import Path
import sqlite3
import stat

SCHEMA_SHA256 = 'e7f2defb006b237093a2434fa7b877622062bfd785c26960d7ddea785e20231b'
SCHEMA_LAYOUT_SHA256 = '3fc1b39b702ca5cb5c51cf915f7ceafed1c3b02e193ce6bd0b70ed68e5b5de78'


def validate_contract(db):
    if db.execute('PRAGMA user_version').fetchone()[0] != 1:
        raise RuntimeError('Unsupported worker-pool maintenance schema')
    rows = [tuple(row) for row in db.execute(
        'SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name')
        if not row[1].startswith('sqlite_')]
    layout = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':'),
                                      ensure_ascii=False).encode()).hexdigest()
    if layout != SCHEMA_LAYOUT_SHA256:
        raise RuntimeError('Worker-pool tables/indexes/constraints require reconciliation')
    binding = db.execute("SELECT value FROM metadata WHERE key='schema_sha256'").fetchone()
    if binding is None or json.loads(binding[0]) != SCHEMA_SHA256:
        raise RuntimeError('Worker-pool schema binding requires reconciliation')
    if db.execute('PRAGMA foreign_key_check').fetchone():
        raise RuntimeError('Worker-pool references require reconciliation')


def requires_pool_reader(root):
    """A read-only compatibility check; no registry initialization or migration."""
    root = Path(root).resolve()
    path = root / 'storage/catalog/operations/worker_pool.sqlite3'
    for parent in (path, *path.parents):
        if parent.is_relative_to(root) and parent.is_symlink():
            raise RuntimeError('Unsafe worker-pool registry path')
    if not path.exists():
        return False
    db = None
    try:
        db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
        db.execute('BEGIN')
        validate_contract(db)
        return bool(db.execute("SELECT 1 FROM tasks WHERE state NOT IN ('completed','cancelled') LIMIT 1").fetchone()
            or db.execute("SELECT 1 FROM commit_intents WHERE state NOT IN ('committed','aborted') LIMIT 1").fetchone())
    except sqlite3.Error as error:
        raise RuntimeError('Unreadable worker-pool compatibility state') from error
    finally:
        if db is not None:
            db.close()


@contextmanager
def quiescent(root):
    root = Path(root).resolve()
    path = root / 'storage/catalog/operations/worker_pool.sqlite3'
    for parent in (path, *path.parents):
        if parent.is_relative_to(root) and parent.is_symlink():
            raise RuntimeError('Unsafe worker-pool registry path')
    if not path.exists():
        yield {'worker_pool': 'not_installed'}
        return
    if not stat.S_ISREG(path.stat().st_mode):
        raise RuntimeError('Worker-pool registry is not an ordinary file')
    fence = path.with_suffix('.guard')
    if fence.is_symlink() or not fence.is_file():
        raise RuntimeError('Worker-pool commit fence is missing or unsafe')
    with fence.open('rb') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('Worker-pool publication has not drained') from error
        db = None
        try:
            db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            validate_contract(db)
            mode = db.execute("SELECT value FROM metadata WHERE key='mode'").fetchone()
            if mode is None or json.loads(mode[0]) not in ('paused', 'draining'):
                raise RuntimeError('Worker-pool claims are not paused or drained')
            if db.execute("SELECT 1 FROM claims WHERE state IN ('active','suspect') LIMIT 1").fetchone():
                raise RuntimeError('Worker-pool ownership requires reconciliation')
            if db.execute("SELECT 1 FROM commit_intents WHERE state NOT IN ('committed','aborted') LIMIT 1").fetchone():
                raise RuntimeError('Worker-pool commit intents require reconciliation')
            yield {'worker_pool': 'drained', 'schema_version': 1}
        except (sqlite3.Error, ValueError, TypeError) as error:
            raise RuntimeError('Unreadable worker-pool maintenance state') from error
        finally:
            if db is not None:
                db.close()
            fcntl.flock(handle, fcntl.LOCK_UN)
