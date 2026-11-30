"""Witnessed metadata routing shared by compatible native submissions.

Routing selects candidate paths only. Native resolution independently validates
the selected manifests, definitions and closure. No observations or P2 labels are
decoded here. All feature/Target publishers use the existing exclusive publication
locks; intake holds their shared counterparts before taking research-writer.
"""
from contextlib import ExitStack, contextmanager
import fcntl
from pathlib import Path
import threading

from data.catalog_reads import catalog_glob, catalog_reads
from research.contracts import ResearchBlocked
from research.performance import counter, measure


MAX_ROUTE_ENTRIES = 250_000


@contextmanager
def publication_snapshot(root):
    """Lock order: Feature publication, Target publication, research-writer.

    Never wait for either publication lock while holding research-writer or a
    pool claim/commit guard. File locks are local filesystem coordination only.
    """
    root = Path(root).resolve()
    with ExitStack() as stack:
        for name in ('feature-store-publication.lock', 'target-store-publication.lock'):
            path = root / 'storage/temporary' / name
            if path.is_symlink():
                raise ValueError('Publication guard must be an ordinary file')
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = stack.enter_context(path.open('a+b'))
            with measure('intake.catalogue_snapshot_wait'):
                fcntl.flock(handle, fcntl.LOCK_SH)
            stack.callback(fcntl.flock, handle, fcntl.LOCK_UN)
        yield


class IntakeRouting:
    """One bounded, witnessed routing snapshot per intake service instance."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.routes = None
        self.guard = threading.RLock()

    @contextmanager
    def prepare(self, jobs, intent, implementation):
        from research.store import lock

        if jobs.root != self.root:
            raise ValueError('Intake routing belongs to a different workspace')
        # Initialise the ordinary writer guard before capturing metadata. On a
        # fresh store its creation changes a catalog-directory witness. This is
        # lock setup only; no request or scientific record is created here.
        with lock(self.root, 'research-writer'):
            pass
        # Serialize this instance's snapshot refresh, never workers' computation.
        with self.guard, publication_snapshot(self.root):
            try:
                packet, read_set = self._resolve(jobs, intent, implementation)
            except (ValueError, KeyError, TypeError, OSError) as error:
                # A concurrent duplicate must still return its original durable
                # receipt even if its now-unneeded metadata preflight failed.
                yield None, None, error
                return
            yield packet, read_set, None

    def _resolve(self, jobs, intent, implementation):
        from research.inputs import feature_manifest_routes
        from runtime.experiment_identity import freeze

        with measure('intake.routing_refresh'):
            with measure('intake.feature_manifest_prefetch'):
                routes = feature_manifest_routes(self.root, self.routes)
            if len(routes) > MAX_ROUTE_ENTRIES:
                raise ResearchBlocked([{'code': 'INTAKE_ROUTING_CAPACITY',
                    'message': 'Feature routing exceeds the configured metadata bound.'}])
            counter('intake.routing.entries', len(routes))
            counter('intake.routing.snapshot_reuses', int(self.routes is not None))
            self.routes = routes
            index = {}
            for candidate, (_, owner) in routes.items():
                if isinstance(owner, str):
                    index.setdefault(owner, []).append(candidate)
            # Capture only this native plan's metadata dependencies, not the full
            # routing refresh. Shared publication guards keep that inventory fixed.
            with catalog_reads(self.root) as read_set:
                tuple(catalog_glob(self.root / 'config', '*.json'))
                with measure('intake.freeze_metadata'):
                    packet = freeze(jobs, intent, implementation, feature_manifest_index=index)
            return packet, read_set


def recheck(read_set):
    """Bounded selected-dependency check immediately before native acceptance."""
    if read_set is not None:
        with measure('intake.metadata_acceptance_recheck'):
            if not read_set.unchanged():
                from data.catalog_reads import _signature, _listing
                changed = []
                for path, expected in read_set.files.items():
                    try:
                        same = _signature(path) == expected
                    except OSError:
                        same = False
                    if not same:
                        changed.append(str(path.relative_to(read_set.root)))
                    if len(changed) == 8:
                        break
                for (path, pattern), expected in read_set.listings.items():
                    if len(changed) == 8:
                        break
                    if _listing(path, pattern) != expected:
                        changed.append(str(path.relative_to(read_set.root)) + '/' + pattern)
                raise ResearchBlocked([{'code': 'INPUT_METADATA_CHANGED',
                    'message': 'Frozen input metadata changed before acceptance (' + ', '.join(changed)
                        + '); retry the same request ID.', 'changed_paths': changed}])
