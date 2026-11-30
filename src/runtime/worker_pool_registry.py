"""Durable, coordinator-owned local worker claims (operational, not science).

The flock spans SQLite commits as well as final file installation. Every mutation,
including revocation, uses it; BEGIN IMMEDIATE alone cannot fence a rename after
an intent has been durably committed. Restored/restarted registries start paused.
"""
from contextlib import contextmanager
from functools import lru_cache
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

SCHEMA_VERSION = 1
UNSET = object()
SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS workers(
 id TEXT PRIMARY KEY,session_id TEXT NOT NULL,epoch INTEGER NOT NULL,
 body TEXT NOT NULL,heartbeat REAL NOT NULL,state TEXT NOT NULL
 CHECK(state IN ('ready','busy','fenced')));
CREATE TABLE IF NOT EXISTS bundles(
 id TEXT PRIMARY KEY,descriptor TEXT NOT NULL,created REAL NOT NULL,
 consecutive INTEGER NOT NULL DEFAULT 0,preferred_since REAL);
CREATE TABLE IF NOT EXISTS memberships(
 bundle_id TEXT NOT NULL REFERENCES bundles(id),task_id TEXT NOT NULL REFERENCES tasks(id),
 body TEXT NOT NULL,PRIMARY KEY(bundle_id,task_id));
CREATE TABLE IF NOT EXISTS tasks(
 id TEXT PRIMARY KEY,canonical_key TEXT NOT NULL UNIQUE,kind TEXT NOT NULL CHECK(kind IN ('research','preparation')),
 request_id TEXT,phase TEXT,artifact_key TEXT,attempt_id TEXT NOT NULL,
 bundle_id TEXT REFERENCES bundles(id),body TEXT NOT NULL,state TEXT NOT NULL
 CHECK(state IN ('ready','waiting','running','suspect','completed','failed','cancelled','paused')),
 checkpoint TEXT NOT NULL,eligible_at REAL NOT NULL,created REAL NOT NULL,
 UNIQUE(request_id,phase),UNIQUE(artifact_key),
 CHECK((kind='research' AND request_id IS NOT NULL AND phase IN ('P1','P2') AND artifact_key IS NULL)
 OR(kind='preparation' AND artifact_key IS NOT NULL AND request_id IS NULL AND phase IS NULL)));
CREATE TABLE IF NOT EXISTS dependencies(
 task_id TEXT NOT NULL REFERENCES tasks(id),dependency_id TEXT NOT NULL REFERENCES tasks(id),
 PRIMARY KEY(task_id,dependency_id),CHECK(task_id!=dependency_id));
CREATE INDEX IF NOT EXISTS reverse_dependency_lookup ON dependencies(dependency_id,task_id);
CREATE INDEX IF NOT EXISTS ready_task_order ON tasks(state,eligible_at,created,id);
CREATE TABLE IF NOT EXISTS claims(
 task_id TEXT PRIMARY KEY REFERENCES tasks(id),token INTEGER NOT NULL UNIQUE CHECK(token>0),
 epoch INTEGER NOT NULL,worker_id TEXT NOT NULL REFERENCES workers(id),
 session_id TEXT NOT NULL,attempt_id TEXT NOT NULL,deadline REAL NOT NULL,
 heartbeat REAL NOT NULL,state TEXT NOT NULL CHECK(state IN ('active','suspect','fenced','released')),
 CHECK(deadline>=heartbeat));
CREATE UNIQUE INDEX IF NOT EXISTS one_active_task_per_worker ON claims(worker_id)
 WHERE state IN ('active','suspect');
CREATE TABLE IF NOT EXISTS commit_intents(
 id TEXT PRIMARY KEY,task_id TEXT NOT NULL REFERENCES tasks(id),token INTEGER NOT NULL,
 epoch INTEGER NOT NULL,operation TEXT NOT NULL,proposal TEXT NOT NULL,
 checkpoint TEXT NOT NULL,state TEXT NOT NULL CHECK(state IN ('accepted','committed','blocked','aborted')),acknowledgement TEXT,error TEXT,
 created REAL NOT NULL,updated REAL NOT NULL);
CREATE INDEX IF NOT EXISTS pending_intents ON commit_intents(state,task_id);
CREATE INDEX IF NOT EXISTS sealed_proposal_id ON commit_intents(json_extract(proposal,'$.id'))
 WHERE operation='publish_files';
CREATE INDEX IF NOT EXISTS reusable_chunk_lookup ON tasks(
 json_extract(body,'$.descriptor.inputs.base'),
 json_extract(body,'$.descriptor.implementation.fingerprint'),
 substr(json_extract(body,'$.descriptor.inputs.anchors[0]'),1,4),id)
 WHERE kind='preparation' AND state='completed'
 AND json_extract(body,'$.descriptor.kind')='phase_return_chunk_v2';
CREATE TABLE IF NOT EXISTS events(
 sequence INTEGER PRIMARY KEY AUTOINCREMENT,kind TEXT NOT NULL,task_id TEXT,
 body TEXT NOT NULL,created REAL NOT NULL);
