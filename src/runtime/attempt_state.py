"""Verified state owned by one invocation of the existing exclusive executor.

Events remain authority. Fixed-path witnesses only detect changes; a changed
witness requires replay, never acceptance of an unverified projection.
"""
from copy import deepcopy
import os
import stat

from research.contracts import ResearchConflict, canonical, digest, request_id
from research.performance import measure, counter
from research.store import install_bytes, lock, read_json


class OwnershipLost(Exception):
    """Stop this invocation without publishing from its stale exception handler."""


class AttemptCancelled(Exception):
    pass


WORKER_FIELDS = frozenset(('status', 'stage', 'message', 'blockers', 'progress',
    'horizons', 'results', 'mode', 'plan', 'shared_inputs_wait', 'shared_inputs_ready',
    'shared_input_receipts', 'shared_followup_authorization'))
FINISHED = frozenset(('waiting_for_inputs', 'succeeded', 'failed', 'blocked', 'cancelled'))
MAX_CONTROL_EVENTS = 8
MAX_ATTEMPT_ENTRIES = 4096


def signature(path):
    try:
        value = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(value.st_mode):
        raise OwnershipLost('Owned execution path became a symbolic link')
    return (value.st_dev, value.st_ino, value.st_mode, value.st_size,
            value.st_mtime_ns, value.st_ctime_ns)


