#!/usr/bin/env python3
"""Matched synthetic native/pooled qualifications; never accepts a live store.

Each case runs in a separate process with an identical immutable fixture and
request roster. Twenty workers is an experiment on this host, not a capacity or
speed guarantee for production. Reports contain hashes/counts, never observations.
"""
import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import resource
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
LINEAGE_MODES = ('loose', 'packed_v1')
OBSERVER_POLL_SECONDS = 0.5


def _lineage(value):
    if value not in LINEAGE_MODES:
        raise ValueError('Choose explicit loose or packed_v1 lineage storage')
    return value


def _generate_fixture(destination, *, jobs, lineage):
    from worker_pool_fixture import generate
    lineage = _lineage(lineage)
    with patch.dict(os.environ, {'GAMBIT_FX_LINEAGE_STORAGE': lineage}):
        result = generate(destination, jobs=jobs)
    return dict(result, lineage_storage_mode=lineage)


def _case_environment(source, *, lineage, environment=None):
    environment = os.environ if environment is None else environment
    env = {key: environment[key] for key in ('PATH', 'SYSTEMROOT', 'TMPDIR', 'LANG') if key in environment}
    env.update(PYTHONPATH=os.pathsep.join(str(source / p) for p in ('src', 'tests', 'tools')),
        PYTHONDONTWRITEBYTECODE='1', GAMBIT_ISOLATED_TEST='1', OPENBLAS_NUM_THREADS='1',
        OMP_NUM_THREADS='1', MKL_NUM_THREADS='1', BLIS_NUM_THREADS='1', NUMEXPR_NUM_THREADS='1',
        GAMBIT_FX_LINEAGE_STORAGE=_lineage(lineage))
    return env


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + '\n')


def _rss(value):
    return int(value if sys.platform == 'darwin' else value * 1024)


def _pool_failures(root):
    path = root/'storage/catalog/operations/worker_pool.sqlite3'
    if not path.exists(): return []
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as database:
        rows = database.execute("""SELECT t.kind,json_extract(t.body,'$.descriptor.kind'),e.body
            FROM events e LEFT JOIN tasks t ON t.id=e.task_id
            WHERE e.kind='failed' ORDER BY e.sequence DESC LIMIT 5""").fetchall()
    return [{'kind':kind,'descriptor':desc,'failure':json.loads(body)} for kind,desc,body in rows]


