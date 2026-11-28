"""Synthetic phase-sample and real-kernel equivalence for non-price adapters.

Authorization/source acquisition are isolated fixture boundaries. P2 pure-function
checks use the same explicit synthetic discovery effect on both paths; these are
software acceptance vectors and make no empirical admission/validation claim.
"""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import os
import sqlite3
import zipfile


def _panel_fixture():
    from test_research_inputs import ResearchInputsTests
    from test_panel_import import fixture
    from data import panel_import as panels
    from research import inputs, panel_features
    from research.contracts import ref
    from data.transformations.identity import canonical_bytes
    target=ResearchInputsTests(methodName='runTest');target.setUp()
    scratch=TemporaryDirectory(prefix='gambit-isolated-panel-equivalence-')
    try:
        folder=Path(scratch.name)/'panel';fixture(folder,'expansion')
        db=sqlite3.connect(folder/'market.sqlite')
        for key in ('available_from','available_until','period_start','period_end','reference_date','reference_end'):
            db.execute('UPDATE feature_states SET '+key+'=replace('+key+",'2020-','2024-')")
        db.execute("UPDATE metadata SET value_json=? WHERE key='input_freeze'",(json.dumps({'capture_at':'2024-05-02T20:00:00Z'}),))
        db.commit();db.close()
        with zipfile.ZipFile(folder.with_suffix('.zip'),'w') as archive:
            for source in folder.iterdir():archive.write(source,folder.name+'/'+source.name)
        package=panels.package_plan(folder,'expansion',folder.with_suffix('.zip'))
        plan=panels.make_plan([package])
        with patch.dict(os.environ,GAMBIT_ISOLATED_TEST='1'):
            panels.install(target.root,plan,plan['plan_sha256'],isolated=True)
        feature=next(json.loads(p.read_text()) for p in (target.root/'definitions/features').glob('*/*.json')
                     if json.loads(p.read_text()).get('schema_version')==panels.SCHEMA
                     and json.loads(p.read_text())['body']['projection']['layer']=='archive')
        policy=panel_features.policy();path=target.root/'definitions/alignment_policies'/policy['id']/'1.0.0.json'
        path.parent.mkdir(parents=True);path.write_bytes(canonical_bytes(policy)+b'\n')
        profile=dict(target.profile,external_alignment_policy=ref(policy))
        intent=dict(target.intent,feature={k:feature[k] for k in ('id','version')})
        resolved=inputs.resolve_plan(target.root,intent,profile)
        return target.root,resolved,lambda:(scratch.cleanup(),target.tearDown())
    except BaseException:
        scratch.cleanup();target.tearDown();raise


def run_case(kind):
    from data.shared_inputs import consumer
    from data.shared_inputs import targets
    from research import inputs
    from research.contracts import digest
    from research.p1_discovery import run_p1
    from research.p2_validation import run_p2
    from research.schedule import period_for
    from runtime.research_jobs import implementation
    if kind=='panel':
        root,plan,cleanup=_panel_fixture()
    elif kind=='carry':
        from test_fx_carry import CarryRoutingTests
        fixture=CarryRoutingTests(methodName='runTest');fixture.setUp()
        root,plan,cleanup=fixture.root,fixture.plan,fixture.doCleanups
    elif kind=='value':
        from test_fx_value import ValueRunnerIntegrationTests
        fixture=ValueRunnerIntegrationTests(methodName='runTest');fixture.setUp()
        root,plan,cleanup=fixture.root,fixture.plan,fixture.doCleanups
    else:raise ValueError('Unsupported isolated adapter case')
    try:
        actual_implementation=implementation();summary={}
        for phase in ('P1','P2'):
            token={'plan_id':plan['plan_id'],'admitted_horizons':[1],'direction':'POSITIVE'} if phase=='P2' else None
            with patch.dict(os.environ,{'GAMBIT_SHARED_INPUTS_DIR':''}):
                expected_prepared=inputs.prepare_phase(root,plan,phase,admission=token)
                expected=inputs.load_phase(root,plan,expected_prepared,phase,1,admission=token)
            with TemporaryDirectory(prefix='gambit-isolated-adapter-shared-') as pool:
                with (patch.dict(os.environ,{'GAMBIT_SHARED_INPUTS_DIR':str(Path(pool).resolve())}),
                      patch('runtime.input_preparation.validate_admission',return_value={'isolated_software_fixture':True})):
                    for requirement in targets.requirements(plan,phase,[1]):
                        targets.prepare(root,requirement,actual_implementation,plan=plan,
                                        request_id='c239e16d-1451-4f2c-8efa-a474fbe29d1f',admission=token)
                    with (consumer(root,actual_implementation,plan,request_id='c239e16d-1451-4f2c-8efa-a474fbe29d1f'),
                          patch('research.inputs._load_target_verified',side_effect=AssertionError('Worker Target replay'))):
                        prepared=inputs.prepare_phase(root,plan,phase,admission=token)
                        observed=inputs.load_phase(root,plan,prepared,phase,1,admission=token)
            if observed!=expected or prepared!=expected_prepared:
                raise AssertionError(kind+' '+phase+' prepared/aligned sample differs')
            window=period_for(plan,phase,1)
            policy=dict(plan['profile']['kernel'],structural_common_start=plan['structural_common_start'],
                        window_start=window['start_inclusive'],window_end_exclusive=window['end_exclusive'])
            kwargs={'mode':plan['mode'],'horizon':1,'members':[m['instrument_id'] for m in plan['members']],
                    'expected_direction':'POSITIVE','profile':policy}
            if phase=='P1':
                old_result=run_p1(expected['rows'],**kwargs);new_result=run_p1(observed['rows'],**kwargs)
            else:
                old_result=run_p2(expected['rows'],discovery_effect=1.0,**kwargs)
                new_result=run_p2(observed['rows'],discovery_effect=1.0,**kwargs)
            if old_result!=new_result:raise AssertionError(kind+' '+phase+' actual kernel output differs')
            summary[phase]={'aligned_sample_sha256':digest(expected),'kernel_output_sha256':digest(old_result),
                            'rows':len(expected['rows']),'exact_preparation_sample_and_kernel_equality':True}
        return summary
    finally:cleanup()


def run_adapters():
    return {kind:run_case(kind) for kind in ('carry','value','panel')}