class OwnedAttempt:
    """Caller holds research-executor; publications also hold research-writer."""

    def __init__(self, jobs, job, submission):
        self.jobs = jobs
        self.job = deepcopy(job)
        self.submission = deepcopy(submission)
        self.rid = request_id(job['request_id'])
        self.attempt = request_id(job['attempt_id'])
        sha = job['event_sha256']
        if (submission['request_id'] != self.rid or not isinstance(sha,str)
                or len(sha)!=64 or any(c not in '0123456789abcdef' for c in sha)):
            raise OwnershipLost('Invalid owned execution identity')
        self.valid = True
        self.submission_path = jobs.root / 'storage/catalog/submissions' / (self.rid + '.json')
        self.projection_path = jobs.root / 'storage/catalog/operations/jobs' / (self.rid + '.json')
        self.incident_path = jobs._incident_path(self.submission_path)
        self.directory = jobs.root / 'storage/catalog/attempts' / self.attempt / 'events'
        self.witness = None
        self.known_events = self._event_names()
        if self.incident_path.exists():
            raise OwnershipLost('Submission was quarantined')
        self._repair_projection()
        self._accept(job)

    def _paths(self):
        return (self.submission_path, self.projection_path,
                self.directory.parent, self.directory,
                self.directory / ('RESEVENT_' + self.job['event_sha256'] + '.json'),
                self.incident_path)

    def _probe(self):
        with measure('attempt.head_probe'):
            counter('attempt.head_paths', 6)
            return tuple(signature(p) for p in self._paths())

    def _event_names(self):
        # Only the selected attempt, with a hard bound. Never discover archives.
        names=set()
        with os.scandir(self.directory) as entries:
            for index,entry in enumerate(entries):
                if index>=MAX_ATTEMPT_ENTRIES:
                    return None
                if entry.name.startswith('RESEVENT_') and entry.name.endswith('.json'):
                    if not entry.is_file(follow_symlinks=False):return None
                    names.add(entry.name)
        return names

    def _repair_projection(self):
        path = self.projection_path
        signature(path)
        expected = canonical(self.job) + b'\n'
        if not path.is_file() or path.read_bytes() != expected:
            install_bytes(path, expected, mutable=True)

    def _accept(self, job):
        self.job = deepcopy(job)
        before = self._probe()
        projection = read_json(self.projection_path)
        event = read_json(self.directory / ('RESEVENT_' + job['event_sha256'] + '.json'))
        expected = dict(event['job'], sequence=event['sequence'], event_sha256=digest(event))
        if (projection != job or expected != job or event['request_id'] != self.rid
                or event['job']['attempt_id'] != self.attempt or before != self._probe()
                or before[-1] is not None):
            raise OwnershipLost('Owned execution head could not be established')
        self.witness = before

    def _reconcile(self):
        """Exceptional path only; caller holds the writer lock."""
        with measure('attempt.reconciliation'):
            counter('attempt.reconciliations')
            original = self.jobs._submission(self.rid)
            if original != self.submission or self._paths()[-1].exists():
                raise OwnershipLost('Owned submission changed or was quarantined')
            events = self.jobs._events(self.rid)
            sequence = self.job['sequence']
            if len(events) <= sequence or digest(events[sequence]) != self.job['event_sha256']:
                raise OwnershipLost('Verified execution prefix changed')
            event = events[-1]
            latest = dict(event['job'], sequence=event['sequence'], event_sha256=digest(event))
            if latest['attempt_id'] != self.attempt:
                raise OwnershipLost('Another execution attempt owns this job')
            if latest != self.job:
                # Cancellation is the only concurrent mutation of running work.
                ignored = {'sequence', 'event_sha256', 'updated_at', 'message', 'cancel_requested'}
                same = {k:v for k,v in latest.items() if k not in ignored} == {
                    k:v for k,v in self.job.items() if k not in ignored}
                if not same or not latest.get('cancel_requested'):
                    raise OwnershipLost('Unexpected execution transition; re-claim required')
            self.job = latest
            self._repair_projection()
            self.known_events = self._event_names()
            self._accept(latest)

    def _control_update(self):
        """Verify ordinary concurrent cancellation against the known prefix."""
        with measure('attempt.control_verification'):
            before=self._probe()
            if (self.known_events is None or before[0]!=self.witness[0]
                    or before[2]!=self.witness[2] or before[4:]!=self.witness[4:]
                    or before[3] is None or before[3][:3]!=self.witness[3][:3]):
                return False
            latest=read_json(self.projection_path)
            if latest.get('attempt_id')!=self.attempt:return False
            delta=latest.get('sequence',-1)-self.job['sequence']
            if not 1<=delta<=MAX_CONTROL_EVENTS:return False
            sha=latest.get('event_sha256');sequence=latest['sequence'];new_names=set()
            ignored={'sequence','event_sha256','updated_at','message','cancel_requested'}
            fixed={k:v for k,v in self.job.items() if k not in ignored}
            for _ in range(delta):
                if not isinstance(sha,str) or len(sha)!=64 or any(c not in '0123456789abcdef' for c in sha):return False
                name='RESEVENT_'+sha+'.json';path=self.directory/name
                signature(path)
                event=read_json(path)
                job=dict(event['job'],sequence=event['sequence'],event_sha256=digest(event))
                if (digest(event)!=sha or event['request_id']!=self.rid
                        or event['sequence']!=sequence or not job.get('cancel_requested')
                        or {k:v for k,v in job.items() if k not in ignored}!=fixed):
                    return False
                if sequence==latest['sequence'] and job!=latest:return False
                new_names.add(name);sha=event['previous'];sequence-=1
            if sha!=self.job['event_sha256'] or sequence!=self.job['sequence']:return False
            names=self._event_names()
            if names!=self.known_events|new_names or before!=self._probe():return False
            self._accept(latest)
            self.known_events=names
            counter('attempt.external_controls_verified',delta)
            return True

    def _current_locked(self):
        if not self.valid:
            raise OwnershipLost('Execution ownership has ended')
        if self._probe() != self.witness:
            try:
                try:controlled=self._control_update()
                except (OSError,ValueError,KeyError,TypeError,OwnershipLost):controlled=False
                if not controlled:self._reconcile()
            except Exception as exc:
                self.valid = False
                raise OwnershipLost('Execution head requires recovery') from exc
        return deepcopy(self.job)

    def current(self):
        with measure('attempt.control_check'):
            if not self.valid:
                raise OwnershipLost('Execution ownership has ended')
            # No lock or history discovery on unchanged control checks. Atomic
            # publication plus two witness collections rejects racing writers.
            if self._probe() == self.witness and self._probe() == self.witness:
                return deepcopy(self.job)
            with lock(self.jobs.root, 'research-writer'):
                return self._current_locked()

    def transition(self, mutate, *, allow_cancel=False):
        with lock(self.jobs.root, 'research-writer'), measure('attempt.transition'):
            previous = self._current_locked()
            if previous.get('cancel_requested') and not allow_cancel:
                raise AttemptCancelled()
            updated = deepcopy(previous)
            mutate(updated)
            changed = {k for k in previous.keys() | updated.keys()
                       if previous.get(k) != updated.get(k)}
            if changed - WORKER_FIELDS:
                raise ResearchConflict('Worker transition changed non-owned fields')
            try:
                # _save preserves event-before-projection fsync/atomic ordering.
                # Never advance memory after an ambiguous/partial publication.
                published = self.jobs._save(updated, verified_tail=(
                    previous['sequence'], previous['event_sha256']))
                self._accept(published)
                if self.known_events is not None:
                    self.known_events.add('RESEVENT_'+published['event_sha256']+'.json')
            except Exception as exc:
                self.valid = False
                raise OwnershipLost('Execution publication requires recovery') from exc
            if published['status'] in FINISHED:
                self.valid = False
            return deepcopy(published)