"""
SCHEMA_SHA256 = hashlib.sha256(SCHEMA.encode()).hexdigest()


def _schema_rows(db):
    return [tuple(row) for row in db.execute(
        'SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name')]


@lru_cache(maxsize=1)
def schema_descriptor():
    db = sqlite3.connect(':memory:')
    try:
        db.executescript(SCHEMA)
        return {'schema': 'gambit_worker_pool_registry_v1', 'version': SCHEMA_VERSION,
                'sql_sha256': SCHEMA_SHA256, 'objects': _schema_rows(db)}
    finally:
        db.close()


def validate_schema(db):
    if _schema_rows(db) != schema_descriptor()['objects']:
        raise PoolConflict('Worker pool tables/indexes/constraints differ; reconciliation required')


SCHEMA_LAYOUT_SHA256 = hashlib.sha256(json.dumps(
    [row for row in schema_descriptor()['objects'] if not row[1].startswith('sqlite_')],
    sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


class PoolError(RuntimeError):
    pass


class StaleClaim(PoolError):
    pass


class PoolConflict(PoolError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                      allow_nan=False)


def identity(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _decode(row):
    if row is None:
        return None
    value = dict(row)
    for key in ('body', 'descriptor', 'checkpoint', 'proposal', 'acknowledgement'):
        if key in value and value[key] is not None:
            value[key] = json.loads(value[key])
    return value


class Guard:
    """A short coordinator transaction retaining its OS fence across fsyncs."""
    def __init__(self, registry, connection):
        self.registry, self.connection = registry, connection

    def durable(self):
        self.connection.commit()
        self.connection.execute('BEGIN IMMEDIATE')

    def verify(self, claim, expected_checkpoint=UNSET, *, allow_expired=False):
        return self.registry._verify(self.connection, claim, expected_checkpoint,
                                     allow_expired=allow_expired)

    def event(self, kind, task_id, body):
        self.registry._event(self.connection, kind, task_id, body)

    def checkpoint(self, task_id, value):
        self.connection.execute('UPDATE tasks SET checkpoint=? WHERE id=?',
                                (canonical(value), task_id))


class Registry:
    """Only the trusted coordinator opens this writable database.

    ``clock`` is the coordinator's monotonic clock, never a worker timestamp.
    A new coordinator must call start_coordinator before serving requests.
    """
    def __init__(self, root, *, path=None, clock=time.monotonic, lease_seconds=60):
        self.root = Path(root).resolve()
        self.path = Path(path) if path else self.root / 'storage/catalog/operations/worker_pool.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.guard_path = self.path.with_suffix('.guard')
        self.clock, self.lease_seconds = clock, float(lease_seconds)
        if self.lease_seconds <= 0:
            raise ValueError('Positive lease required')
        self.epoch = None
        with self.guard() as guard:
            db = guard.connection
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, SCHEMA_VERSION):
                raise PoolConflict('Unsupported worker pool registry schema')
            if version == 0:
                if _schema_rows(db):
                    raise PoolConflict('Cannot adopt a nonempty unversioned pool registry')
                # executescript commits implicitly; the external fence remains held.
                db.executescript(SCHEMA)
                db.execute('PRAGMA user_version=1')
                for key, value in (('epoch', 0), ('next_token', 0), ('mode', 'paused'),
                                   ('schema_sha256', SCHEMA_SHA256)):
                    self._set(db, key, value)
            else:
                validate_schema(db)  # never silently recreate lost authority tables
                old_schema = db.execute("SELECT value FROM metadata WHERE key='schema_sha256'").fetchone()
                if not old_schema or json.loads(old_schema[0]) != SCHEMA_SHA256:
                    raise PoolConflict('Worker pool schema descriptor changed without migration')
                for key in ('epoch', 'next_token', 'mode'):
                    if db.execute('SELECT 1 FROM metadata WHERE key=?', (key,)).fetchone() is None:
                        raise PoolConflict('Missing worker pool authority metadata')
            db.execute('BEGIN IMMEDIATE') if not db.in_transaction else None

    def _connect(self):
        # SQLite derives sidecar modes from the database's mode.
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        except FileExistsError:
            if self.path.is_symlink():
                raise PoolConflict('Registry path is a symlink')
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=FULL')
            return db
        except BaseException:
            db.close()
            raise

    @contextmanager
    def guard(self):
        # Separate opens matter: flock locks must also serialize threads.
        fd = os.open(self.guard_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        db = None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            db = self._connect()
            db.execute('BEGIN IMMEDIATE')
            yield Guard(self, db)
            db.commit()
        except BaseException:
            if db is not None:
                db.rollback()
            raise
        finally:
            if db is not None:
                db.close()
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _meta(self, db, key):
        return json.loads(db.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()[0])

    def _set(self, db, key, value):
        db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)', (key, canonical(value)))

    def _token(self, db):
        value = self._meta(db, 'next_token') + 1
        self._set(db, 'next_token', value)
        return value

    def _event(self, db, kind, task_id, body):
        db.execute('INSERT INTO events(kind,task_id,body,created) VALUES (?,?,?,?)',
                   (kind, task_id, canonical(body), self.clock()))

    def start_coordinator(self, *, host_boot_id, session_id=None, process_identity=None):
        """Fence *all* old sessions, retaining intents for explicit reconciliation."""
        if not host_boot_id:
            raise ValueError('Host boot identity required')
        with self.guard() as guard:
            db = guard.connection
            self.epoch = self._meta(db, 'epoch') + 1
            self._set(db, 'epoch', self.epoch)
            self._set(db, 'coordinator', {'session_id': session_id or str(uuid.uuid4()),
                       'host_boot_id': host_boot_id, 'process_identity': process_identity})
            self._set(db, 'mode', 'paused')
            db.execute("UPDATE tasks SET state='suspect' WHERE id IN (SELECT task_id FROM claims WHERE state IN ('active','suspect'))")
            # Epoch already revokes publication. Keep uncertainty visible until
            # explicit process/release/authority reconciliation; a restart alone
            # is not a proof that every producer/consumer process has drained.
            db.execute("UPDATE claims SET state='suspect' WHERE state IN ('active','suspect')")
            db.execute("UPDATE workers SET state='fenced'")
            db.execute('UPDATE bundles SET consecutive=0,preferred_since=NULL')
            self._event(db, 'coordinator_started', None, {'epoch': self.epoch})
        return self.epoch

    def _coordinator(self, db):
        if self.epoch is None or self.epoch != self._meta(db, 'epoch'):
            raise StaleClaim('Coordinator session is fenced')

    def set_mode(self, mode):
        if mode not in ('running', 'paused', 'draining'):
            raise ValueError('Unknown pool mode')
        with self.guard() as guard:
            self._coordinator(guard.connection)
            if mode == 'running' and guard.connection.execute(
                    "SELECT 1 FROM commit_intents WHERE state NOT IN ('committed','aborted') LIMIT 1").fetchone():
                raise PoolConflict('Unreconciled commit intents')
            self._set(guard.connection, 'mode', mode)
            guard.event('mode', None, {'mode': mode})

    def register_worker(self, worker_id, session_id, *, implementation, host_boot_id,
                        process_identity, capacities=None):
        if not all((worker_id, session_id, host_boot_id, process_identity)):
            raise ValueError('Worker/session/host/process identity required')
        body = {'implementation': implementation, 'host_boot_id': host_boot_id,
                'process_identity': process_identity, 'capacities': capacities or {'heavy_tasks': 1}}
        with self.guard() as guard:
            db = guard.connection
            self._coordinator(db)
            old = db.execute('SELECT * FROM workers WHERE id=?', (worker_id,)).fetchone()
            if old and old['session_id'] != session_id and db.execute(
                    "SELECT 1 FROM claims WHERE worker_id=? AND state IN ('active','suspect')", (worker_id,)).fetchone():
                raise PoolConflict('Previous worker session must be revoked')
            db.execute('INSERT OR REPLACE INTO workers VALUES (?,?,?,?,?,?)',
                       (worker_id, session_id, self.epoch, canonical(body), self.clock(), 'ready'))
            guard.event('worker_registered', None, {'worker_id': worker_id, 'session_id': session_id,
                                                   'epoch': self.epoch, **body})

    def add_bundle(self, descriptor):
        bundle_id = 'BUNDLE_' + identity(descriptor)
        with self.guard() as guard:
            self._coordinator(guard.connection)
            guard.connection.execute('INSERT OR IGNORE INTO bundles(id,descriptor,created) VALUES (?,?,?)',
                                     (bundle_id, canonical(descriptor), self.clock()))
        return bundle_id

    def add_task(self, *, kind, attempt_id, request_id=None, phase=None, artifact_key=None,
                 bundle_id=None, body=None, dependencies=(), checkpoint=None, order_key=None):
        """Create a canonical task with durable FIFO order, never a clock delay.

        The v1 SQL columns ``eligible_at``/``created`` are operational ordering
        keys. An explicit positive integer order_key sets preference only; ready
        eligibility comes from state/dependencies. Factual submission/admission
        UTC timestamps belong in body and the referenced native job, not here.
        """
        if kind == 'research' and request_id and phase in ('P1', 'P2') and not artifact_key:
            key = canonical(['research', request_id, phase])
        elif kind == 'preparation' and artifact_key and not request_id and not phase:
            key = canonical(['preparation', artifact_key])
        else:
            raise ValueError('Task requires exact request/phase or artifact key')
        if not attempt_id:
            raise ValueError('Attempt identity required')
        if order_key is not None and (type(order_key) is not int or order_key < 0):
            raise ValueError('Queue order must be a nonnegative durable integer, not a clock deadline')
        task_id = 'TASK_' + identity(key)
        with self.guard() as guard:
            db = guard.connection
            self._coordinator(db)
            old = _decode(db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone())
            data = body or {}
            if old:
                if old['attempt_id'] != attempt_id or old['body'] != data:
                    raise PoolConflict('Canonical task already exists; explicit retry required')
                return task_id
            # Persistent queue age must not use a prior host's monotonic epoch.
            # The journal sequence is a durable ordering key, not wall time.
            order = db.execute('SELECT COALESCE(MAX(sequence),0)+1 FROM events').fetchone()[0]
            db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (task_id, key, kind, request_id, phase, artifact_key, attempt_id,
                        bundle_id, canonical(data), 'ready', canonical(checkpoint),
                        order if order_key is None else order_key, order))
            for dep in sorted(set(dependencies)):
                db.execute('INSERT INTO dependencies VALUES (?,?)', (task_id, dep))
            if bundle_id:
                db.execute('INSERT INTO memberships VALUES (?,?,?)',
                           (bundle_id, task_id, canonical({'request_id': request_id, 'phase': phase})))
            guard.event('task_created', task_id, {'attempt_id': attempt_id})
        return task_id

    def claim(self, worker_id, session_id, task_id=None, *, preferred_bundle=None,
              max_affinity=8, max_affinity_seconds=60):
        with self.guard() as guard:
            db = guard.connection
            self._coordinator(db)
            if self._meta(db, 'mode') != 'running':
                return None
            worker = db.execute('SELECT * FROM workers WHERE id=?', (worker_id,)).fetchone()
            if not worker or worker['session_id'] != session_id or worker['epoch'] != self.epoch:
                raise StaleClaim('Unregistered worker session')
            if db.execute("SELECT 1 FROM claims WHERE worker_id=? AND state IN ('active','suspect')", (worker_id,)).fetchone():
                return None
            query = """SELECT t.* FROM tasks t WHERE t.state='ready'
                AND NOT EXISTS(SELECT 1 FROM dependencies d JOIN tasks p ON p.id=d.dependency_id
                    WHERE d.task_id=t.id AND p.state!='completed')
                AND NOT EXISTS(SELECT 1 FROM commit_intents i WHERE i.task_id=t.id
                    AND i.state NOT IN ('committed','aborted'))"""
            args = []
            if task_id:
                query += ' AND t.id=?'
                args.append(task_id)
            rows = list(db.execute(query + ' ORDER BY t.eligible_at,t.created,t.id LIMIT 128', args))
            if not rows:
                return None
            selected = rows[0]
            if preferred_bundle:
                bundle = db.execute('SELECT * FROM bundles WHERE id=?', (preferred_bundle,)).fetchone()
                if bundle and bundle['consecutive'] < max_affinity and (
                        bundle['preferred_since'] is None or self.clock()-bundle['preferred_since'] < max_affinity_seconds):
                    selected = next((r for r in rows if r['bundle_id'] == preferred_bundle), selected)
            now, token = self.clock(), self._token(db)
            claim = {'task_id': selected['id'], 'token': token, 'epoch': self.epoch,
                     'worker_id': worker_id, 'session_id': session_id,
                     'attempt_id': selected['attempt_id'], 'deadline': now+self.lease_seconds,
                     'heartbeat': now, 'state': 'active'}
            db.execute('INSERT OR REPLACE INTO claims VALUES (?,?,?,?,?,?,?,?,?)', tuple(claim.values()))
            db.execute("UPDATE tasks SET state='running' WHERE id=?", (selected['id'],))
            db.execute("UPDATE workers SET state='busy',heartbeat=? WHERE id=?", (now, worker_id))
            if selected['bundle_id']:
                db.execute('UPDATE bundles SET consecutive=consecutive+1,preferred_since=COALESCE(preferred_since,?) WHERE id=?',
                           (now, selected['bundle_id']))
                db.execute('UPDATE bundles SET consecutive=0,preferred_since=NULL WHERE id!=?', (selected['bundle_id'],))
            guard.event('claimed', selected['id'], claim)
            return claim

    def _verify(self, db, claim, expected_checkpoint=UNSET, *, allow_expired=False):
        self._coordinator(db)
        if (not isinstance(claim, dict) or type(claim.get('token')) is not int
                or type(claim.get('epoch')) is not int
                or any(not isinstance(claim.get(key), str) or not claim[key]
                       for key in ('task_id', 'worker_id', 'session_id', 'attempt_id'))):
            raise StaleClaim('Malformed worker claim capability')
        row = db.execute('SELECT * FROM claims WHERE task_id=?', (claim.get('task_id'),)).fetchone()
        task = _decode(db.execute('SELECT * FROM tasks WHERE id=?', (claim.get('task_id'),)).fetchone())
        keys = ('task_id', 'token', 'epoch', 'worker_id', 'session_id', 'attempt_id')
        if not row or any(row[key] != claim.get(key) for key in keys) or row['epoch'] != self.epoch:
            raise StaleClaim('Claim has been revoked or reassigned')
        if row['state'] != 'active' or task['state'] != 'running':
            raise StaleClaim('Claim is not publishable')
        if not allow_expired and row['deadline'] <= self.clock():
            raise StaleClaim('Claim lease expired; reconciliation required')
        if expected_checkpoint is not UNSET and task['checkpoint'] != expected_checkpoint:
            raise PoolConflict('Prior checkpoint changed')
        return task

    def verify(self, claim, expected_checkpoint=UNSET):
        with self.guard() as guard:
            return guard.verify(claim, expected_checkpoint)

    def renew(self, claim):
        with self.guard() as guard:
            guard.verify(claim)
            now = self.clock()
            guard.connection.execute('UPDATE claims SET heartbeat=?,deadline=? WHERE task_id=?',
                                     (now, now+self.lease_seconds, claim['task_id']))
            guard.connection.execute('UPDATE workers SET heartbeat=? WHERE id=?', (now, claim['worker_id']))
            return {**claim, 'heartbeat': now, 'deadline': now+self.lease_seconds}

    def expire(self):
        with self.guard() as guard:
            db = guard.connection
            self._coordinator(db)
            rows = list(db.execute("SELECT task_id FROM claims WHERE state='active' AND deadline<=?", (self.clock(),)))
            for row in rows:
                db.execute("UPDATE claims SET state='suspect' WHERE task_id=?", (row['task_id'],))
                db.execute("UPDATE tasks SET state='suspect' WHERE id=?", (row['task_id'],))
                guard.event('lease_expired', row['task_id'], {})
            return [r['task_id'] for r in rows]

    def revoke(self, task_id, *, proof, requeue=True, evidence=None):
        if proof not in ('publication_authority_revoked', 'process_ended', 'acknowledged_release'):
            raise ValueError('Explicit publication revocation/process proof required')
        with self.guard() as guard:
            db = guard.connection
            self._coordinator(db)
            if db.execute("SELECT 1 FROM commit_intents WHERE task_id=? AND state NOT IN ('committed','aborted')", (task_id,)).fetchone():
                raise PoolConflict('Reconcile durable commit intent before reassignment')
            row = db.execute('SELECT * FROM claims WHERE task_id=?', (task_id,)).fetchone()
            token = self._token(db)
            if row:
                db.execute("UPDATE claims SET state='fenced',token=? WHERE task_id=?", (token, task_id))
                db.execute("UPDATE workers SET state='ready' WHERE id=?", (row['worker_id'],))
            db.execute("UPDATE tasks SET state=? WHERE id=? AND state NOT IN ('completed','cancelled')",
                       ('ready' if requeue else 'paused', task_id))
            guard.event('revoked', task_id, {'proof': proof, 'token': token, 'evidence': evidence})

    def release(self, claim, *, waiting_for=(), completed=False, checkpoint=None):
        with self.guard() as guard:
            db = guard.connection
            guard.verify(claim)
            for dep in sorted(set(waiting_for)):
                # Dependencies can only point to existing tasks; reject cycles.
                cycle = db.execute('WITH RECURSIVE d(id) AS (SELECT dependency_id FROM dependencies WHERE task_id=? UNION SELECT x.dependency_id FROM dependencies x JOIN d ON x.task_id=d.id) SELECT 1 FROM d WHERE id=?',
                                   (dep, claim['task_id'])).fetchone()
                if dep == claim['task_id'] or cycle:
                    raise PoolConflict('Cyclic task dependency')
                db.execute('INSERT OR IGNORE INTO dependencies VALUES (?,?)', (claim['task_id'], dep))
            state = 'completed' if completed else ('waiting' if waiting_for else 'ready')
            db.execute('UPDATE tasks SET state=?,checkpoint=? WHERE id=?',
                       (state, canonical(checkpoint), claim['task_id']))
            db.execute("UPDATE claims SET state='released' WHERE task_id=?", (claim['task_id'],))
            db.execute("UPDATE workers SET state='ready' WHERE id=?", (claim['worker_id'],))
            guard.event('released', claim['task_id'], {'state': state})
            self._wake(db)

    def replan(self, task_id, *, body, dependencies):
        """Replace only an unclaimed phase's operational shared-input graph.

        Native request, attempt, phase, exact views/Feature values, checkpoint and
        FIFO order stay fixed. Withdrawn shared coverage gets a new immutable
        series descriptor; old task/artifact history is never relabelled.
        """
        if type(body) is not dict or set(body) != {'submission_sha256', 'plan_id', 'views', 'features'}:
            raise PoolConflict('Replanning requires the closed phase input binding')
        deps = sorted(set(dependencies))
        if len(deps) > 10000: raise PoolConflict('Replanning dependency bound exceeded')
        with self.guard() as guard:
            db = guard.connection; self._coordinator(db)
            task = _decode(db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone())
            if not task or task['kind'] != 'research' or task['state'] not in ('ready', 'waiting', 'paused'):
                raise PoolConflict('Only an unclaimed research phase graph can be replanned')
            if db.execute("SELECT 1 FROM claims WHERE task_id=? AND state IN ('active','suspect')", (task_id,)).fetchone():
                raise PoolConflict('A claimed phase cannot be replanned')
            if db.execute("SELECT 1 FROM commit_intents WHERE task_id=? AND state NOT IN ('committed','aborted')", (task_id,)).fetchone():
                raise PoolConflict('Reconcile accepted outputs before replanning')
            old = task['body']
            def own_views(value):
                result = []
                for view in value['views']:
                    b = view['inputs']; series = b['series']
                    # Only the selected immutable coverage descriptor changes.
                    # Its kind/schema/implementation/Target base stay frozen,
                    # as do every field of the outer own-job view contract.
                    result.append(canonical({'view': {k: v for k, v in view.items() if k != 'inputs'},
                        'inputs': {k: v for k, v in b.items() if k != 'series'},
                        'series': {k: v for k, v in series.items() if k != 'inputs'},
                        'series_inputs': {k: v for k, v in series['inputs'].items() if k not in ('windows', 'coverage')}}))
                return sorted(result)
            if (old['plan_id'] != body['plan_id'] or old['submission_sha256'] != body['submission_sha256']
                    or canonical(old['features']) != canonical(body['features']) or own_views(old) != own_views(body)):
                raise PoolConflict('Replanning changed its own frozen phase inputs or admission')
            prior = [r[0] for r in db.execute('SELECT dependency_id FROM dependencies WHERE task_id=? ORDER BY dependency_id', (task_id,))]
            if old == body and prior == deps: return task_id
            for dep in deps:
                if not db.execute('SELECT 1 FROM tasks WHERE id=?', (dep,)).fetchone():
                    raise PoolConflict('Unknown replanned dependency')
                cycle = db.execute('WITH RECURSIVE d(id) AS (SELECT dependency_id FROM dependencies WHERE task_id=? UNION SELECT x.dependency_id FROM dependencies x JOIN d ON x.task_id=d.id) SELECT 1 FROM d WHERE id=?', (dep, task_id)).fetchone()
                if dep == task_id or cycle: raise PoolConflict('Cyclic replanned dependency')
            guard.event('phase_graph_replanned', task_id, {'previous_body': old, 'previous_dependencies': prior,
                'body': body, 'dependencies': deps, 'attempt_id': task['attempt_id'], 'checkpoint': task['checkpoint']})
            db.execute('DELETE FROM dependencies WHERE task_id=?', (task_id,))
            for dep in deps: db.execute('INSERT INTO dependencies VALUES (?,?)', (task_id, dep))
            db.execute("UPDATE tasks SET body=?,state='ready' WHERE id=?", (canonical(body), task_id))
            return task_id

    def _wake(self, db):
        db.execute("""UPDATE tasks SET state='ready' WHERE state='waiting' AND NOT EXISTS(
            SELECT 1 FROM dependencies d JOIN tasks p ON p.id=d.dependency_id
            WHERE d.task_id=tasks.id AND p.state!='completed')""")

    def cancel(self, task_id):
        with self.guard() as guard:
            db = guard.connection
            self._coordinator(db)
            db.execute("UPDATE tasks SET state='cancelled' WHERE id=? AND state!='completed'", (task_id,))
            # Task state immediately revokes publication. The process may still
            # be computing; only an explicit release/death proof drains its slot.
            db.execute("UPDATE claims SET state='suspect' WHERE task_id=? AND state IN ('active','suspect')", (task_id,))
            guard.event('cancelled', task_id, {})

    def pause(self, task_id):
        """Fence this task's publication and prevent further claims."""
        with self.guard() as guard:
            db = guard.connection
            self._coordinator(db)
            db.execute("UPDATE tasks SET state='paused' WHERE id=? AND state NOT IN ('completed','cancelled')", (task_id,))
            db.execute("UPDATE claims SET state='suspect' WHERE task_id=? AND state IN ('active','suspect')", (task_id,))
            guard.event('paused', task_id, {})

    def fail(self, claim, error):
        """Preserve an operational failure; never requeue it as new science."""
        with self.guard() as guard:
            db = guard.connection
            guard.verify(claim)
            if db.execute("SELECT 1 FROM commit_intents WHERE task_id=? AND state NOT IN ('committed','aborted')", (claim['task_id'],)).fetchone():
                raise PoolConflict('Reconcile accepted publication before failing/releasing ownership')
            db.execute("UPDATE tasks SET state='failed' WHERE id=?", (claim['task_id'],))
            db.execute("UPDATE claims SET state='released' WHERE task_id=?", (claim['task_id'],))
            db.execute("UPDATE workers SET state='ready' WHERE id=?", (claim['worker_id'],))
            guard.event('failed', claim['task_id'], {'attempt_id': claim['attempt_id'], 'error': error})

    def retry(self, task_id, *, attempt_id, body=None):
        with self.guard() as guard:
            db = guard.connection
            self._coordinator(db)
            task = _decode(db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone())
            if not task or task['state'] not in ('failed', 'paused', 'cancelled', 'suspect'):
                raise PoolConflict('Task is not safely retryable')
            if db.execute("SELECT 1 FROM claims WHERE task_id=? AND state IN ('active','suspect')", (task_id,)).fetchone():
                raise PoolConflict('Revoke previous attempt before retry')
            if db.execute("SELECT 1 FROM commit_intents WHERE task_id=? AND state NOT IN ('committed','aborted')", (task_id,)).fetchone():
                raise PoolConflict('Reconcile previous attempt before retry')
            if attempt_id == task['attempt_id']:
                raise PoolConflict('New attempt must reference a distinct identity')
            db.execute('UPDATE tasks SET attempt_id=?,body=?,state=\'ready\' WHERE id=?',
                       (attempt_id, canonical(task['body'] if body is None else body), task_id))
            guard.event('retried', task_id, {'predecessor': task['attempt_id'], 'attempt_id': attempt_id,
                'previous_body': task['body'] if body is not None else None})

    def snapshot(self):
        with self.guard() as guard:
            db = guard.connection
            return {'schema_version': SCHEMA_VERSION, 'epoch': self._meta(db, 'epoch'),
                    'mode': self._meta(db, 'mode'), **{table: [_decode(r) for r in db.execute('SELECT * FROM '+table)]
                    for table in ('workers', 'bundles', 'tasks', 'claims', 'commit_intents')}}

    def task(self, task_id):
        with self.guard() as guard:
            return _decode(guard.connection.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone())

    def artifact_task(self, artifact_key):
        with self._read() as db:
            return _decode(db.execute('SELECT * FROM tasks WHERE artifact_key=?', (artifact_key,)).fetchone())

    def task_failure(self, task_id):
        with self._read() as db:
            row = db.execute("SELECT sequence,kind,body FROM events WHERE task_id=? AND kind='failed' ORDER BY sequence DESC LIMIT 1", (task_id,)).fetchone()
            return None if row is None else {'event_sequence': row['sequence'], 'kind': row['kind'], 'body': json.loads(row['body'])}

    @contextmanager
    def _read(self):
        # Metadata reads do not acquire the publication fence or materialize
        # completed history. Each bounded query sees one SQLite snapshot.
        db = sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True)
        db.row_factory = sqlite3.Row
        try:
            db.execute('BEGIN')
            yield db
        finally:
            db.close()

    def _page(self, table, *, states=None, limit=1000, after=None):
        if type(limit) is not int or not 0 < limit <= 10000:
            raise ValueError('Bounded registry page required')
        if states is not None and (not isinstance(states, (tuple, list, set, frozenset))
                                   or len(states) > 16 or any(not isinstance(s, str) for s in states)):
            raise ValueError('Bounded state selection required')
        if states is not None and not states: return []
        key = 'task_id' if table == 'claims' else 'id'
        query, args = 'SELECT * FROM '+table+' WHERE 1=1', []
        if states:
            query += ' AND state IN ('+','.join('?' for _ in states)+')'
            args.extend(states)
        if after is not None:
            query += ' AND '+key+'>?'
            args.append(after)
        with self._read() as db:
            return [_decode(r) for r in db.execute(query+' ORDER BY '+key+' LIMIT ?', [*args, limit])]

    def tasks(self, *, states=None, limit=1000, after=None):
        return self._page('tasks', states=states, limit=limit, after=after)

    def ready_tasks(self, *, limit=128):
        """Bounded eligibility hint; claim repeats the decision under its fence."""
        if type(limit) is not int or not 0 < limit <= 128:
            raise ValueError('Bounded ready task query required')
        with self._read() as db:
            rows = db.execute("""SELECT t.* FROM tasks t WHERE t.state='ready'
                AND NOT EXISTS(SELECT 1 FROM dependencies d JOIN tasks p ON p.id=d.dependency_id
                    WHERE d.task_id=t.id AND p.state!='completed')
                AND NOT EXISTS(SELECT 1 FROM commit_intents i WHERE i.task_id=t.id
                    AND i.state NOT IN ('committed','aborted'))
                ORDER BY t.eligible_at,t.created,t.id LIMIT ?""", (limit,))
            return [_decode(r) for r in rows]

    def compatible_chunks(self, base, implementation, year, *, limit=32, after=None):
        """Bounded metadata-only lookup of already committed compatible chunks."""
        if type(limit) is not int or not 0 < limit <= 32 or not isinstance(year, str) or len(year) != 4:
            raise ValueError('Bounded compatible chunk query required')
        with self._read() as db:
            rows = db.execute("""SELECT id,json_extract(body,'$.descriptor') AS descriptor
                FROM tasks WHERE kind='preparation' AND state='completed'
                AND json_extract(body,'$.descriptor.kind')='phase_return_chunk_v2'
                AND json_extract(body,'$.descriptor.inputs.base')=?
                AND json_extract(body,'$.descriptor.implementation.fingerprint') IS ?
                AND json_extract(body,'$.descriptor.implementation')=?
                AND substr(json_extract(body,'$.descriptor.inputs.anchors[0]'),1,4)=?
                AND id>? ORDER BY id LIMIT ?""", (canonical(base), implementation.get('fingerprint'),
                    canonical(implementation), year, after or '', limit))
            return [{'id': row['id'], 'descriptor': json.loads(row['descriptor'])} for row in rows]

    def dependent_requests(self, task_id, *, limit=4096):
        """Find every unfinished downstream requester, including shared aliases.

        Completed/cancelled/failed children are retained historical boundaries.
        Exceeding the explicit repair budget stops reconciliation rather than
        silently omitting some affected requests.
        """
        if type(limit) is not int or not 0 < limit <= 10000:
            raise ValueError('Bounded dependent request lookup required')
        with self._read() as db:
            rows = db.execute("""WITH RECURSIVE downstream(id) AS (
                SELECT e.task_id FROM dependencies e JOIN tasks t ON t.id=e.task_id
                WHERE e.dependency_id=? AND t.state NOT IN ('completed','cancelled','failed')
                UNION
                SELECT e.task_id FROM dependencies e JOIN downstream d ON e.dependency_id=d.id
                JOIN tasks t ON t.id=e.task_id
                WHERE t.state NOT IN ('completed','cancelled','failed'))
                SELECT DISTINCT t.request_id FROM tasks t JOIN downstream d ON t.id=d.id
                WHERE t.kind='research' ORDER BY t.request_id LIMIT ?""", (task_id, limit+1)).fetchall()
        if len(rows) > limit:
            raise PoolConflict('Dependent request repair budget exceeded; reconcile before continuing')
        return [row[0] for row in rows]

    def claims(self, *, states=None, limit=1000, after=None):
        return self._page('claims', states=states, limit=limit, after=after)

    def intents(self, *, states=None, limit=1000, after=None):
        return self._page('commit_intents', states=states, limit=limit, after=after)

    def mode(self):
        with self._read() as db: return self._meta(db, 'mode')

    def worker(self, worker_id):
        with self._read() as db:
            return _decode(db.execute('SELECT * FROM workers WHERE id=?', (worker_id,)).fetchone())

    def counts(self):
        with self._read() as db:
            return {table: {row[0]: row[1] for row in db.execute(
                'SELECT state,count(*) FROM '+table+' GROUP BY state')}
                for table in ('tasks', 'claims', 'commit_intents', 'workers')}

    def sealed_states(self, ids):
        ids = list(ids)
        if len(ids) > 256 or any(not isinstance(i, str) or len(i) > 128 for i in ids):
            raise ValueError('Bounded sealed proposal selection required')
        if not ids: return {}
        with self._read() as db:
            query = "SELECT id,state,json_extract(proposal,'$.id'),json_extract(proposal,'$.claim.worker_id'),json_extract(proposal,'$.claim.session_id') FROM commit_intents WHERE operation='publish_files' AND json_extract(proposal,'$.id') IN (" + ','.join('?' for _ in ids) + ')'
            return {row[2]: {'intent_id': row[0], 'state': row[1], 'worker_id': row[3], 'session_id': row[4]}
                    for row in db.execute(query, ids)}

    def drained(self):
        with self.guard() as guard:
            db = guard.connection
            return self._meta(db, 'mode') != 'running' and not db.execute(
                "SELECT 1 FROM claims WHERE state IN ('active','suspect') LIMIT 1").fetchone() and not db.execute(
                "SELECT 1 FROM commit_intents WHERE state NOT IN ('committed','aborted') LIMIT 1").fetchone()


