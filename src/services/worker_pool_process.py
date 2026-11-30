"""One confined, deterministic phase or producer process; never a final writer."""
from contextlib import nullcontext
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import traceback


def fixture_context(root, boundary):
    """A pinned generated-fixture metadata adapter, with no production bypass."""
    if boundary is None: return nullcontext()
    root = Path(root).resolve()
    if (set(boundary) != {'module_path', 'sha256', 'marker_path', 'marker_sha256', 'factory'}
            or boundary['factory'] != 'context'
            or not any(p.name.startswith('gambit-worker-pool-benchmark-') for p in root.parents)):
        raise ValueError('Unknown isolated pool qualification boundary')
    marker = root/'ISOLATED-WORKER-POOL-FIXTURE.json'
    module = Path(boundary['module_path'])
    expected_module = Path(__file__).resolve().parents[2]/'tools/worker_pool_fixture.py'
    if (module.resolve() != expected_module or module.is_symlink()
            or Path(boundary['marker_path']) != marker
            or hashlib.sha256(module.read_bytes()).hexdigest() != boundary['sha256']
            or hashlib.sha256(marker.read_bytes()).hexdigest() != boundary['marker_sha256']):
        raise ValueError('The isolated adapter or root marker changed')
    value = json.loads(marker.read_bytes())
    if value != {'schema': 'gambit_worker_pool_fixture_v1', 'source_root': str(root),
                 'fixture_sha256': hashlib.sha256((root/'worker-pool-fixture.json').read_bytes()).hexdigest()}:
        raise ValueError('The qualification source fixture changed')
    spec = importlib.util.spec_from_file_location('_pinned_worker_pool_fixture', module)
    loaded = importlib.util.module_from_spec(spec); spec.loader.exec_module(loaded)
    return loaded.context(root)


def authority(root, value):
    """Expand an immutable request reference, never trust a worker-supplied plan."""
    from runtime.research_jobs import ResearchJobs
    jobs = ResearchJobs(root); original = jobs._submission(value['request_id'])
    return dict(value, plan=original['frozen_plan'])


def active_authority(root, value):
    from runtime.input_preparation import _job_evidence
    original, job = _job_evidence(root, value['request_id'])
    if job.get('cancel_requested') or job['status'] in ('cancelled', 'failed', 'blocked'): return None
    return dict(value, plan=original['frozen_plan'])


def execute(payload):
    # The environment was fixed by Popen before numerical imports. Confinement
    # is installed before importing any scientific adapter or fixture boundary.
    from services.worker_pool_os import confine_writes
    containment = confine_writes(payload['staging'], memory_bytes=payload['memory_bytes'])
    from runtime.research_jobs import implementation
    from runtime.worker_pool_broker import RPCClient
    from services.worker_pool_native import WorkerChannel, RPCResearchJobs
    from services.worker_pool_budget import PrivateBudget
    from data.shared_inputs import producer, store, series, funding
    from services import worker_pool_features as features
    root = Path(payload['root']).resolve(); task = payload['task']
    actual = implementation()
    if actual != payload['implementation']: raise ValueError('Worker source changed after the accepted assignment')
    channel = WorkerChannel(RPCClient(payload['socket'], payload['claim']), payload['staging'],
                            budget=PrivateBudget(payload['stage_limit']))
    channel.checkpoint = task['checkpoint']
    heartbeat_stop = threading.Event()
    def heartbeat():
        while not heartbeat_stop.wait(payload['heartbeat_seconds']):
            try: RPCClient(payload['socket'], payload['claim'], timeout=payload['heartbeat_seconds']).call('renew')
            except Exception: break  # No parent renewal can conceal a lost child.
    heartbeat_thread = threading.Thread(target=heartbeat, daemon=True); heartbeat_thread.start()
    def check():
        if channel.call('check_cancel')['cancelled']:
            from runtime.research_jobs import Cancelled
            raise Cancelled()
    from data.verified_inputs import execution_inputs
    with fixture_context(root, payload.get('fixture_boundary')), execution_inputs(root, actual, max_bytes=payload['cache_bytes']):
        if task['kind'] == 'preparation':
            desc = task['body']['descriptor']
            values = [own for v in task['body'].get('authorities', []) if (own := active_authority(root, v))]
            if desc['kind'] == features.FEATURE:
                from services.worker_pool_planning import select_feature_authority
                own = select_feature_authority(root, task)
            else: own = None
            binding = own or (values[0] if values else {})
            def publish(descriptor, stage, manifest):
                check()
                return channel.call('publish_files', store.publication_proposal(descriptor, stage, manifest))
            with producer(root, actual, binding.get('plan'), request_id=binding.get('request_id')), \
                    store.proposal_publication(payload['staging'], publish,
                        reserve=channel.budget.reserve, release=channel.budget.release):
                if desc['kind'] == features.FEATURE:
                    manifest = features.build(root, desc, authority=own, channel=channel, check_cancelled=check)
                elif desc['kind'] == 'funding':
                    check(); manifest = funding.prepare(root, desc['inputs']['funding_snapshot'], actual); check()
                else:
                    from data.shared_inputs.contracts import descriptor
                    previous = [store.open_artifact(root, descriptor(item['kind'], item['inputs'], actual))
                                for item in task['body'].get('previous', [])]
                    manifest = series.build(root, desc, authorities=values, previous=previous, check_cancelled=check)
            result = {'manifest': store.manifest_reference(manifest)}
        else:
            from research.schedule import period_for
            body = task['body']; plan_id = body['plan_id']
            def prepared(plan, phase, horizon, admission):
                if plan['plan_id'] != plan_id or phase != task['phase']:
                    raise ValueError('A phase crossed its frozen preparation binding')
                matches = [v for v in body['features'] if v['horizon'] == horizon]
                if len(matches) != 1: raise ValueError('A phase lacks its exact prepared Feature binding')
                return features.read(root, matches[0]['descriptor'], plan=plan, phase=phase,
                    horizon=horizon, request_id=task['request_id'], admission=admission)
            jobs = RPCResearchJobs(root, channel, prepared_reader=prepared, views=body['views'])
            jobs._verified_input_options = {'max_bytes': payload['cache_bytes']}
            with series.view_context(body['views']):
                result = jobs._run(task['request_id'], phase=task['phase'])
    heartbeat_stop.set(); heartbeat_thread.join(timeout=1)
    return {'state': 'complete', 'result': result, 'checkpoint': channel.checkpoint,
            'containment': containment, 'stage_bytes': channel.budget.used}


def main():
    try:
        raw = sys.stdin.buffer.readline(16 * 1024**2 + 1)
        if not raw or len(raw) > 16 * 1024**2: raise ValueError('Oversized or missing pool assignment')
        payload = json.loads(raw)
        result = execute(payload)
    except BaseException as exc:
        from data.shared_inputs import MissingInput
        from services.worker_pool_authority import AuthorityChanged
        result = {'state': ('dependencies' if isinstance(exc, MissingInput) else
                            'authority_changed' if isinstance(exc, AuthorityChanged) else 'failed'),
                  'error': {'type': type(exc).__name__, 'message': str(exc)[:1200],
                    'frames': [{'filename': frame.filename, 'line': frame.lineno, 'function': frame.name}
                               for frame in traceback.extract_tb(exc.__traceback__)[-12:]]}}
        if isinstance(exc, MissingInput): result['requirements'] = exc.requirements
    print(json.dumps(result, sort_keys=True, separators=(',', ':'), allow_nan=False), flush=True)


if __name__ == '__main__': main()
