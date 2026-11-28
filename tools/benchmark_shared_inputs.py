#!/usr/bin/env python3
"""Reproducible synthetic legacy/shared equivalence and operation-count benchmark.

The public invocation copies source and seeds only approved registry fixtures.
No production store, provider acquisition or scientific run is used. Raw fixture
observations and full captured closures stay in temporary storage; the output is
a compact proof containing hashes, counts, timings and memory high-water marks.
"""
from pathlib import Path
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]


def _generate_template(destination, bundle_path):
    from copy import deepcopy
    from test_paired_returns import PairedTests
    from research.contracts import canonical, digest
    fixture=PairedTests(methodName='runTest');fixture.setUp()
    try:
        f=fixture.fixture;profile=deepcopy(f.profile)
        profile['horizons']=[1,7,21,63]
        profile['research_schedule']={'id':'ISOLATED_SHARED_INPUT_SCHEDULE','version':'1.0.0',
                                     'content_sha256':digest('ISOLATED_SYNTHETIC_FOUR_HORIZONS')}
        (fixture.root/'config/research_execution.json').write_bytes(canonical(profile)+b'\n')
        bundle={'schema':'isolated_shared_equivalence_fixture_v1','intent':fixture.intent,
                'profile':profile,'price_snapshot':f.fx.snapshot,'prices':f.fx.prices,
                'recipe':f.recipe,'scope':f.scope,'feature':f.fx.feature,'source_view':f.fx.view,
                'funding':fixture.funding}
        shutil.copytree(fixture.root,destination)
        bundle_path.write_bytes(canonical(bundle)+b'\n')
        (destination/'ISOLATED-EQUIVALENCE-FIXTURE.json').write_bytes(canonical({'bundle_sha256':digest(bundle)})+b'\n')
    finally:fixture.doCleanups()


