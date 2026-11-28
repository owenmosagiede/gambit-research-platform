"""Explicit, read-only consumption of externally prepared immutable inputs."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
import os

from .contracts import InvalidInput, MissingInput

_CURRENT = ContextVar('gambit_shared_input_consumer', default=None)


@dataclass(frozen=True)
class Binding:
    root: Path
    implementation: dict
    role: str
    plan: dict | None = None
    request_id: str | None = None


def configured(root=None):
    return bool(os.environ.get('GAMBIT_SHARED_INPUTS_DIR'))


def directory(root):
    value = os.environ.get('GAMBIT_SHARED_INPUTS_DIR')
    if not value:
        raise InvalidInput('Shared-input directory is not configured')
    path = Path(value)
    if not path.is_absolute() or path.resolve() != path:
        raise InvalidInput('Shared-input directory must be an absolute, resolved path')
    source = Path(root).resolve()
    if path == source or path.is_relative_to(source) or source.is_relative_to(path):
        raise InvalidInput('Shared-input publication must be outside the research source tree')
    return path


def current(root):
    value = _CURRENT.get()
    return value if value is not None and value.root == Path(root).resolve() else None


@contextmanager
def consumer(root, implementation, plan=None, request_id=None):
    token = _CURRENT.set(Binding(Path(root).resolve(), implementation, 'consumer', plan, request_id))
    try:
        yield _CURRENT.get()
    finally:
        _CURRENT.reset(token)


@contextmanager
def producer(root, implementation, plan=None, request_id=None):
    token = _CURRENT.set(Binding(Path(root).resolve(), implementation, 'producer', plan, request_id))
    try:
        yield _CURRENT.get()
    finally:
        _CURRENT.reset(token)


def implementation_identity():
    from runtime.research_jobs import implementation
    return implementation()


__all__ = ['Binding', 'InvalidInput', 'MissingInput', 'configured', 'consumer',
           'current', 'directory', 'implementation_identity', 'producer']