def _case(template, mode, workers, output, timeout, *, lineage='packed_v1'):
    from worker_pool_fixture import bind, context
    from runtime.research_jobs import ResearchJobs, implementation
    from research.store import read_json
    from research_benchmark_closure import capture_closure
    from data.lineage_packs import storage_mode

    lineage = _lineage(lineage)
    template = template.resolve()
    if (not any(p.name.startswith('gambit-worker-pool-benchmark-') for p in template.parents)
            or template.name != 'template' or mode not in ('native', 'pool')):
        raise ValueError('Benchmark accepts only its own generated isolated fixture')
    root = template.parent / ('native' if mode == 'native' else 'pool-' + str(workers))
    if not root.exists():
        shutil.copytree(template, root)
    elif (root/'ISOLATED-WORKER-POOL-FIXTURE.json').exists():
        raise ValueError('A benchmark case cannot reuse a previously executed root')
    boundary = bind(root)
    bundle = read_json(root / 'worker-pool-fixture.json')
    requests = [dict(row['intent'], request_id=str(uuid.uuid5(uuid.NAMESPACE_URL,
        'gambit-isolated-pool:' + row['recipe']['id']))) for row in bundle['recipes']]
    shared_directory = str(root.parent / (root.name + '-shared')) if mode == 'pool' else ''
    startup = time.perf_counter()
    with patch.dict(os.environ, {'GAMBIT_SHARED_INPUTS_DIR': shared_directory,
            'GAMBIT_FX_LINEAGE_STORAGE': lineage}), context(root):
        selected_lineage = storage_mode()
        if mode == 'native':
            jobs = ResearchJobs(root)
        else:
            from services.worker_pool import PoolResearchJobs
            from services.worker_pool_config import PoolConfig
            jobs = PoolResearchJobs(root, config=PoolConfig(workers=workers), fixture_boundary=boundary)
        try:
            jobs.start()
            startup_seconds = time.perf_counter() - startup
            self_before = resource.getrusage(resource.RUSAGE_SELF)
            child_before = resource.getrusage(resource.RUSAGE_CHILDREN)
            started = time.perf_counter()
            for request in requests:
                _, created = jobs.submit(request)
                if not created:
                    raise AssertionError('Distinct fixture recipes unexpectedly deduplicated')
            intake_seconds = time.perf_counter() - started
            observer_cpu_seconds = 0.0
            while True:
                observing = time.thread_time()
                try:
                    health = jobs.health()
                    if health['state'] == 'failed':
                        raise AssertionError('Isolated coordinator failed: ' + json.dumps(health))
                    if getattr(jobs, '_paused_reason', None):
                        raise AssertionError('Isolated coordinator paused: ' + jobs._paused_reason)
                    states = [read_json(jobs._job_path(r['request_id'])) for r in requests]
                    failed = [s for s in states if s['status'] in ('failed', 'blocked', 'cancelled')]
                    if failed:
                        raise AssertionError('Isolated benchmark stopped: ' + json.dumps({
                            'jobs': [{'request_id': s['request_id'], 'status': s['status'],
                              'blockers': s.get('blockers'), 'error': s.get('error')} for s in failed],
                            'operational_failures': _pool_failures(root)}))
                    complete = all(s['status'] == 'succeeded' for s in states)
                    if not complete and time.perf_counter() - started > timeout:
                        raise TimeoutError('Isolated pool benchmark exceeded its bounded execution time')
                finally:
                    observer_cpu_seconds += time.thread_time() - observing
                if complete: break
                time.sleep(OBSERVER_POLL_SECONDS)
            verified = [jobs.get(r['request_id']) for r in requests]
            elapsed = time.perf_counter() - started
            draining = time.perf_counter()
            jobs.drain() if hasattr(jobs, 'drain') else jobs.close()
            jobs.close()
            drain_seconds = time.perf_counter() - draining
            self_after = resource.getrusage(resource.RUSAGE_SELF)
            child_after = resource.getrusage(resource.RUSAGE_CHILDREN)
            phases = Counter()
            closures = {}
            actual = implementation()
            for job in verified:
                for horizon in job.get('horizons', []):
                    for family, branch in horizon.get('paired_targets', {}).items():
                        for phase in ('p1_status', 'p2_status'):
                            phases[family + ':' + phase + ':' + str(branch.get(phase))] += 1
                closure = capture_closure(jobs.store, job, expected_implementation=actual)
                closures[job['request_id']] = closure['scientific_sha256']
            task_counts = {}
            registry = root / 'storage/catalog/operations/worker_pool.sqlite3'
            if registry.exists():
                with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as database:
                    task_counts = {kind + ':' + state: count for kind, state, count in
                                   database.execute('SELECT kind,state,count(*) FROM tasks GROUP BY kind,state')}
            def cpu(before, after):
                return after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime
            return {'mode': mode, 'workers': workers, 'completed_requests': len(verified),
                'lineage_storage_mode': selected_lineage, 'measurement_scope': 'cold_full_batch',
                'observer_poll_interval_seconds': OBSERVER_POLL_SECONDS,
                'observer_thread_cpu_seconds': observer_cpu_seconds,
                'fixture_source_dates': bundle['source_dates'],
                'fixture_sha256': hashlib.sha256((root / 'worker-pool-fixture.json').read_bytes()).hexdigest(),
                'boundary_marker_sha256': boundary['marker_sha256'],
                'startup_seconds': startup_seconds, 'intake_wall_seconds': intake_seconds,
                'drain_seconds': drain_seconds,
                'first_submission_to_verified_completion_seconds': elapsed,
                'completed_requests_per_hour': len(verified) * 3600 / elapsed,
                'coordinator_cpu_seconds': cpu(self_before, self_after),
                'children_cpu_seconds': cpu(child_before, child_after),
                'coordinator_peak_rss_bytes': _rss(self_after.ru_maxrss),
                'maximum_child_peak_rss_bytes': _rss(child_after.ru_maxrss),
                'io_blocks': {'coordinator_in': self_after.ru_inblock - self_before.ru_inblock,
                    'coordinator_out': self_after.ru_oublock - self_before.ru_oublock,
                    'children_in': child_after.ru_inblock - child_before.ru_inblock,
                    'children_out': child_after.ru_oublock - child_before.ru_oublock},
                'phase_outcomes': dict(phases), 'tasks': task_counts, 'scientific_closures': closures,
                'production_data_used': False, 'production_capacity_qualified': False}
        finally:
            jobs.close()