def _isolated_case(template, bundle_path, case_root, mode, output, capture_output):
    """Separate-process case; can run unchanged against the old scientific source."""
    from collections import Counter
    from copy import deepcopy
    from unittest.mock import patch
    from data import fx_funding
    from data.targets import fx_total
    from data.transformations.identity import reference
    from research import inputs
    from research.contracts import digest
    from research.performance import peak_rss_bytes
    from research.p1_discovery import engine as p1_engine
    from research.p2_validation import engine as p2_engine
    from runtime.research_jobs import ResearchJobs, implementation
    from research_benchmark_closure import capture_closure
    bundle=json.loads(bundle_path.read_bytes())
    marker=json.loads((template/'ISOLATED-EQUIVALENCE-FIXTURE.json').read_bytes())
    if bundle.get('schema')!='isolated_shared_equivalence_fixture_v1' or marker!={'bundle_sha256':digest(bundle)}:
        raise ValueError('Case input is not the generated isolated fixture')
    shutil.copytree(template,case_root)
    counts={'worker':Counter(),'preparer':Counter()};stage=['worker']
    def counted(name,function):
        def call(*a,**kw):counts[stage[0]][name]+=1;return function(*a,**kw)
        return call
    def price(store,binding,policy,verify_rows=True):
        if binding!=bundle['price_snapshot']:raise AssertionError('Unexpected synthetic source binding')
        return store.resolve(binding),deepcopy(bundle['prices']) if verify_rows else None
    request=dict(bundle['intent'],request_id='ec9ae4da-3549-4f37-8de8-20301baf0461')
    replacements=[
        patch('research.inputs._structural_start',side_effect=lambda s,v:v['body']['coverage']['start']),
        patch('research.inputs.load_reusable_recipe',return_value=bundle['recipe']),
        patch('research.inputs.resolve_scope',side_effect=lambda *a:deepcopy(bundle['scope'])),
        patch('research.inputs.list_instruments',return_value=[{'instrument_id':'EURUSD','price_snapshot':bundle['price_snapshot']}]),
        patch('research.inputs.legacy_bindings_for_recipe',return_value=[{'instrument_id':'EURUSD','feature':reference(bundle['feature']),'source_view':bundle['source_view']}]),
        patch('research.inputs.legacy_recipe_projector',return_value=lambda feature:deepcopy(bundle['recipe'])),
        patch('research.inputs._price_snapshot',side_effect=price),
        patch('data.targets.fx._price_snapshot',side_effect=price),
        patch('data.fx_feature_store._price_snapshot',side_effect=price),
        patch('research.contracts.profile_blockers',return_value=[]),
        patch('runtime.research_jobs.profile_blockers',return_value=[]),
        patch('data.fx_funding._load',side_effect=counted('funding_full_verifier',fx_funding._load)),
        patch('research.inputs._load_target_verified',side_effect=counted('spot_full_verifier',inputs._load_target_verified)),
        patch('data.targets.fx_total.construct',side_effect=counted('total_return_reconstruction',fx_total.construct)),
        patch('research.p1_discovery.run_p1',side_effect=counted('real_p1_kernel',p1_engine.run_p1)),
        patch('research.p2_validation.run_p2',side_effect=counted('real_p2_kernel',p2_engine.run_p2)),
        patch.dict(os.environ,{'GAMBIT_SHARED_INPUTS_DIR':str(case_root.parent/'artifacts') if mode=='shared' else ''})]
    worker_wall=preparation_wall=0.0
    for replacement in replacements:replacement.start()
    try:
        jobs=ResearchJobs(case_root)
        try:
            jobs.submit(request)
            for turn in range(24):
                stage[0]='worker';started=time.perf_counter();jobs.run_pending_once();worker_wall+=time.perf_counter()-started
                job=jobs.get(request['request_id'])
                if job['status']=='succeeded':break
                if mode!='shared' or job['status']!='waiting_for_inputs':
                    raise AssertionError('Isolated case stopped: '+json.dumps({'status':job['status'],'blockers':job.get('blockers')}))
                from runtime.input_preparation import process_pending
                stage[0]='preparer';started=time.perf_counter();process_pending(case_root,limit=256);preparation_wall+=time.perf_counter()-started
            else:raise AssertionError('Isolated preparation did not converge')
            capture=capture_closure(jobs.store,job,expected_implementation=implementation())
            capture_output.write_text(json.dumps(capture,indent=2)+'\n')
            summary={'mode':mode,'fixture_bundle_sha256':digest(bundle),'worker_wall_seconds':worker_wall,
                     'external_preparation_wall_seconds':preparation_wall,'operation_counts':{k:dict(v) for k,v in counts.items()},
                     'saved_scientific_sha256':capture['scientific_sha256'],'paired_horizons':[h['horizon'] for h in job['horizons']],
                     'relationship_count':len(job['results']),'peak_process_rss_bytes':peak_rss_bytes(),
                     'rss_measurement':'Separate case-process high-water mark including source verification and orchestration'}
            output.write_text(json.dumps(summary,indent=2)+'\n')
        finally:jobs.close()
    finally:
        for replacement in reversed(replacements):replacement.stop()


