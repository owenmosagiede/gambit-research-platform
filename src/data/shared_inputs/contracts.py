"""Closed descriptor and error contracts for shared input publication."""
from copy import deepcopy
import re

from data.transformations.identity import canonical_bytes, digest

SCHEMA = 'gambit_shared_input_descriptor_v1'
_KIND = re.compile(r'[a-z][a-z0-9_]{0,63}\Z')


class InvalidInput(ValueError):
    """A published artifact, dependency or revocation requires investigation."""


class MissingInput(ValueError):
    """No complete publication exists; only an external preparer may create it."""
    def __init__(self, requirement, message='Shared input requires external preparation'):
        self.requirement = deepcopy(requirement)
        self.requirements = [self.requirement]
        self.phase = requirement.get('inputs', {}).get('phase')
        self.admission = None
        super().__init__(message)


def descriptor(kind, inputs, implementation):
    if not isinstance(kind, str) or not _KIND.fullmatch(kind):
        raise InvalidInput('Invalid shared-input kind')
    if type(inputs) is not dict or type(implementation) is not dict or not implementation:
        raise InvalidInput('Shared inputs require exact input and implementation identities')
    value = {'schema': SCHEMA, 'kind': kind, 'inputs': deepcopy(inputs),
             'implementation': deepcopy(implementation)}
    canonical_bytes(value)
    return value


def validate_descriptor(value):
    if type(value) is not dict or set(value) != {'schema', 'kind', 'inputs', 'implementation'}:
        raise InvalidInput('Invalid shared-input descriptor fields')
    if value['schema'] != SCHEMA or descriptor(value['kind'], value['inputs'], value['implementation']) != value:
        raise InvalidInput('Invalid shared-input descriptor identity')
    return value


def key_for(value):
    return digest(validate_descriptor(value))
