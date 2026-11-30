"""Per-publication immutable authority proof; serial fences perform stats only.

This is operational authorization, never a scientific manifest dependency. Native
heads are fully verified once outside the fence. The unchanged planner then reads
those exact snapshots through a read-only facade while its actual selected record
reads are witnessed. Cancellation, resume, an orphan append or changed discovery
evidence invalidates the proof rather than authorizing a different consumer.
"""
from copy import deepcopy
from pathlib import Path

from data.catalog_reads import catalog_reads, CatalogChanged
from data.shared_inputs.contracts import key_for
from runtime.input_preparation import _job_evidence
from runtime.worker_pool_broker import witness
from runtime.worker_pool_registry import PoolConflict

MAX_ORIGINS = 4096
MAX_WITNESSES = 10000


class AuthorityChanged(PoolConflict):
    """An operational request head changed before its publication fence."""


def _require(value, message):
    if not value: raise PoolConflict(message)


def _directory(path):
    value = Path(path).stat(follow_symlinks=False)
    return [value.st_dev, value.st_ino, value.st_mode, value.st_mtime_ns, value.st_ctime_ns]


def _signature(path):
    link, target = Path(path).lstat(), Path(path).stat()
    def fields(value):
        return (value.st_dev, value.st_ino, value.st_mode, value.st_size,
                value.st_mtime_ns, value.st_ctime_ns)
    return (fields(link), fields(target), str(Path(path).resolve()))


def _same_signature(path, expected):
    try: return _signature(path) == expected
    except FileNotFoundError: return expected is None
    except OSError: return False


def _same_witness(path, expected):
    try: return witness(path) == expected
    except OSError: return False


def _same_directory(path, expected):
    try: return _directory(path) == expected
    except OSError: return False


class _ReadOnlyHeads:
    def __init__(self, jobs, heads):
        self._jobs, self._heads = jobs, heads
        self.root, self.actual = jobs.root, jobs.actual

    def _read_job(self, rid, *args, **kwargs):
        _require(rid in self._heads and not args and not kwargs,
                 'Authority verification crossed its preverified requester set')
        return deepcopy(self._heads[rid])

    def _submission(self, rid):
        _require(rid in self._heads, 'Authority verification crossed its frozen requester set')
        return self._jobs._submission(rid)


def publication_authorizer(broker, task, descriptor, *, authorize=None):
    """Return a bound ``authorize(task, descriptor)`` callback for store proposals.

    Call this factory OUTSIDE every writer/registry guard. The default is the exact
    production planner policy. A custom ``authorize(proxy, task, descriptor)`` is a
    trusted adapter/test boundary, not a role flag or remotely supplied callback.
    """
    _require(task['kind'] == 'preparation' and task['artifact_key'] == key_for(descriptor)
             and task['body']['descriptor'] == descriptor, 'Authority proof differs from its exact artifact claim')
    jobs = broker.jobs
    origins = task['body'].get('authorities', [task['body']['authority']] if 'authority' in task['body'] else [])
    _require(isinstance(origins, list) and 0 < len(origins) <= MAX_ORIGINS, 'Bounded frozen requesting authorities required')
    request_ids = sorted({origin['request_id'] for origin in origins})
    files, directories, heads, mutable = {}, {}, {}, set()
    for rid in request_ids:
        job_path = jobs._job_path(rid)
        submission_path = broker.root/'storage/catalog/submissions'/(rid+'.json')
        before = {str(job_path): witness(job_path), str(submission_path): witness(submission_path)}
        original, projection = _job_evidence(broker.root, rid)
        directory = broker.root/'storage/catalog/attempts'/projection['attempt_id']/'events'
        event_generation = _directory(directory)
        event = directory/('RESEVENT_'+projection['event_sha256']+'.json')
        before[str(event)] = witness(event)
        files.update(before); directories[str(directory)] = event_generation; heads[rid] = projection
        mutable.add(str(job_path))
    # The native reader verifies full event chains. Reuse its one verified
    # snapshot for this publication, rather than scanning global history for
    # every compatible requester. Only derived file routing survives; these
    # selected chains are fully re-read/verified for each publication.
    snapshot = jobs.event_history.snapshot_many(request_ids)
    if snapshot is None:
        snapshot = jobs._event_snapshot()  # unchanged authoritative unsupported-layout/error path
    for rid, projection in heads.items():
        if jobs._read_job(rid, snapshot) != projection:
            raise AuthorityChanged('Request authority changed or projection trails its authoritative native head')
    if (not all(_same_directory(path, value) for path, value in directories.items())
            or not all(_same_witness(path, value) for path, value in files.items())):
        raise AuthorityChanged('Request authority changed during its authoritative native head verification')
    proxy = _ReadOnlyHeads(jobs, heads)
    if authorize is None:
        from services.worker_pool_planning import authorize
    try:
        with catalog_reads(broker.root) as reads:
            result = authorize(proxy, task, descriptor)
    except CatalogChanged as exc:
        immutable_unchanged = (all(_same_signature(path, value) for path, value in reads.files.items()
                                  if str(path) not in mutable)
            and all(_same_signature(path, state[0]) for (path, _), state in reads.listings.items())
            and all(_same_witness(path, value) for path, value in files.items() if path not in mutable))
        if (immutable_unchanged
                and (not all(_same_witness(path, files[path]) for path in mutable)
                     or not all(_same_directory(path, value) for path, value in directories.items()))):
            raise AuthorityChanged('Request authority changed during outside-fence verification') from exc
        raise PoolConflict('Immutable discovery/source authority changed during verification') from exc
    _require(len(reads.files)+len(reads.listings)+len(files)+len(directories) <= MAX_WITNESSES,
             'Publication authority proof exceeds its metadata witness budget')
    bound = {key: deepcopy(task[key]) for key in ('id','kind','artifact_key','attempt_id','body')}
    wanted = deepcopy(descriptor)

    def checked(current, desc):
        _require(all(current.get(key) == value for key, value in bound.items()) and desc == wanted,
                 'Publication authority proof belongs to another task/descriptor')
        # Exact selected immutable records must retain their proof. A job head
        # can legitimately advance/cancel; that typed race is distinct from
        # changed scientific evidence. Directory generations suffice to detect
        # membership changes without repeating glob scans inside the fence.
        _require(all(_same_signature(path, value) for path, value in reads.files.items()
                         if str(path) not in mutable)
                 and all(_same_signature(path, state[0]) for (path, _), state in reads.listings.items())
                 and all(_same_witness(path, value) for path, value in files.items() if path not in mutable),
                 'Immutable discovery/source authority changed; published evidence requires review')
        if (not all(_same_witness(path, files[path]) for path in mutable)
                or not all(_same_directory(path, value) for path, value in directories.items())):
            raise AuthorityChanged('Request authority changed; obtain a new outside-fence proof')
        return result
    # Check both sides of the expensive native policy verification.
    checked(task, descriptor)
    checked.request_ids = tuple(request_ids)
    checked.witness_count = len(reads.files)+len(reads.listings)+len(files)+len(directories)
    return checked