def _cross_revision(baseline_ref, output):
    if not re.fullmatch(r'[a-f0-9]{7,40}',baseline_ref):raise ValueError('Baseline must be an exact Git commit hash')
    baseline=subprocess.check_output(['git','rev-parse','--verify',baseline_ref+'^{commit}'],cwd=ROOT,text=True).strip()
    with tempfile.TemporaryDirectory(prefix='gambit-cross-revision-equivalence-') as temporary:
        temp=Path(temporary).resolve();candidate=temp/'candidate';old=temp/'baseline'
        shutil.copytree(ROOT,candidate,ignore=shutil.ignore_patterns('.git','.venv*','__pycache__','outputs','dist','*.tar.gz','*.log','*.local.*'))
        archive=temp/'baseline.tar'
        with archive.open('wb') as stream:subprocess.run(['git','archive','--format=tar',baseline],cwd=ROOT,stdout=stream,check=True)
        old.mkdir()
        with tarfile.open(archive) as stream:stream.extractall(old,filter='data')
        import run_release_checks
        for root in (candidate,old):run_release_checks.seed_registry(root)
        # Tooling is excluded from the scientific implementation fingerprint.
        for name in ('benchmark_shared_inputs.py','research_benchmark_closure.py'):
            shutil.copy2(candidate/'tools'/name,old/'tools'/name)
        env={k:os.environ[k] for k in ('PATH','SYSTEMROOT','TMPDIR','LANG') if k in os.environ}
        env.update(PYTHONDONTWRITEBYTECODE='1',GAMBIT_ISOLATED_TEST='1')
        template=temp/'fixture';bundle=temp/'fixture.json'
        def child(root,args):
            child_env=dict(env,PYTHONPATH=os.pathsep.join(str(root/p) for p in ('src','tests','tools')))
            subprocess.run([sys.executable,'-B',str(root/'tools/benchmark_shared_inputs.py'),*args],cwd=root,env=child_env,check=True)
        child(candidate,['--generate-template',str(template),'--fixture-bundle',str(bundle),'--output',str(temp/'unused.json')])
        summaries={};captures={}
        for mode,root in [('legacy',old),('shared',candidate)]:
            summary=temp/(mode+'.json');capture=temp/(mode+'-closure.json')
            child(root,['--isolated-case',mode,'--fixture-template',str(template),'--fixture-bundle',str(bundle),
                        '--case-root',str(temp/(mode+'-data')),'--capture-output',str(capture),'--output',str(summary)])
            summaries[mode]=json.loads(summary.read_bytes());captures[mode]=json.loads(capture.read_bytes())
        from research_benchmark_closure import compare_closures
        comparison=compare_closures(captures['legacy'],captures['shared'])
        if not comparison['exact_saved_scientific_equality']:
            raise AssertionError('Cross-revision saved scientific closures differ')
        report={'schema':'gambit_shared_input_cross_revision_equivalence_v1','baseline_commit':baseline,
                'candidate_scientific_implementation':captures['shared']['expected_implementation'],
                'production_data_used':False,'same_generated_immutable_fixture':summaries['legacy']['fixture_bundle_sha256']==summaries['shared']['fixture_bundle_sha256'],
                'comparison':comparison,'cases':summaries}
        output.parent.mkdir(parents=True,exist_ok=True);output.write_text(json.dumps(report,indent=2)+'\n')
        print(json.dumps({'output':str(output),'comparison':comparison,'baseline_commit':baseline}))


