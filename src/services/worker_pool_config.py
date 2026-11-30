"""Operational capacity settings, never scientific Research Spec parameters."""
from dataclasses import dataclass
from contextlib import closing
import os
from pathlib import Path
import sqlite3


@dataclass(frozen=True)
class PoolConfig:
    workers: int = 1
    heartbeat_seconds: float = 10
    lease_seconds: float = 60
    memory_bytes: int = 2 * 1024**3
    cache_bytes: int = 128 * 1024**2
    max_pending_tasks: int = 4096
    max_staged_bytes: int = 4 * 1024**3
    affinity_tasks: int = 8
    affinity_seconds: float = 60

    def __post_init__(self):
        if type(self.workers) is not int or not 0 <= self.workers <= 20:
            raise ValueError('Qualified pool size must be between zero and twenty')
        if not 0 < self.heartbeat_seconds < self.lease_seconds:
            raise ValueError('Worker heartbeat must be shorter than its claim lease')
        if any(type(value) is not int or value <= 0 for value in
               (self.memory_bytes, self.cache_bytes, self.max_pending_tasks,
                self.max_staged_bytes, self.affinity_tasks)) or self.affinity_seconds <= 0:
            raise ValueError('Worker limits must be explicit positive bounds')
        if self.workers and self.max_staged_bytes < 3 * self.workers:
            raise ValueError('Staging capacity must provide positive worker/seal/install credits')

    @classmethod
    def from_environment(cls, environment=None):
        env = os.environ if environment is None else environment
        if env.get('GAMBIT_WORKER_POOL_ENABLED') != '1':
            raise ValueError('The new worker pool is disabled; explicit opt-in is required')
        options = {'workers': int(env.get('GAMBIT_WORKER_POOL_SIZE', '1'))}
        for name in ('memory_bytes', 'cache_bytes', 'max_pending_tasks', 'max_staged_bytes', 'affinity_tasks'):
            key = 'GAMBIT_WORKER_POOL_' + name.upper()
            if key in env: options[name] = int(env[key])
        for name in ('heartbeat_seconds', 'lease_seconds', 'affinity_seconds'):
            key = 'GAMBIT_WORKER_POOL_' + name.upper()
            if key in env: options[name] = float(env[key])
        if 'GAMBIT_WORKER_POOL_RESUME_RECONCILED' in env:
            raise ValueError('Pool recovery requires a one-shot current epoch/session authorization, not a persistent environment flag')
        return cls(**options)


def require_legacy_ownership(root):
    """Disabling the pool must not hand its unfinished tasks to an old executor."""
    path = Path(root)/'storage/catalog/operations/worker_pool.sqlite3'
    if not path.exists(): return
    if path.is_symlink(): raise RuntimeError('Pool registry ownership requires inspection')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as database:
        pending = database.execute("SELECT COUNT(*) FROM tasks WHERE state NOT IN ('completed','cancelled')").fetchone()[0]
        intents = database.execute("SELECT COUNT(*) FROM commit_intents WHERE state NOT IN ('committed','aborted')").fetchone()[0]
    if pending or intents:
        raise RuntimeError('Unfinished pool ownership requires fenced drain/reconciliation before using one/two-worker mode')
