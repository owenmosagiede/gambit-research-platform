"""Aggregate uncommitted disk credits, including retained failed proposals."""
from pathlib import Path
from functools import wraps
import threading


class StageBudgetExceeded(RuntimeError): pass


def bytes_below(path):
    path = Path(path)
    if not path.exists(): return 0
    total = 0
    for member in path.rglob('*'):
        try:
            if member.is_symlink(): raise StageBudgetExceeded('Symlink in private staging')
            if member.is_file(): total += member.stat().st_size
        except FileNotFoundError:
            # A concurrently acknowledged broker seal can be retired. Failed
            # unaccepted staging is never removed by this accounting code.
            continue
    return total


def synchronized(method):
    @wraps(method)
    def invoke(self, *args, **kwargs):
        with self.lock: return method(self, *args, **kwargs)
    return invoke


class PrivateBudget:
    """All qualified native/shared output writers reserve before writing."""
    def __init__(self, limit, *, initial=0):
        if type(limit) is not int or not 0 <= initial <= limit:
            raise StageBudgetExceeded('Invalid private staging credit')
        self.limit, self.used = limit, initial
        self.lock = threading.Lock()

    def reserve(self, size):
        if type(size) is not int or size < 0: raise StageBudgetExceeded('Invalid staging reservation')
        with self.lock:
            if self.used + size > self.limit:
                raise StageBudgetExceeded('Uncommitted output exceeds its assigned disk credit; no sample was truncated')
            self.used += size

    def release(self, size):
        with self.lock:
            if type(size) is not int or not 0 <= size <= self.used:
                raise StageBudgetExceeded('Invalid staging credit release')
            self.used -= size


class StageCredits:
    """Reserve worker+sealed+installation-copy capacity before heavy work.

    Failed/unaccepted files remain charged until explicit recovery removes them.
    Committed broker seals no longer count as *uncommitted* output; their separate
    diagnostic retention is not used to pretend an unfinished proposal vanished.
    """
    def __init__(self, worker_root, broker_root, registry, *, maximum, workers):
        self.worker_root, self.broker_root = Path(worker_root), Path(broker_root)
        self.registry, self.maximum = registry, maximum
        self.worker_limit = maximum // (3 * max(1, workers))
        self.lock = threading.RLock()
        self.active = {}
        self.minimum_worker_bytes = max(1, min(1024**2, self.worker_limit // 8))

    @synchronized
    def retained(self):
        reserved_paths = {Path(value['path']) for value in self.active.values()}
        retained = 0
        if self.worker_root.exists():
            for session in self.worker_root.iterdir():
                for worker in session.iterdir():
                    if worker not in reserved_paths: retained += bytes_below(worker)
        if self.broker_root.exists():
            # Classify only the directories encountered, in bounded batches.
            # Never load years of scientific proposal descriptors into health.
            batch = []
            def subtotal(paths):
                states = self.registry.sealed_states([p.name for p in paths])
                def reserved(value):
                    active = self.active.get(value.get('worker_id'))
                    return bool(active and active['session_id'] == value.get('session_id'))
                return sum(bytes_below(path) for path in paths
                    if states.get(path.name, {}).get('state') != 'committed'
                    and not reserved(states.get(path.name, {})))
            for directory in self.broker_root.iterdir():
                batch.append(directory)
                if len(batch) == 256: retained += subtotal(batch); batch.clear()
            if batch: retained += subtotal(batch)
        return retained

    @synchronized
    def reserve(self, worker_id, path):
        if worker_id in self.active: raise StageBudgetExceeded('Worker already owns staging credit')
        occupied = self.retained() + sum(value['reserved'] for value in self.active.values())
        credit = min(self.worker_limit, max(0, self.maximum - occupied) // 3)
        if credit < self.minimum_worker_bytes: return None
        reserved = credit * 3
        self.active[worker_id] = {'path': str(path), 'session_id': Path(path).name, 'reserved': reserved}
        return credit

    @synchronized
    def release(self, worker_id):
        # Files are not erased. Subsequent retained() charges surviving evidence.
        self.active.pop(worker_id, None)

    @synchronized
    def snapshot(self):
        retained = self.retained(); reserved = sum(value['reserved'] for value in self.active.values())
        return {'maximum_bytes': self.maximum, 'reserved_bytes': reserved,
                'retained_uncommitted_bytes': retained, 'available_bytes': max(0, self.maximum - reserved - retained),
                'worker_write_limit_bytes': self.worker_limit, 'minimum_worker_bytes': self.minimum_worker_bytes,
                'waiting_for_staging_capacity': max(0, self.maximum - reserved - retained) < self.minimum_worker_bytes * 3}