def run_fixture():
    """Call inside a seeded isolated source workspace only."""
    from collections import Counter
    from copy import deepcopy
    from unittest.mock import patch
    from uuid import UUID
    from data import fx_funding
    from data.targets import fx_total
    from research import inputs
    from research.contracts import canonical, digest
    from research.performance import peak_rss_bytes
    from research.p1_discovery import engine as p1_engine
    from research.p2_validation import engine as p2_engine
    from runtime.research_jobs import ResearchJobs, implementation
    from runtime.input_preparation import process_pending
    from research_benchmark_closure import capture_closure, compare_closures
    from test_paired_returns import PairedTests

    fixture = PairedTests(methodName='runTest')
    fixture.setUp()
    try:
        template = fixture.root
        profile = deepcopy(fixture.fixture.profile)
        # Explicit synthetic active-horizon contract; scientific estimators and
        # admission/validation calculations remain the real retained kernels.
        profile['horizons'] = [1, 7, 21, 63]
        profile['research_schedule'] = {
            'id': 'ISOLATED_SHARED_INPUT_SCHEDULE', 'version': '1.0.0',
            'content_sha256': digest('ISOLATED_SYNTHETIC_FOUR_HORIZONS')}
        (template/'config/research_execution.json').write_bytes(canonical(profile)+b'\n')
        request = dict(fixture.intent, request_id=str(UUID('ec9ae4da-3549-4f37-8de8-20301baf0461')))
        captures = {}; summaries = {}
        with tempfile.TemporaryDirectory(prefix='gambit-isolated-shared-equivalence-') as scratch:
            scratch = Path(scratch).resolve()
            for mode in ('legacy', 'shared'):
                root = scratch/mode
                shutil.copytree(template, root)
                counts = {'worker': Counter(), 'preparer': Counter()}
                stage = ['worker']
                def counted(name, function):
                    def call(*args, **kwargs):
                        counts[stage[0]][name] += 1
                        return function(*args, **kwargs)
                    return call
                pool = str(scratch/'shared-artifacts') if mode == 'shared' else ''
                worker_wall = preparation_wall = 0.0
                with (patch.dict(os.environ, {'GAMBIT_SHARED_INPUTS_DIR': pool}),
                      patch('research.contracts.profile_blockers', return_value=[]),
                      patch('runtime.research_jobs.profile_blockers', return_value=[]),
                      patch('data.fx_funding._load', side_effect=counted('funding_full_verifier', fx_funding._load)),
                      patch('research.inputs._load_target_verified', side_effect=counted('spot_full_verifier', inputs._load_target_verified)),
                      patch('data.targets.fx_total.construct', side_effect=counted('total_return_reconstruction', fx_total.construct)),
                      patch('research.p1_discovery.run_p1', side_effect=counted('real_p1_kernel', p1_engine.run_p1)),
                      patch('research.p2_validation.run_p2', side_effect=counted('real_p2_kernel', p2_engine.run_p2))):
                    jobs = ResearchJobs(root)
                    try:
                        jobs.submit(request)
                        for turn in range(24):
                            stage[0] = 'worker'; started = time.perf_counter()
                            jobs.run_pending_once()
                            worker_wall += time.perf_counter()-started
                            job = jobs.get(request['request_id'])
                            if job['status'] == 'succeeded':
                                break
                            if mode != 'shared' or job['status'] != 'waiting_for_inputs':
                                raise AssertionError('Synthetic benchmark job stopped: '+json.dumps(job))
                            stage[0] = 'preparer'; started = time.perf_counter()
                            process_pending(root, limit=256)
                            preparation_wall += time.perf_counter()-started
                        else:
                            raise AssertionError('Synthetic shared preparation did not converge')
                        captures[mode] = capture_closure(jobs.store, job, expected_implementation=implementation())
                        bindings = []
                        for family, rows in captures[mode]['provenance']['branches'].items():
                            for row in rows:
                                for trial in row['trials']:
                                    key = trial['record']['scientific_key']
                                    bindings.append({'target_family': family, 'horizon': row['horizon'],
                                                     'phase': key['stage'], 'input_digest': key['input_digest'],
                                                     'sample_digest': trial['exposure']['body']['sample_digest'],
                                                     'payloads': [dict(role=m['role'], sha256=m['blob_sha256'])
                                                                  for artifact in trial['artifacts'] for m in artifact['members']]})
                        summaries[mode] = {
                            'worker_wall_seconds': worker_wall,
                            'external_preparation_wall_seconds': preparation_wall,
                            'operation_counts': {k: dict(v) for k,v in counts.items()},
                            'saved_scientific_sha256': captures[mode]['scientific_sha256'],
                            'paired_horizons': [row['horizon'] for row in job['horizons']],
                            'relationship_count': len(job['results']),
                            'sample_bindings': bindings,
                            'peak_process_rss_bytes': peak_rss_bytes(),
                            'rss_measurement': 'Process lifetime high-water mark including fixture construction'}
                    finally:
                        jobs.close()
        comparison = compare_closures(captures['legacy'], captures['shared'])
        if not comparison['exact_saved_scientific_equality']:
            raise AssertionError('Shared/legacy saved scientific closures differ')
        for name in ('funding_full_verifier', 'spot_full_verifier', 'total_return_reconstruction'):
            if summaries['shared']['operation_counts']['worker'].get(name, 0):
                raise AssertionError('Shared worker executed '+name)
        if not summaries['legacy']['operation_counts']['worker'].get('real_p2_kernel', 0):
            raise AssertionError('Synthetic equivalence case did not exercise real P2')
        return {'schema': 'gambit_shared_input_equivalence_v1',
                'production_data_used': False, 'scientific_kernels': 'actual P1/P2 engines; no KernelSpy',
                'fixture_source_identity': digest({'request': fixture.intent, 'funding': fixture.funding}),
                'comparison': comparison, 'cases': summaries}
    finally:
        fixture.doCleanups()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--isolated-child', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--baseline-ref',help='Also compare an exact old Git commit with the current shared-input implementation')
    parser.add_argument('--adapters',action='store_true',help='Also check isolated carry, value and panel phase adapters')
    parser.add_argument('--generate-template',type=Path,help=argparse.SUPPRESS)
    parser.add_argument('--fixture-template',type=Path,help=argparse.SUPPRESS)
    parser.add_argument('--fixture-bundle',type=Path,help=argparse.SUPPRESS)
    parser.add_argument('--isolated-case',choices=('legacy','shared'),help=argparse.SUPPRESS)
    parser.add_argument('--case-root',type=Path,help=argparse.SUPPRESS)
    parser.add_argument('--capture-output',type=Path,help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.generate_template or args.isolated_case:
        if os.environ.get('GAMBIT_ISOLATED_TEST')!='1':raise SystemExit('Internal cases require an isolated fixture workspace')
        sys.path[:0]=[str(ROOT/'src'),str(ROOT/'tests'),str(ROOT/'tools')]
        if args.generate_template:_generate_template(args.generate_template,args.fixture_bundle)
        else:_isolated_case(args.fixture_template,args.fixture_bundle,args.case_root,args.isolated_case,args.output,args.capture_output)
        return
    if args.isolated_child:
        if os.environ.get('GAMBIT_ISOLATED_TEST') != '1':
            raise SystemExit('The benchmark child requires an isolated fixture workspace')
        sys.path[:0] = [str(ROOT/'src'), str(ROOT/'tests'), str(ROOT/'tools')]
        value = run_fixture()
        if args.adapters:
            from shared_adapter_equivalence import run_adapters
            value['adapter_equivalence']=run_adapters()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(value, indent=2)+'\n')
        print(json.dumps(value))
        return
    if (ROOT/'storage').exists():
        raise SystemExit('Run from a source-only checkout; production data is forbidden')
    if args.baseline_ref:
        sys.path.insert(0,str(ROOT/'tools'));sys.path.insert(0,str(ROOT/'src'))
        _cross_revision(args.baseline_ref,args.output.resolve());return
    with tempfile.TemporaryDirectory(prefix='gambit-shared-benchmark-source-') as temporary:
        root = Path(temporary)/'project'
        shutil.copytree(ROOT, root, ignore=shutil.ignore_patterns(
            '.git', '.venv*', '__pycache__', 'outputs', 'dist', '*.tar.gz', '*.log', '*.local.*'))
        import run_release_checks
        run_release_checks.seed_registry(root)
        env = {k: os.environ[k] for k in ('PATH', 'SYSTEMROOT', 'TMPDIR', 'LANG') if k in os.environ}
        env.update(PYTHONPATH=os.pathsep.join(str(root/p) for p in ('src','tests','tools')),
                   PYTHONDONTWRITEBYTECODE='1', GAMBIT_ISOLATED_TEST='1')
        command=[sys.executable, '-B', str(root/'tools/benchmark_shared_inputs.py'),
                 '--isolated-child', '--output', str(args.output.resolve())]
        if args.adapters:command.append('--adapters')
        result = subprocess.run(command, cwd=root, env=env)
        raise SystemExit(result.returncode)


if __name__ == '__main__':
    main()