def describe_registry(root):
    """Bounded read-only maintenance inventory; never constructs/migrates state."""
    path = Path(root)/'storage/catalog/operations/worker_pool.sqlite3'
    if not path.exists():
        return {'present': False, 'quiescent': True}
    db = sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)
    try:
        db.execute('BEGIN')
        if db.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
            raise PoolConflict('Unknown pool schema; maintenance must fail closed')
        validate_schema(db)
        metadata = {key: json.loads(value) for key, value in db.execute('SELECT key,value FROM metadata')}
        if metadata.get('schema_sha256') != SCHEMA_SHA256:
            raise PoolConflict('Worker pool schema binding mismatch')
        active = db.execute("SELECT count(*) FROM claims WHERE state IN ('active','suspect')").fetchone()[0]
        pending = db.execute("SELECT count(*) FROM commit_intents WHERE state NOT IN ('committed','aborted')").fetchone()[0]
        return {'present': True, 'schema_version': SCHEMA_VERSION, 'schema_sha256': SCHEMA_SHA256,
                'epoch': metadata['epoch'], 'mode': metadata['mode'], 'active_claims': active,
                'pending_commits': pending, 'quiescent': metadata['mode'] != 'running' and active == 0 and pending == 0,
                'restore_requires': 'start_coordinator_fences_sessions_and_pauses_then_reconcile'}
    finally:
        db.close()


def assert_quiescent(root):
    value = describe_registry(root)
    if not value['quiescent']:
        raise PoolConflict('Worker pool is not drained/reconciled for maintenance')
    return value
