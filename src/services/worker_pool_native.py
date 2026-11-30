"""Native phase adapters for the coordinator-owned fenced publication path."""
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import threading
import uuid
import zlib

from research.contracts import canonical, digest, ref, ResearchError, DISCOVERY_DIRECTION
from research.store import (ResearchStore, record_value, artifact_value, FOLDERS,
                            inside, lock)
from runtime.research_jobs import ResearchJobs, Cancelled
from runtime.worker_pool_registry import PoolConflict


def job_checkpoint(job):
    return {key: job[key] for key in ('attempt_id', 'sequence', 'event_sha256')}


def next_checkpoint(task, job=None):
    previous = task.get('checkpoint') or {}
    return {'operation_sequence': previous.get('operation_sequence', 0) + 1,
            'job': job_checkpoint(job) if job is not None else previous.get('job')}


class WorkerChannel:
    """One task-local control state; no process-global admission/random state."""
    def __init__(self, rpc, staging, *, budget=None):
        self.rpc, self.staging = rpc, Path(staging).resolve()
        self.checkpoint = None; self.budget = budget; self._owned = {}

    def call(self, operation, payload=None):
        value = dict(payload or {})
        if operation not in ('job_snapshot', 'check_cancel', 'renew'):
            value['expected_checkpoint'] = deepcopy(self.checkpoint)
        result = self.rpc.call(operation, value)
        acknowledgement = result.get('acknowledgement', result) if isinstance(result, dict) else result
        if isinstance(acknowledgement, dict) and 'checkpoint' in acknowledgement:
            self.checkpoint = deepcopy(acknowledgement['checkpoint'])
        if operation == 'publish_files':
            # Only our native files are charged here. Shared Writer removes its
            # own accepted tree and releases its separately reserved credits.
            for member in value.get('files', []):
                path = member['source']; size = self._owned.pop(path, None)
                if size is not None:
                    Path(path).unlink()
                    if self.budget: self.budget.release(size)
        return acknowledgement

    def stage(self, relative, data, *, area='research', mode=0o600):
        if not isinstance(data, bytes): raise TypeError('Native publication requires exact bytes')
        if self.budget: self.budget.reserve(len(data))
        path = self.staging/(uuid.uuid4().hex + '.proposal')
        with path.open('xb') as stream:
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
        self._owned[str(path)] = len(data)
        return {'source': str(path), 'destination': relative, 'area': area,
                'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data), 'mode': mode}

    def publish(self, relative, data, *, metadata, mode=0o600):
        member = self.stage(relative, data, mode=mode)
        return self.call('publish_files', {'files': [member], 'metadata': metadata})


class RPCResearchStore(ResearchStore):
    """Original native constructors/readers; all publication goes to the broker."""
    def __init__(self, root, channel):
        super().__init__(root); self.channel = channel

    def put(self, kind, key, body):
        value = record_value(kind, key, body)
        relative = self.path(kind, value['id']).relative_to(self.root).as_posix()
        self.channel.publish(relative, canonical(value) + b'\n',
                             metadata={'native_kind': 'research_record', 'record_kind': kind})
        return value

    def payload(self, role, value):
        data = canonical(value) + b'\n'; sha = hashlib.sha256(data).hexdigest()
        self.channel.publish(f'storage/payloads/sha256/{sha[:2]}/{sha}.json', data,
                             metadata={'native_kind': 'research_payload'})
        return {'role': role, 'blob_sha256': sha, 'format': 'json', 'byte_count': len(data)}

    def artifact(self, key, values):
        members = [self.payload(role, value) for role, value in sorted(values.items())]
        value = artifact_value(key, members)
        self.channel.publish('storage/catalog/trial_artifacts/' + value['id'] + '/manifest.json',
                             canonical(value) + b'\n', metadata={'native_kind': 'research_artifact'})
        return value


class RPCResearchJobs(ResearchJobs):
    """Read-only consumer: state, exposure and science are coordinator proposals."""
    def __init__(self, root, channel, *, prepared_reader, views, adapter=None, kernels=None):
        super().__init__(root, adapter=adapter or PoolInputAdapter(channel), kernels=kernels)
        self.channel = channel; self.store = RPCResearchStore(root, channel)
        self.views = deepcopy(views); self.prepared_reader = prepared_reader
        self.original = None

    def _execution_read_guard(self): return nullcontext()

    def _read_job(self, rid, snapshot=None):
        value = self.channel.call('job_snapshot', {'request_id': rid})
        self.original = value['submission']
        return value['job']

    def _submission(self, rid):
        if self.original is None: self._read_job(rid)
        if self.original['request_id'] != rid: raise PoolConflict('Worker crossed its request boundary')
        return deepcopy(self.original)

    def _update(self, rid, **changes):
        return self.channel.call('update', {'request_id': rid, 'changes': changes})['job']

    def _horizon(self, rid, horizon, **changes):
        return self.channel.call('horizon', {'request_id': rid, 'horizon': horizon, 'changes': changes})

    def _record_access(self, rid, plan, phase, horizon, *, direction_binding=None):
        return self.channel.call('sample_access', {'request_id': rid, 'plan': plan,
            'phase': phase, 'horizon': horizon, 'direction_binding': direction_binding})

    def _cancelled(self, rid):
        return self.channel.call('check_cancel', {'request_id': rid})['cancelled']

    def _check(self, rid):
        if self._cancelled(rid): raise Cancelled()

    def _diagnostic(self, code, **context):
        # Private operational output is never mistaken for scientific authority.
        self.channel.stage('private-diagnostic', canonical({'code': code, 'context': context}) + b'\n')

    def _pool_prepare(self, plan, phase, horizon, admission):
        return self.prepared_reader(plan, phase, horizon, admission)

    def _pool_missing_input(self, error, plan, phase, admission):
        from data.shared_inputs import InvalidInput
        raise InvalidInput('A claimed READY input disappeared; inspect instead of rebuilding inside a consumer') from error

    def _require_shared_inputs(self, rid, plan, phase, horizons, admission=None):
        from data.shared_inputs import store, targets, InvalidInput
        families = None
        if phase == 'P2':
            family = (admission or {}).get('target_family', 'price_return')
            families = ('price_return', 'total_return') if family == 'total_return' else ('price_return',)
        for requirement in targets.requirements(plan, phase, horizons, families=families):
            matches = [view for view in self.views if view['inputs']['requirement'] == requirement
                       and view['inputs']['request_id'] == rid and view['inputs']['plan_id'] == plan['plan_id']]
            if len(matches) != 1: raise InvalidInput('Consumer lacks its exact frozen Target view')
            targets._authorize(self.root, requirement, plan=plan, request_id=rid, admission=admission)
            store.open_artifact(self.root, matches[0])


class PoolInputAdapter:
    """Exact native loads with the claimed phase's verified source foundation."""
    def __init__(self, channel): self.channel = channel

    def resolve_plan(self, *args, **kwargs):
        raise PoolConflict('A pool phase cannot resolve a new unfrozen plan')

    def prepare_phase(self, *args, **kwargs):
        raise PoolConflict('A consumer cannot materialize missing Features inline')

    def load_phase(self, root, plan, prepared, phase, horizon, admission=None):
        from data.shared_inputs import series, current
        from research import inputs
        context = current(root)
        from services.worker_pool_feature_reads import read_guard
        with read_guard(root),series.source_context(root, plan, phase, horizon, request_id=context.request_id, admission=admission):
            return inputs.load_phase(root, plan, prepared, phase, horizon, admission=admission)


class NativeBroker:
    """Trusted bounded control adapter. It never reconstructs inputs or fits models."""
    def __init__(self, jobs, registry, broker, *, shared_authorize=None):
        self.jobs, self.registry, self.broker = jobs, registry, broker
        self.root = jobs.root; self.shared_authorize = shared_authorize
        self._local = threading.local()
        from runtime.research_jobs import implementation
        self.implementation = implementation()

    def _research(self, task, payload=None):
        from runtime.input_preparation import _job_evidence
        if task['kind'] != 'research': raise PoolConflict('Operation requires a research phase claim')
        original, job = _job_evidence(self.root, task['request_id'])
        if (job['attempt_id'] != task['attempt_id'] or
                original['record_sha256'] != task['body']['submission_sha256'] or
                (payload or {}).get('request_id', task['request_id']) != task['request_id']):
            raise PoolConflict('Phase claim differs from its immutable request/attempt')
        if (original['implementation'] != self.implementation or original.get('execution_compatibility')
                or original.get('p2_followup') or task['phase'] not in ('P1', 'P2')):
            raise PoolConflict('Pool phase cannot replace an original or incompatible executor')
        return original, job

    def _uncancelled(self, task):
        self._recheck_publication_heads()
        if task['kind'] == 'research':
            _, job = self._research(task)
            if job.get('cancel_requested') or job['status'] == 'cancelled':
                raise PoolConflict('Request was cancelled before publication')
            return job

    def _authoritative_head(self, rid, job):
        """Verify latest native event authority before a publication fence.

        The requesting projection alone cannot reveal an event installed just
        before its projection update was interrupted. Directory witnesses close
        that gap without scanning event history inside the serial fence.
        """
        if not isinstance(self.jobs, ResearchJobs):
            return {}  # Standalone Feature adapter fixtures have no job ledger.
        from runtime.worker_pool_broker import witness
        from services.worker_pool_mutations import _directory_witness
        events = self.root/'storage/catalog/attempts'/job['attempt_id']/'events'
        if events.is_symlink() or not events.is_dir():
            raise PoolConflict('Native event directory is unavailable or unsafe')
        projection = self.jobs._job_path(rid)
        proof = {'files': {str(projection): witness(projection)},
                 'directories': {str(events): _directory_witness(events)}}
        if self.jobs._read_job(rid) != job:
            raise PoolConflict('Native event head requires reconciliation before new scientific publication')
        self._recheck_publication_heads(proof)
        return proof

    def _recheck_publication_heads(self, proof=None):
        from services.worker_pool_phase import recheck
        from services.worker_pool_mutations import _directory_witness
        if proof is None:
            reads = getattr(self._local, 'publication_reads', None)
            if reads is not None: reads.recheck()
        proof = getattr(self._local, 'publication_heads', {}) if proof is None else proof
        recheck(proof.get('files', {}))
        if any(_directory_witness(path) != expected for path, expected in proof.get('directories', {}).items()):
            raise PoolConflict('Native event directory changed before scientific publication')

    def _writer(self): return lock(self.root, 'research-writer')

    def _shared_authorizer(self, task, descriptor):
        if isinstance(self.jobs, ResearchJobs):
            from services.worker_pool_authority import publication_authorizer
            return publication_authorizer(self, task, descriptor)
        # In-process store adapter fixtures supply their own trusted authority;
        # production always uses the native job ledger and planner policy above.
        return self.shared_authorize

    @contextmanager
    def _retirement_guard(self, proposal, task):
        # Already committed bytes can be partly retired after a lost reply.
        # Keep native readers out while removing temporary hardlink aliases;
        # retirement never needs to reopen or rebuild a Feature lineage index.
        if proposal.get('metadata', {}).get('native_kind') in ('feature_bytes', 'feature_lineage_pack'):
            from data.feature_store import FeatureStore
            with FeatureStore(self.root).writer(), self._writer(): yield
        else:
            with self._writer(): yield

    @contextmanager
    def _feature_writer(self):
        from data.feature_store import FeatureStore
        with FeatureStore(self.root).writer():
            # Resolve/rebuild the derived locator before the research writer or
            # ownership fence is held. Only bounded index appends remain in ack.
            if getattr(self._local, 'feature_pack', None) is not None:
                self._prepare_pack_index(self._local.feature_pack)
            with self._writer():
                yield

    def _feature_authority(self, task):
        from services.worker_pool_features import FEATURE
        from services.worker_pool_planning import select_feature_authority
        if task['kind'] != 'preparation' or task['body']['descriptor']['kind'] != FEATURE:
            raise PoolConflict('Feature bytes require their own preparation claim')
        return select_feature_authority(self.root, task)

    def _validate_feature_files(self, proposal, task):
        from data.alfred_onboarding import strict_json
        from data.feature_store import FeatureStore, record_path
        from data.transformations.identity import canonical_bytes, digest as data_digest, reference
        from data import lineage_packs
        for key in ('feature_pack', 'pack_generation'):
            self._local.__dict__.pop(key, None)
        authority = self._feature_authority(task); plan = authority['plan']
        from runtime.input_preparation import _job_evidence
        _, job = _job_evidence(self.root, authority['request_id'])
        self._local.publication_heads = self._authoritative_head(authority['request_id'], job)
        features = [member['feature'] for member in plan['members']]
        kind = proposal['metadata']['native_kind']; references = []
        if kind == 'feature_lineage_pack':
            if len(proposal['files']) != 2: raise PoolConflict('A Feature pack needs its payload and immutable catalog')
            if any(member['area'] != 'research' for member in proposal['files']):
                raise PoolConflict('Feature lineage pack publication area differs')
            catalog_member = next((m for m in proposal['files'] if m['destination'].startswith(lineage_packs.CATALOG + '/')), None)
            if catalog_member is None: raise PoolConflict('Missing native pack catalog')
            raw_catalog = Path(catalog_member['sealed_path']).read_bytes(); catalog = strict_json(raw_catalog)
            pack_id = data_digest(catalog)
            if (canonical_bytes(catalog) + b'\n' != raw_catalog or pack_id != proposal['metadata']['pack_id']
                    or catalog_member['destination'] != f'{lineage_packs.CATALOG}/{pack_id}.json'
                    or catalog['format'] != 'fx_row_lineage_pack_v1'):
                raise PoolConflict('Native pack catalog identity differs')
            member = catalog['payload']; sha = member['blob_sha256']
            blob = next((m for m in proposal['files'] if m['destination'] == f'storage/payloads/sha256/{sha[:2]}/{sha}.bin'), None)
            if blob is None: raise PoolConflict('Native pack payload is missing')
            compressed = Path(blob['sealed_path']).read_bytes(); decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            raw = decoder.decompress(compressed, lineage_packs.MAX_BYTES + 1)
            if (len(raw) > lineage_packs.MAX_BYTES or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
                    or hashlib.sha256(raw).hexdigest() != catalog['raw_sha256'] or len(raw) != catalog['raw_bytes']):
                raise PoolConflict('Native pack decompression/hash exceeds its bound')
            rows = [strict_json(line) for line in raw.splitlines()]
            if not 0 < len(rows) <= lineage_packs.MAX_ROWS or member['row_count'] != len(rows):
                raise PoolConflict('Native pack row count differs')
            for row in rows:
                lineage_packs.validate_record(row)
                if row.get('body', {}).get('operation') not in features:
                    raise PoolConflict('Feature lineage belongs to another frozen recipe')
            if ([reference(row) for row in rows] != catalog['references']
                    or b''.join(canonical_bytes(row) + b'\n' for row in rows) != raw):
                raise PoolConflict('Native pack references/canonical rows differ')
            self._local.feature_pack = {'catalog': catalog, 'pack_id': pack_id, 'rows': rows}
            return {'native_kind': kind, 'pack_id': pack_id, 'references': catalog['references']}
        if kind != 'feature_bytes': raise PoolConflict('Unknown Feature publication representation')
        for member in proposal['files']:
            path = member['destination']; raw = Path(member['sealed_path']).read_bytes()
            if member['area'] != 'research': raise PoolConflict('Feature publication area differs')
            if path.startswith('storage/payloads/sha256/'):
                sha = hashlib.sha256(raw).hexdigest()
                if Path(path).name.split('.')[0] != sha or Path(path).parent.name != sha[:2]:
                    raise PoolConflict('Feature payload address differs')
                references.append({'blob_sha256': sha, 'byte_count': len(raw)})
                continue
            value = strict_json(raw); FeatureStore(self.root)._validate(value)
            if (not path.startswith(('storage/catalog/feature_store/', 'storage/catalog/lineage/',
                    'storage/catalog/implementations/', 'storage/catalog/signal_library/entries/'))
                    or record_path(value) != path or canonical_bytes(value) + b'\n' != raw):
                raise PoolConflict('Feature producer cannot change source definitions or unrelated catalogs')
            if value['record_type'] == 'materialization_manifest':
                key = value['input_key']; period = task['body']['descriptor']['inputs']['period']
                matches = [member for member in plan['members'] if member['feature'] == value['definition']]
                if (len(matches) != 1 or key['source_snapshots'] != [matches[0]['price_snapshot']]
                        or key['knowledge_cutoff'] != plan['knowledge_cutoff'] or key['batch_policy'] != plan['batch_policy']
                        or not period['start_inclusive'] <= key['period']['start_inclusive'] <= key['period']['end_inclusive'] < period['end_exclusive']):
                    raise PoolConflict('Feature materialization changes its frozen source/period')
            if value['record_type'] == 'signal_library_entry' and value['feature'] not in features:
                raise PoolConflict('Feature entry belongs to another recipe')
            if value['record_type'] == 'fx_feature_lineage_record' and value['body']['operation'] not in features:
                raise PoolConflict('Loose Feature lineage belongs to another recipe')
            references.append(reference(value))
        return {'native_kind': kind, 'references': references}

    def _acknowledge_feature(self, proposal, task, installed):
        self._recheck_publication_heads()
        self._feature_authority(task)
        if proposal['metadata']['native_kind'] == 'feature_lineage_pack':
            self._append_pack_index(self._local.feature_pack)
        return {'checkpoint': next_checkpoint(task), 'native': proposal['validated']}

    def _prepare_pack_index(self, pack):
        from contextlib import closing
        import sqlite3
        from data import lineage_packs
        from data.feature_store import FeatureStore
        from data.alfred_onboarding import strict_json, stable_read
        from data.transformations.identity import reference
        store = FeatureStore(self.root)
        directory = store.path(lineage_packs.CATALOG)
        directory.mkdir(parents=True, exist_ok=True)
        with lineage_packs._locked(store):
            index = store.path(lineage_packs.INDEX)
            current = lineage_packs._generation(store)
            try:
                with closing(sqlite3.connect(index.as_uri() + '?mode=ro', uri=True)) as db:
                    if db.execute('SELECT generation FROM metadata').fetchall() != [(current,)]:
                        raise sqlite3.DatabaseError('stale locator')
            except sqlite3.Error:
                lineage_packs._rebuild_locked(store)
            with closing(sqlite3.connect(index.as_uri() + '?mode=ro', uri=True)) as db:
                for row in pack['rows']:
                    binding = reference(row)
                    loose = store.path(f"storage/catalog/lineage/{row['id']}/manifest.json")
                    if loose.exists() and strict_json(stable_read(loose)) != row:
                        raise PoolConflict('Conflicting loose Feature lineage')
                    old = db.execute('SELECT hash FROM records WHERE id=? AND version=?',
                                     (binding['id'], binding['version'])).fetchone()
                    if old and old != (binding['content_sha256'],):
                        raise PoolConflict('Conflicting indexed Feature lineage')
            self._local.pack_generation = current

    def _append_pack_index(self, pack):
        """Index-only native acknowledgement; never recompress/publish a pack."""
        from contextlib import closing
        import sqlite3
        from data import lineage_packs
        from data.feature_store import FeatureStore
        store = FeatureStore(self.root)
        with lineage_packs._locked(store):
            with closing(sqlite3.connect(store.path(lineage_packs.INDEX).as_uri() + '?mode=rw', uri=True)) as db:
                current = db.execute('SELECT generation FROM metadata').fetchall()
                if current != [(self._local.pack_generation,)]:
                    raise PoolConflict('Feature locator changed after publication preflight')
                for binding in pack['catalog']['references']:
                    old = db.execute('SELECT hash FROM records WHERE id=? AND version=?',
                                     (binding['id'], binding['version'])).fetchone()
                    if old and old != (binding['content_sha256'],):
                        raise PoolConflict('Feature locator conflicts during acknowledgement')
                    db.execute('INSERT OR IGNORE INTO records VALUES (?,?,?,?)',
                        (binding['id'], binding['version'], binding['content_sha256'], pack['pack_id']))
                db.execute('DELETE FROM metadata')
                db.execute('INSERT INTO metadata VALUES (?)', (lineage_packs._generation(store),))
                db.commit()

    def _relations(self, original):
        from services.worker_pool_phase import relationship_map
        return relationship_map(original['frozen_plan'])

    def _relationship_context(self, original):
        from services.worker_pool_phase import RelationshipContext
        return RelationshipContext(original, lambda plan: self._relations(dict(original, frozen_plan=plan)))

    def _bound_record(self, kind, value, original, task, *, relationship_context=None):
        from research.schedule import period_for
        relations = (relationship_context.for_original(original) if relationship_context is not None
                     else self._relations(original))
        key, body = value['scientific_key'], value['body']
        def relationship(binding):
            match = relations.get(binding.get('id')) if isinstance(binding, dict) else None
            if match is None or ref(match[0]) != binding:
                raise PoolConflict('Scientific output belongs to another recipe/pair/horizon/Target')
            return match
        def trial(binding, stage):
            record = self.jobs.store.resolve('trial', binding)
            relationship(record['scientific_key']['relationship'])
            if record['body']['stage'] != stage: raise PoolConflict('Referenced trial stage differs')
            return record
        if kind == 'relationship':
            expected = relations.get(value['id'])
            if expected is None or value != expected[0]: raise PoolConflict('Relationship differs from frozen scope')
        elif kind == 'trial':
            relation, branch = relationship(key['relationship']); horizon = relation['body']['horizon']
            profile = original['research_spec']
            implementation = record_value('implementation', original['implementation'], original['implementation'])
            required = {'relationship', 'stage', 'horizon', 'research_spec', 'period', 'prepared', 'targets',
                        'implementation', 'input_digest', 'discovery_trial', 'discovery_effect'}
            if (set(key) not in (required, required | {'direction_binding'})
                    or key['stage'] != task['phase'] or body['stage'] != task['phase']
                    or key['horizon'] != horizon or key['period'] != period_for(branch, task['phase'], horizon)
                    or key['implementation'] != ref(implementation)
                    or key['research_spec'] != {'id': profile['id'], 'version': profile['version'], 'content_sha256': digest(profile)}
                    or key['targets'] != [{'instrument': member['instrument_id'], 'binding': member['targets'][str(horizon)]}
                                          for member in branch['members']]
                    or key['prepared']['phase'] != task['phase'] or key['prepared']['period'] != key['period']):
                raise PoolConflict('Trial changes its frozen inputs/spec/phase/executor')
            if task['phase'] == 'P2':
                first = trial(key['discovery_trial'], 'P1')
                if (first['scientific_key']['relationship'] != key['relationship'] or first['body']['admission'] != 'admitted'
                        or first['body']['metrics']['primary_effect'] != key['discovery_effect']):
                    raise PoolConflict('P2 trial lacks its exact originating discovery')
                from runtime.input_preparation import validate_admission
                canonical = validate_admission(self.root, original['frozen_plan'], horizon,
                    requirement_kind='total_target_phase' if relation['body']['target_family'] == 'total_return'
                        else 'spot_target_phase', request_id=task['request_id'],
                    admission={'plan_id': original['frozen_plan']['plan_id'], 'admitted_horizons': [horizon],
                               'target_family': relation['body']['target_family']})
                if original['intent']['expected_direction'] == DISCOVERY_DIRECTION:
                    from research.direction import discovery_binding
                    admission = self.jobs.store.find('admission', {'trial': ref(first)})
                    if (admission is None or key.get('direction_binding') != discovery_binding(first, admission)
                            or key['direction_binding']['direction'] != canonical['direction']):
                        raise PoolConflict('P2 trial changes its own discovery-selected direction')
            elif key['discovery_trial'] is not None or key['discovery_effect'] is not None or 'direction_binding' in key:
                raise PoolConflict('Discovery trial cannot import validation/discovery continuation state')
            exposure = self.jobs.store.resolve('exposure', body['exposure'])
            if (exposure['scientific_key'] != {'trial_key': digest(key)}
                    or exposure['body']['relationship'] != key['relationship']
                    or exposure['body']['stage'] != task['phase'] or exposure['body']['period'] != key['period']
                    or exposure['body']['classification'] != profile['exposure_classification']):
                raise PoolConflict('Trial exposure does not describe its exact phase/sample identity')
            for binding in body['artifact_manifests']:
                artifact = self.jobs.store.verify_artifact(binding)
                if artifact['scientific_key_sha256'] != digest(key):
                    raise PoolConflict('Trial artifact belongs to a different frozen calculation')
        elif kind == 'admission':
            first = trial(body['trial'], 'P1'); relationship(body['relationship'])
            if (key != {'trial': body['trial']} or body['decision'] != first['body']['admission']
                    or first['scientific_key']['relationship'] != body['relationship']
                    or body.get('evidence', {}) != first['body'].get('evidence', {})
                    or body.get('reason_codes', []) != first['body'].get('reason_codes', [])):
                raise PoolConflict('Admission does not describe its own P1 trial')
        elif kind == 'validation':
            first = trial(body['discovery_trial'], 'P1'); relationship(body['relationship'])
            if first['scientific_key']['relationship'] != body['relationship']:
                raise PoolConflict('Validation crosses relationships')
            if body.get('evaluation_trial') is not None:
                second = trial(body['evaluation_trial'], 'P2')
                if (task['phase'] != 'P2' or key != {'discovery': ref(first), 'evaluation': ref(second)}
                        or second['scientific_key']['discovery_trial'] != body['discovery_trial']
                        or second['scientific_key']['relationship'] != body['relationship']
                        or body['decision'] != second['body']['decision']
                        or body.get('reason_codes', []) != second['body'].get('reason_codes', [])
                        or body.get('evidence', {}) != second['body'].get('evidence', {})
                        or body.get('direction_binding') != second['scientific_key'].get('direction_binding')):
                    raise PoolConflict('Validation changes the originating P1 trial')
            else:
                effect = first['body']['metrics'].get('primary_effect')
                expected = original['intent']['expected_direction']
                if first['body']['admission'] != 'admitted':
                    raise PoolConflict('Validation precheck lacks admitted discovery')
                if expected == DISCOVERY_DIRECTION:
                    from research.direction import discovery_binding
                    admission = self.jobs.store.find('admission', {'trial': ref(first)})
                    unavailable = admission is not None and discovery_binding(first, admission) is None
                    precheck, decision, reason = 'missing_effect', 'UNRESOLVED', 'DISCOVERY_EFFECT_UNAVAILABLE'
                elif effect is not None and float(effect) * (1 if expected == 'POSITIVE' else -1) <= 0:
                    unavailable = True
                    precheck, decision, reason = 'direction', 'FAILED', 'DISCOVERY_EFFECT_CONTRADICTS_EXPECTED_DIRECTION'
                else:
                    unavailable = effect is None
                    precheck, decision, reason = 'missing_effect', 'UNRESOLVED', 'DISCOVERY_EFFECT_UNAVAILABLE'
                if (not unavailable or body['decision'] != decision or body.get('reason_codes') != [reason]
                        or key != {'discovery': ref(first), 'precheck': precheck, 'profile': digest(original['research_spec'])}):
                    raise PoolConflict('Validation precheck differs from the original discovery evidence')
        elif kind == 'link':
            if (key != body or set(body) != {'relationship', 'trial_results', 'admission_results', 'validation_results'}
                    or len(body['trial_results']) not in (1, 2) or len(body['admission_results']) != 1
                    or len(body['validation_results']) > 1):
                raise PoolConflict('Research link changes the native result shape')
            relationship(body['relationship'])
            trials = []
            for binding in body['trial_results']:
                record = self.jobs.store.resolve('trial', binding)
                if record['scientific_key']['relationship'] != body['relationship']:
                    raise PoolConflict('Research link crosses relationships')
                trials.append(record)
            if ([record['body']['stage'] for record in trials] != ['P1'] + (['P2'] if len(trials) == 2 else [])
                    or len(trials) == 2 and trials[1]['scientific_key']['discovery_trial'] != ref(trials[0])):
                raise PoolConflict('Research link changes its originating phase order')
            for name, field in (('admission', 'admission_results'), ('validation', 'validation_results')):
                for binding in body[field]:
                    record = self.jobs.store.resolve(name, binding)
                    if record['body']['relationship'] != body['relationship']:
                        raise PoolConflict('Decision link crosses relationships')
                    if name == 'admission' and record['body']['trial'] != ref(trials[0]):
                        raise PoolConflict('Admission link changes its originating P1 trial')
                    if name == 'validation' and (record['body']['discovery_trial'] != ref(trials[0])
                            or record['body']['evaluation_trial'] != (ref(trials[1]) if len(trials) == 2 else None)):
                        raise PoolConflict('Validation link changes its originating trials')
        elif kind == 'exposure':
            relation, branch = relationship(body['relationship'])
            if (set(key) != {'trial_key'} or body['stage'] != task['phase']
                    or body['period'] != period_for(branch, task['phase'], relation['body']['horizon'])
                    or body['classification'] != original['research_spec']['exposure_classification']):
                raise PoolConflict('Worker exposure changes its claimed sample scope')

    def _validate_mutation(self, operation, payload, task, intent_id=None, *, recovery=False):
        from services.worker_pool_mutations import validate
        return validate(self, operation, payload, task, intent_id=intent_id, recovery=recovery)

    def _mutate(self, operation, payload, task, intent_id, proof):
        from services.worker_pool_mutations import apply
        return apply(self, operation, payload, task, intent_id, proof)

    def _validate_files(self, proposal, task):
        from research.record_reads import operation
        self._local.__dict__.pop('publication_reads', None)
        with operation(self.root) as reads:
            value = self._validate_research_files(proposal, task)
        self._local.publication_reads = reads.proof
        return value

    def _validate_research_files(self, proposal, task):
        metadata = proposal['metadata']; kind = metadata.get('native_kind')
        if task['kind'] != 'research' or kind not in ('research_record', 'research_payload', 'research_artifact'):
            raise PoolConflict('Unqualified native publication role')
        original, job = self._research(task)
        self._local.publication_heads = self._authoritative_head(task['request_id'], job)
        references = []; relationship_context = None
        for member in proposal['files']:
            if member['area'] != 'research': raise PoolConflict('Wrong native publication area')
            path = member['destination']; data = Path(member['sealed_path']).read_bytes()
            if kind == 'research_payload':
                sha = hashlib.sha256(data).hexdigest()
                if path != f'storage/payloads/sha256/{sha[:2]}/{sha}.json': raise PoolConflict('Payload address differs')
                value = json.loads(data)
                if canonical(value) + b'\n' != data: raise PoolConflict('Noncanonical native payload')
                references.append({'blob_sha256': sha, 'byte_count': len(data)})
                continue
            value = json.loads(data)
            if canonical(value) + b'\n' != data: raise PoolConflict('Noncanonical native scientific record')
            if kind == 'research_artifact':
                expected = dict(value); expected.pop('id')
                if (set(value) != {'schema_version', 'record_type', 'version', 'scientific_key_sha256', 'members', 'id'}
                        or value['schema_version'] != '0.8.0' or value['record_type'] != 'research_artifact'
                        or value['version'] != '1.0.0' or value['id'] != 'ARTIFACT_' + digest(expected)
                        or path != 'storage/catalog/trial_artifacts/' + value['id'] + '/manifest.json'):
                    raise PoolConflict('Native artifact identity differs')
                roles = []
                for member in value['members']:
                    sha = member['blob_sha256']; roles.append(member['role'])
                    if (set(member) != {'role', 'blob_sha256', 'format', 'byte_count'} or member['format'] != 'json'
                            or len(sha) != 64 or any(c not in '0123456789abcdef' for c in sha)):
                        raise PoolConflict('Native artifact payload address differs')
                    from research.record_reads import reading
                    relative = f'storage/payloads/sha256/{sha[:2]}/{sha}.json'
                    with reading(self.root, self.root/relative):
                        blob = inside(self.root, relative).read_bytes()
                    if hashlib.sha256(blob).hexdigest() != sha or len(blob) != member['byte_count']:
                        raise PoolConflict('Native artifact payload is incomplete')
                if roles != sorted(set(roles)):
                    raise PoolConflict('Native artifact roles must be unique and ordered')
            else:
                record_kind = metadata['record_kind']
                if record_kind not in FOLDERS or record_value(record_kind, value['scientific_key'], value['body']) != value:
                    raise PoolConflict('Native record constructor differs')
                if self.jobs.store.path(record_kind, value['id']).relative_to(self.root).as_posix() != path:
                    raise PoolConflict('Native record destination differs')
                if record_kind == 'trial' and value['body']['stage'] != task['phase']:
                    raise PoolConflict('Trial phase differs from its claim')
                if record_kind == 'implementation' and (value['body'] != original['implementation']
                        or value['scientific_key'] != original['implementation']):
                    raise PoolConflict('Worker changed its accepted executor')
                if record_kind == 'plan' and (value['body'] != original['frozen_plan']
                        or value['scientific_key'] != original['frozen_plan']):
                    raise PoolConflict('Worker changed its accepted plan')
                if relationship_context is None: relationship_context = self._relationship_context(original)
                self._bound_record(record_kind, value, original, task, relationship_context=relationship_context)
            references.append(ref(value))
        return {'native_kind': kind, 'references': references}

    def handle(self, operation, payload, claim):
        task = self.registry.verify(claim)
        if operation in ('job_snapshot', 'check_cancel'):
            if task['kind'] == 'preparation' and operation == 'check_cancel':
                return {'checkpoint': task['checkpoint'], 'cancelled': False}
            original, job = self._research(task, payload)
            result = {'checkpoint': task['checkpoint'], 'cancelled': bool(job.get('cancel_requested') or job['status'] == 'cancelled')}
            if operation == 'job_snapshot': result.update(submission=original, job=job)
            return result
        if operation == 'renew': return self.registry.renew(claim)
        expected = payload.get('expected_checkpoint')
        if operation == 'publish_files':
            self._local.__dict__.pop('publication_reads', None)
            metadata = payload.get('metadata', {})
            if 'shared_descriptor' in metadata:
                from data.shared_inputs import store
                callbacks = store.proposal_callbacks(self.root, self.broker, payload,
                    authorize=self._shared_authorizer(task, metadata['shared_descriptor']))
                acknowledge = callbacks['acknowledge']
                def ack(proposal, current, installed):
                    return dict(acknowledge(proposal, current, installed), checkpoint=next_checkpoint(current))
                callbacks['acknowledge'] = ack
                callbacks.setdefault('publication_guard', self._writer)
                return self.broker.publish(claim, payload['files'], expected_checkpoint=expected,
                    metadata=metadata, atomic_tree=payload['atomic_tree'], **callbacks)
            if metadata.get('native_kind') in ('feature_bytes', 'feature_lineage_pack'):
                try:
                    return self.broker.publish(claim, payload['files'], expected_checkpoint=expected,
                        metadata=metadata, validate=self._validate_feature_files, acknowledge=self._acknowledge_feature,
                        publication_guard=self._feature_writer,
                        fenced_validate=lambda proposal, current: (self._uncancelled(current), self._feature_authority(current)))
                finally:
                    self._local.__dict__.pop('feature_rows', None)
                    self._local.__dict__.pop('feature_pack', None)
                    self._local.__dict__.pop('pack_generation', None)
                    self._local.__dict__.pop('publication_heads', None)
                    self._local.__dict__.pop('publication_reads', None)
            def acknowledge(proposal, current, installed):
                job = self._uncancelled(current)
                return {'checkpoint': next_checkpoint(current, job), 'native': proposal['validated']}
            try:
                return self.broker.publish(claim, payload['files'], expected_checkpoint=expected,
                    metadata=metadata, validate=self._validate_files, acknowledge=acknowledge,
                    publication_guard=self._writer, fenced_validate=lambda proposal, current: self._uncancelled(current))
            finally:
                self._local.__dict__.pop('publication_heads', None)
                self._local.__dict__.pop('publication_reads', None)
        if operation in ('update', 'horizon', 'sample_access', 'checkpoint'):
            from runtime.worker_pool_broker import mutation_id
            intent_id = mutation_id(claim, operation, payload, expected)
            proofs = {}
            def validate(op, value, current):
                proofs['current'] = self._validate_mutation(op, value, current, intent_id)
            def apply(op, value, current, accepted_intent):
                return self._mutate(op, value, current, accepted_intent, proofs['current'])
            return self.broker.execute(claim, operation, payload, expected_checkpoint=expected,
                callback=apply, validate=validate, publication_guard=self._writer)
        raise PoolConflict('Operation is not a native worker capability')

    def reconcile(self):
        """Recover only durable, previously accepted native commit intents.

        Validation and full scientific closure checks precede the publication
        fence. Replaying an accepted intent never invokes a statistical kernel
        or materializes missing inputs.
        """
        def validate(proposal, task):
            metadata = proposal['metadata']
            kind = metadata.get('native_kind')
            self._local.recovery_kind = kind
            self._local.__dict__.pop('publication_heads', None)
            self._local.__dict__.pop('publication_reads', None)
            if 'shared_descriptor' in metadata:
                from data.shared_inputs import store
                callbacks = store.proposal_callbacks(self.root, self.broker, proposal,
                    authorize=self._shared_authorizer(task, metadata['shared_descriptor']))
                self._local.recovery_shared = callbacks
                return callbacks['validate'](proposal, task)
            self._local.__dict__.pop('recovery_shared', None)
            if kind in ('feature_bytes', 'feature_lineage_pack'):
                return self._validate_feature_files(proposal, task)
            return self._validate_files(proposal, task)
        def fenced_validate(proposal, task):
            shared = getattr(self._local, 'recovery_shared', None)
            if shared is not None:
                return shared['fenced_validate'](proposal, task)
            if self._local.recovery_kind in ('feature_bytes', 'feature_lineage_pack'):
                self._uncancelled(task)
                return self._feature_authority(task)
            return self._uncancelled(task)
        def acknowledge(proposal, task, installed):
            shared = getattr(self._local, 'recovery_shared', None)
            if shared is not None:
                return dict(shared['acknowledge'](proposal, task, installed), checkpoint=next_checkpoint(task))
            if self._local.recovery_kind in ('feature_bytes', 'feature_lineage_pack'):
                return self._acknowledge_feature(proposal, task, installed)
            return {'checkpoint': next_checkpoint(task, self._uncancelled(task)), 'native': proposal['validated']}
        @contextmanager
        def guard():
            if getattr(self._local, 'recovery_kind', None) in ('feature_bytes', 'feature_lineage_pack'):
                with self._feature_writer(): yield
            else:
                with self._writer(): yield
        def mutation(operation, payload, task, intent_id):
            self._local.recovery_kind = None
            self._local.__dict__.pop('recovery_shared', None)
            self._local.__dict__.pop('publication_reads', None)
            return self._validate_mutation(operation, payload, task, intent_id, recovery=True)
        try:
            results = self.broker.reconcile(validate=validate, acknowledge=acknowledge,
                mutate=self._mutate, validate_mutation=mutation, publication_guard=guard,
                fenced_validate=fenced_validate, retirement_guard=self._retirement_guard)
            if all(value['state'] == 'committed' for value in results):
                from services.worker_pool_mutations import recover_native_projections
                results.extend({'state': 'committed', 'native_projection': value}
                    for value in recover_native_projections(self))
            return results
        finally:
            for key in ('feature_rows', 'feature_pack', 'pack_generation', 'recovery_kind', 'recovery_shared', 'publication_heads', 'publication_reads'):
                self._local.__dict__.pop(key, None)

    def recover_task(self, claim):
        """Restore one ended child's accepted result links without new science."""
        from services.worker_pool_mutations import recover_native_projections
        worker = self.registry.worker(claim['worker_id'])
        if worker is None:
            raise PoolConflict('Ended-task recovery requires its registered process identity')
        return recover_native_projections(self, task_ids=[claim['task_id']], claim=claim,
            process_identity=worker['body']['process_identity'])
