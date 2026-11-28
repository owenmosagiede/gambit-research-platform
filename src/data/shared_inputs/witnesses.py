"""Exact negative definition witnesses during independent external preparation.

The legacy verifier source remains byte-for-byte unchanged: its source hash is
part of existing Feature identities. Only this context's producer uses the exact
candidate witnesses. Other threads retain the ordinary legacy function behavior.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from threading import RLock

from data import verified_inputs
from .contracts import InvalidInput

_PRECISE = ContextVar('shared_input_precise_witnesses',default=False)
_LOCK = RLock()
_USERS = 0
_ORIGINAL = None


def _probe_definition(path):
    if _PRECISE.get():
        if verified_inputs._DEPENDENCIES.get() is not None:
            verified_inputs.probe(path)
    else:
        _ORIGINAL(path)


@contextmanager
def precise_definition_witnesses():
    global _USERS,_ORIGINAL
    with _LOCK:
        if _USERS==0:
            _ORIGINAL=verified_inputs.probe_definition
            verified_inputs.probe_definition=_probe_definition
        elif verified_inputs.probe_definition is not _probe_definition:
            raise InvalidInput('Definition witness adapter changed during preparation')
        _USERS+=1
    token=_PRECISE.set(True)
    try:
        yield
    finally:
        _PRECISE.reset(token)
        with _LOCK:
            _USERS-=1
            if _USERS==0:
                if verified_inputs.probe_definition is _probe_definition:
                    verified_inputs.probe_definition=_ORIGINAL
                else:
                    raise InvalidInput('Definition witness adapter changed during preparation')