def _arguments(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--workers', default='1,4,8,16,20')
    parser.add_argument('--jobs', type=int, default=20)
    parser.add_argument('--timeout-seconds', type=float, default=1800)
    parser.add_argument('--lineage', choices=LINEAGE_MODES, default='packed_v1')
    parser.add_argument('--isolated-case', choices=('native', 'pool'))
    parser.add_argument('--template', type=Path)
    parser.add_argument('--case-workers', type=int)
    return parser.parse_args(argv)


def main():
    args = _arguments()
    if sys.platform != 'linux':
        raise SystemExit('Pool execution qualification requires Linux confinement; no unconfined fallback')
    if args.isolated_case:
        _write(args.output, _case(args.template, args.isolated_case, args.case_workers,
                                 args.output, args.timeout_seconds, lineage=args.lineage))
        return
    if (ROOT / 'storage').exists():
        raise SystemExit('Run the public benchmark from a source-only checkout')
    workers = [int(value) for value in args.workers.split(',')]
    if not workers or len(set(workers)) != len(workers) or any(n < 1 or n > 20 for n in workers):
        raise SystemExit('Choose distinct pool sizes from one through twenty')
    if args.jobs < max(workers):
        raise SystemExit('Use at least as many distinct requests as the largest pool')
    with tempfile.TemporaryDirectory(prefix='gambit-worker-pool-benchmark-') as folder:
        base = Path(folder).resolve()
        source = base / 'source'
        shutil.copytree(ROOT, source, ignore=shutil.ignore_patterns('.git', '.venv*', '__pycache__',
            'outputs', 'dist', 'release-checks.json', '*.tar.gz', '*.log', '*.local.*'))
        # A sealed release archive may be read-only; this owned disposable
        # source copy must accept its isolated policy fixtures.
        for path in [source, *source.rglob('*')]:
            path.chmod(0o755 if path.is_dir() else 0o644)
        sys.path[:0] = [str(source / 'tools'), str(source / 'src'), str(source / 'tests')]
        from run_release_checks import seed_registry
        seed_registry(source)
        fixture = _generate_fixture(base / 'template', jobs=args.jobs, lineage=args.lineage)
        env = _case_environment(source, lineage=args.lineage)
        cases = []
        for mode, count in [('native', 1), *(('pool', n) for n in workers)]:
            path = base / (mode + '-' + str(count) + '.json')
            # Native Feature implementation manifests read their own code as
            # pinned input. Match production's code-inside-ROOT layout rather
            # than admitting dependencies from an arbitrary sibling directory.
            case_root = base / ('native' if mode == 'native' else 'pool-' + str(count))
            shutil.copytree(base/'template', case_root)
            for name in ('src', 'tools', 'tests'):
                shutil.copytree(source/name, case_root/name)
            shutil.copytree(source/'specs', case_root/'specs', dirs_exist_ok=True)
            case_env = dict(env, PYTHONPATH=os.pathsep.join(str(case_root/p) for p in ('src','tests','tools')))
            try:
                subprocess.run([sys.executable, '-B', str(case_root / 'tools/benchmark_worker_pool.py'),
                    '--isolated-case', mode, '--case-workers', str(count), '--template', str(base / 'template'),
                    '--lineage', args.lineage,
                    '--timeout-seconds', str(args.timeout_seconds), '--output', str(path)],
                    cwd=case_root, env=case_env, check=True)
            except subprocess.CalledProcessError as error:
                _write(args.output, {'schema': 'gambit_worker_pool_benchmark_v1', 'success': False,
                    'lineage_storage_mode': args.lineage, 'measurement_scope': 'cold_full_batch',
                    'fixture': fixture, 'completed_cases': cases, 'failed_case': {'mode': mode,
                        'workers': count, 'returncode': error.returncode}, 'production_data_used': False})
                raise
            cases.append(json.loads(path.read_bytes()))
            _write(args.output, {'schema': 'gambit_worker_pool_benchmark_v1', 'success': False,
                'lineage_storage_mode': args.lineage, 'measurement_scope': 'cold_full_batch',
                'state': 'running', 'fixture': fixture, 'completed_cases': cases,
                'production_data_used': False})
        expected = cases[0]['scientific_closures']
        equivalent = all(case['scientific_closures'] == expected for case in cases)
        report = {'schema': 'gambit_worker_pool_benchmark_v1', 'success': equivalent,
            'lineage_storage_mode': args.lineage, 'measurement_scope': 'cold_full_batch',
            'fixture': fixture, 'host_logical_cpus': os.cpu_count(), 'cases': cases,
            'scientific_equivalence': equivalent, 'production_data_used': False,
            'production_capacity_qualified': False,
            'interpretation': 'Small synthetic paired-TS workload on this measured host; no production speed-up or ETA claim.'}
        _write(args.output, report)
        if not equivalent:
            raise SystemExit('Native and pooled scientific closures differ')


if __name__ == '__main__':
    main()
