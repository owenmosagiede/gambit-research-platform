"""Persisted original-verifier comparisons for phase-safe series and exact views."""
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import json
import unittest
from unittest.mock import patch

from data.shared_inputs import consumer, producer, targets, store, funding, series
from data.shared_inputs.contracts import InvalidInput, MissingInput, key_for
from research import inputs
from research.schedule import period_for
import test_research_inputs as source_fixture
import test_paired_returns as paired_fixture

IMPL={'profile':'isolated_series_oracle','files':{'oracle.py':'a'*64},'numeric_environment':{'python':'ISOLATED_TEST_ONLY'},'fingerprint':'b'*64}


class SharedSeriesTests(unittest.TestCase):
    def setUp(self):
        self.fixture=source_fixture.ResearchInputsTests(methodName='runTest');self.fixture.setUp();self.addCleanup(self.fixture.tearDown)
        self.root=self.fixture.root;self.plan=self.fixture.plan()
        self.pool=TemporaryDirectory(prefix='gambit-isolated-series-');self.addCleanup(self.pool.cleanup)
        self.env=patch.dict(os.environ,GAMBIT_SHARED_INPUTS_DIR=str(Path(self.pool.name).resolve()));self.env.start();self.addCleanup(self.env.stop)

    def variant(self,start,end,phase='P1'):
        p=deepcopy(self.plan);p['periods'][phase]={'start_inclusive':start,'end_exclusive':end};p['plan_id']=inputs._plan_id(p);return p

    def request(self,plan=None,horizon=1,phase='P1',total=False):
        return next(r for r in targets.requirements(self.plan if plan is None else plan,phase,[horizon]) if r['kind']==(targets.TOTAL if total else targets.SPOT))

    def authorities(self,requirements,plans):
        return [{'requirement':r,'plan':p,'request_id':'isolated-request-'+str(n)} for n,(r,p) in enumerate(zip(requirements,plans))]

    def prepare(self,desc,authorities,previous=(),stats=None):
        # Test scheduler: each dependency is a separate explicit producer task.
        try:return store.open_artifact(self.root,desc)
        except MissingInput:pass
        if desc['kind']=='funding':
            with producer(self.root,IMPL):return funding.prepare(self.root,desc['inputs']['funding_snapshot'],IMPL)
        while True:
            children=series.dependencies(self.root,desc)
            for child in children:self.prepare(child,authorities,previous,stats)
            if series.dependencies(self.root,desc)==children:break
        with producer(self.root,IMPL):return series.build(self.root,desc,authorities=authorities,previous=previous,stats=stats)

    def view(self,req,plan,authority,desc,admission=None):
        v=series.view_descriptor(req,IMPL,request_id=authority['request_id'],plan_id=plan['plan_id'],series=desc,admission=admission)
        self.prepare(v,[authority]);return v

    def actual(self,req,plan,authority,view):
        with consumer(self.root,IMPL,plan,request_id=authority['request_id']),series.view_context([view]):
            return series.read(self.root,req)

    def test_forged_coverage_or_unexpected_identity_fails_before_source_access(self):
        req=self.request();auth=self.authorities([req],[self.plan]);desc=series.series_descriptor([req],IMPL)
        for mutate in (lambda d:d['inputs']['coverage'][0].update(end_exclusive='2025-01-01'),lambda d:d['inputs'].update(worker='unbound'),lambda d:d['inputs']['base']['inputs'].update(phase='P3')):
            forged=deepcopy(desc);mutate(forged)
            with producer(self.root,IMPL),patch.object(series,'_index',side_effect=AssertionError('Source accessed before descriptor validation')):
                with self.assertRaises(InvalidInput):series.build(self.root,forged,authorities=auth)

    def test_disjoint_union_does_not_fill_gap_and_keys_exclude_recipe(self):
        a={'start_inclusive':'2024-01-02','end_exclusive':'2024-01-12'};b={'start_inclusive':'2024-02-01','end_exclusive':'2024-03-01'}
        self.assertEqual(series.canonical_coverage([b,a,a]),[a,b])
        plan=self.variant(**{'start':'2024-01-02','end':'2024-01-12'});other=deepcopy(plan);other['recipe']={'id':'OTHER','version':'1.0.0','content_sha256':'c'*64}
        self.assertEqual(series.series_descriptor([self.request(plan)],IMPL),series.series_descriptor([self.request(other)],IMPL))

    def test_nested_overlapping_disjoint_and_phase_edges_equal_independent_oracle(self):
        windows=[('2024-01-02','2024-02-01'),('2024-01-15','2024-02-15'),('2024-02-20','2024-03-01'),('2024-01-22','2024-01-30')]
        plans=[self.variant(a,b) for a,b in windows];reqs=[self.request(p,7) for p in plans];auth=self.authorities(reqs,plans)
        expected=[inputs._load_target_verified(self.root,p['members'][0],p,r['inputs']['period'],7) for p,r in zip(plans,reqs)]
        desc=series.series_descriptor(reqs,IMPL);self.prepare(desc,auth)
        for p,r,a,e in zip(plans,reqs,auth,expected):
            view=self.view(r,p,a,desc)
            with patch('research.inputs.construct_rows',side_effect=AssertionError('Warm arithmetic')):
                self.assertEqual(self.actual(r,p,a,view),e)
        self.assertTrue(any(e[1].get('ENDPOINT_OUTSIDE_PHASE') for e in expected))

    def test_all_supported_horizons_keep_missing_and_maturity_exclusions(self):
        for h in (1,7,21,63,252):
            with self.subTest(horizon=h):
                req=self.request(horizon=h);auth=self.authorities([req],[self.plan]);desc=series.series_descriptor([req],IMPL)
                expected=inputs._load_target_verified(self.root,self.plan['members'][0],self.plan,req['inputs']['period'],h)
                self.prepare(desc,auth);view=self.view(req,self.plan,auth[0],desc)
                self.assertEqual(self.actual(req,self.plan,auth[0],view),expected)

    def test_extension_reuses_overlapping_values_without_original_reconstruction(self):
        first=self.variant('2024-01-02','2024-02-01');second=self.variant('2024-01-15','2024-03-01')
        req1,req2=self.request(first,7),self.request(second,7);auth1=self.authorities([req1],[first]);d1=series.series_descriptor([req1],IMPL)
        self.prepare(d1,auth1);oldchunks=[store.open_artifact(self.root,d) for d in series.dependencies(self.root,d1) if d['kind']==series.CHUNK]
        d2=series.series_descriptor([req1,req2],IMPL);auth=self.authorities([req1,req2],[first,second]);stats={}
        with patch('research.inputs.construct_rows',wraps=inputs.construct_rows) as arithmetic:
            self.prepare(d2,auth,oldchunks,stats)
        constructed={a.removeprefix('DATE_') for call in arithmetic.call_args_list for a in call.args[3]['mark_ids']}
        # Stats on the chunk producer show actual arithmetic work, not merely a key hit.
        fresh=next(d for d in series.dependencies(self.root,d2) if d['kind']==series.CHUNK)
        oldanchors={a for m in oldchunks for a in m['descriptor']['inputs']['anchors']}
        with patch('research.inputs.construct_rows',side_effect=AssertionError('Compatible warm series replay')):
            self.assertEqual(store.open_artifact(self.root,fresh)['metadata']['row_count'],len(fresh['inputs']['anchors']))
        self.assertTrue(oldanchors<set(fresh['inputs']['anchors']))
        self.assertEqual(constructed,set(fresh['inputs']['anchors'])-oldanchors)
        self.assertEqual(stats['reused_rows'],len(oldanchors))
        self.assertEqual(stats['verified_rows'],len(constructed))
        a=auth[1];view=self.view(req2,second,a,d2)
        oracle=inputs._load_target_verified(self.root,second['members'][0],second,req2['inputs']['period'],7)
        self.assertEqual(self.actual(req2,second,a,view),oracle)

    def test_calendar_chunks_reuse_unchanged_years_across_extended_coverage(self):
        from data.targets import fx
        from data.fx_records import make_record
        from data.feature_store import FeatureStore
        from data.fx_feature_store import _dates
        from data.transformations.identity import digest
        fixture=self.fixture.fixture if hasattr(self.fixture,'fixture') else self.fixture
        days=list(_dates('2023-12-15','2025-02-01'))
        prices=[{'id':'FXPRICE_'+digest({'date':day}),'reference_time':day,'value':format((Decimal(100)+Decimal(i)/100).normalize(),'f'),
                 'status':'valid','reason_code':None,'original_ingested_at':'2025-02-02T00:00:00.000000Z'} for i,day in enumerate(days)]
        body=deepcopy(fixture.fx.snapshot_record['body']);body['coverage']={'start':days[0],'end':days[-1]}
        snapshot=make_record('snapshot_manifest',body);binding=FeatureStore(self.root).install_record(snapshot)
        def price(store,ref,policy,verify_rows=True):
            self.assertEqual(ref,binding);return snapshot,deepcopy(prices) if verify_rows else None
        with patch('data.targets.fx._price_snapshot',side_effect=price),patch('research.inputs._price_snapshot',side_effect=price):
            materialized=fx.materialize(self.root,binding,self.plan['batch_policy'],knowledge_cutoff='2025-03-01')
            plan=deepcopy(self.plan);plan.pop('paired_returns',None);plan['knowledge_cutoff']='2025-03-01';member=plan['members'][0];member['price_snapshot']=binding;member['targets']={}
            for result in materialized:
                manifest=json.loads((self.root/'storage/catalog/target_store'/result['materialization']['id']/'manifest.json').read_text())
                definition=series.TargetStore(self.root).resolve(manifest['definition'])
                member['targets'][str(definition['body']['horizon']['amount'])]={'definition':manifest['definition'],'materialization':result['materialization']}
            first=deepcopy(plan);first['periods']['P1']={'start_inclusive':'2023-12-15','end_exclusive':'2024-12-01'};first['plan_id']=inputs._plan_id(first)
            second=deepcopy(plan);second['periods']['P1']={'start_inclusive':'2024-11-15','end_exclusive':'2025-02-01'};second['plan_id']=inputs._plan_id(second)
            r1,r2=self.request(first,7),self.request(second,7);authorities=self.authorities([r1,r2],[first,second])
            old=series.series_descriptor([r1],IMPL);self.prepare(old,authorities[:1]);oldchunks=series.reusable_chunks(self.root,store.open_artifact(self.root,old))
            new=series.series_descriptor([r1,r2],IMPL)
            with patch('research.inputs.construct_rows',wraps=inputs.construct_rows) as arithmetic:
                self.prepare(new,authorities,previous=oldchunks)
            oldanchors={a for m in oldchunks for a in m['descriptor']['inputs']['anchors']}
            newchunks=series.reusable_chunks(self.root,store.open_artifact(self.root,new));newanchors={a for m in newchunks for a in m['descriptor']['inputs']['anchors']}
            constructed={a.removeprefix('DATE_') for call in arithmetic.call_args_list for a in call.args[3]['mark_ids']}
            self.assertEqual(constructed,newanchors-oldanchors)
            oldyear=next(m for m in oldchunks if m['descriptor']['inputs']['anchors'][0].startswith('2023'))
            self.assertIn(oldyear,newchunks)
            view=self.view(r2,second,authorities[1],new)
            self.assertEqual(self.actual(r2,second,authorities[1],view),inputs._load_target_verified(self.root,member,second,r2['inputs']['period'],7))

    def test_original_missing_invalid_pending_statuses_survive_exact_view(self):
        from data.targets import fx
        from data.fx_records import make_record
        from data.feature_store import FeatureStore
        fixture=self.fixture.fixture if hasattr(self.fixture,'fixture') else self.fixture
        prices=deepcopy(fixture.fx.prices)
        for price in prices:price['original_ingested_at']='2023-12-01T00:00:00.000000Z'
        prices[3]['status']='invalid';prices[3]['value']=None
        prices[8]['value']='0'
        body=deepcopy(fixture.fx.snapshot_record['body'])
        body['recipe']=FeatureStore(self.root).install_record(make_record('transformation_definition',{'kind':'ISOLATED_STATUS_ORACLE_ONLY'}))
        snapshot=make_record('snapshot_manifest',body);binding=FeatureStore(self.root).install_record(snapshot)
        def price(store,ref,policy,verify_rows=True):
            self.assertEqual(ref,binding);return snapshot,deepcopy(prices) if verify_rows else None
        with patch('data.targets.fx._price_snapshot',side_effect=price),patch('research.inputs._price_snapshot',side_effect=price):
            results=fx.materialize(self.root,binding,self.plan['batch_policy'],knowledge_cutoff='2024-02-01')
            plan=deepcopy(self.plan);plan.pop('paired_returns',None);plan['knowledge_cutoff']='2024-02-01';member=plan['members'][0];member['price_snapshot']=binding;member['targets']={}
            for result in results:
                manifest=json.loads((self.root/'storage/catalog/target_store'/result['materialization']['id']/'manifest.json').read_text())
                definition=series.TargetStore(self.root).resolve(manifest['definition'])
                member['targets'][str(definition['body']['horizon']['amount'])]={'definition':manifest['definition'],'materialization':result['materialization']}
            plan['plan_id']=inputs._plan_id(plan);req=self.request(plan,1);authority=self.authorities([req],[plan])[0]
            oracle=inputs._load_target_verified(self.root,member,plan,req['inputs']['period'],1)
            self.assertEqual({row['status'] for row in oracle[0]},{'valid','missing','invalid','pending'})
            desc=series.series_descriptor([req],IMPL);self.prepare(desc,[authority]);view=self.view(req,plan,authority,desc)
            self.assertEqual(self.actual(req,plan,authority,view),oracle)

    def test_explicit_chunk_revocation_fails_closed_without_rebuilding(self):
        req=self.request(horizon=7);auth=self.authorities([req],[self.plan]);desc=series.series_descriptor([req],IMPL)
        self.prepare(desc,auth);view=self.view(req,self.plan,auth[0],desc)
        chunk=next(d for d in series.dependencies(self.root,desc) if d['kind']==series.CHUNK)
        (Path(self.pool.name)/'revoked'/(key_for(chunk)+'.json')).write_text('{}')
        with patch('research.inputs.construct_rows',side_effect=AssertionError('Revoked reconstruction fallback')):
            with self.assertRaisesRegex(InvalidInput,'revoked'):self.actual(req,self.plan,auth[0],view)

    def test_consumer_cannot_build_and_wrong_job_cannot_read(self):
        req=self.request();auth=self.authorities([req],[self.plan]);desc=series.series_descriptor([req],IMPL);self.prepare(desc,auth);view=self.view(req,self.plan,auth[0],desc)
        with consumer(self.root,IMPL,self.plan,request_id='OTHER'),series.view_context([view]):
            with self.assertRaisesRegex(InvalidInput,'Another job'):series.read(self.root,req)
            with self.assertRaisesRegex(InvalidInput,'explicit producer'):series.build(self.root,desc,authorities=auth)

    def test_p2_authority_precedes_any_label_decode_and_is_own_view_scoped(self):
        req=self.request(phase='P2');auth=self.authorities([req],[self.plan]);desc=series.series_descriptor([req],IMPL)
        with producer(self.root,IMPL),patch('runtime.input_preparation.validate_admission',side_effect=InvalidInput('not admitted')),patch.object(series,'_index',side_effect=AssertionError('Decoded before admission')):
            with self.assertRaisesRegex(InvalidInput,'not admitted'):series.build(self.root,desc,authorities=auth)
        evidence={'request_id':auth[0]['request_id'],'plan_id':self.plan['plan_id'],'phase':'P2','relationship':{'id':'ISOLATED'}}
        with patch('runtime.input_preparation.validate_admission',return_value=evidence):
            self.prepare(desc,auth);view=self.view(req,self.plan,auth[0],desc,admission=evidence)
            oracle=inputs._load_target_verified(self.root,self.plan['members'][0],self.plan,req['inputs']['period'],1)
            self.assertEqual(self.actual(req,self.plan,auth[0],view),oracle)
        with patch('runtime.input_preparation.validate_admission',side_effect=InvalidInput('revoked')):
            with self.assertRaisesRegex(InvalidInput,'revoked'):self.actual(req,self.plan,auth[0],view)

    def test_cancelled_producer_does_not_publish_partial_ready_manifest(self):
        req=self.request();auth=self.authorities([req],[self.plan]);desc=series.series_descriptor([req],IMPL)
        for child in series.dependencies(self.root,desc):self.prepare(child,auth)
        for child in series.dependencies(self.root,desc):self.prepare(child,auth)
        calls=[]
        def cancel():
            calls.append(True)
            if len(calls)>=3:raise InvalidInput('cancelled isolated producer')
        with producer(self.root,IMPL):
            with self.assertRaisesRegex(InvalidInput,'cancelled'):series.build(self.root,desc,authorities=auth,check_cancelled=cancel)
        with self.assertRaises(MissingInput):store.open_artifact(self.root,desc)


    def test_union_cannot_invent_a_broader_job_window(self):
        a=self.variant('2024-01-02','2024-02-01');b=self.variant('2024-01-15','2024-03-01')
        desc=series.series_descriptor([self.request(a,7),self.request(b,7)],IMPL)
        broad=self.variant('2024-01-02','2024-03-01')
        with self.assertRaisesRegex(InvalidInput,'one authorized series window'):
            series.view_descriptor(self.request(broad,7),IMPL,request_id='isolated-broad',plan_id=broad['plan_id'],series=desc)

    def test_revoked_or_corrupt_chunk_is_not_rebuilt_or_an_empty_sample(self):
        req=self.request(horizon=7);auth=self.authorities([req],[self.plan]);desc=series.series_descriptor([req],IMPL)
        self.prepare(desc,auth);view=self.view(req,self.plan,auth[0],desc)
        child=next(d for d in series.dependencies(self.root,desc) if d['kind']==series.CHUNK)
        manifest=store.open_artifact(self.root,child);part=manifest['files']['observations']['chunks'][0]
        path=Path(self.pool.name)/'artifacts'/key_for(child)/part['file'];path.chmod(0o640);path.write_bytes(path.read_bytes()+b'bad')
        with patch('research.inputs.construct_rows',side_effect=AssertionError('Corrupt artifact replay')):
            with self.assertRaises(InvalidInput):self.actual(req,self.plan,auth[0],view)

    def test_conflicting_overlap_blocks_without_blessing_either_value(self):
        req=self.request(horizon=7);auth=self.authorities([req],[self.plan]);desc=series.series_descriptor([req],IMPL);self.prepare(desc,auth)
        original=next(m for m in series.reusable_chunks(self.root,store.open_artifact(self.root,desc)) if m['descriptor']['inputs']['base']['kind']==targets.SPOT)
        rows=list(store.read_rows(self.root,original,'observations'));wrong=deepcopy(rows[0]);wrong['value']='999'
        fake=series.chunk_descriptor(original['descriptor']['inputs']['base'],[wrong['prediction_anchor']],IMPL)
        with producer(self.root,IMPL):
            forged=store.build(self.root,fake,lambda writer:(writer.write_rows('observations',[wrong],date_field='prediction_anchor') or {'row_count':1}))
        extended=self.variant('2024-01-02','2024-03-15');request=self.request(extended,7);authorities=self.authorities([request],[extended]);larger=series.series_descriptor([request],IMPL)
        for child in series.dependencies(self.root,larger):
            if child['kind']!=series.CHUNK:self.prepare(child,authorities)
        chunk=next(d for d in series.dependencies(self.root,larger) if d['kind']==series.CHUNK)
        with producer(self.root,IMPL):
            with self.assertRaisesRegex(InvalidInput,'Conflicting overlapping'):
                series.build(self.root,chunk,authorities=authorities,previous=[original,forged])


class SharedTotalSeriesTests(SharedSeriesTests):
    def setUp(self):
        self.fixture=paired_fixture.PairedTests(methodName='runTest');self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.root=self.fixture.root;self.plan=inputs.resolve_plan(self.root,self.fixture.intent,self.fixture.fixture.profile)
        self.pool=TemporaryDirectory(prefix='gambit-isolated-total-series-');self.addCleanup(self.pool.cleanup)
        self.env=patch.dict(os.environ,GAMBIT_SHARED_INPUTS_DIR=str(Path(self.pool.name).resolve()));self.env.start();self.addCleanup(self.env.stop)

    def test_total_return_equal_original_funding_and_row_lineage(self):
        from data.targets import fx_total
        p=self.variant('2024-01-15','2024-03-01');req=self.request(p,7,total=True);spot=self.request(p,7)
        auth=self.authorities([spot,req],[p,p]);desc=series.series_descriptor([req],IMPL)
        oldspot=inputs._load_target_verified(self.root,p['members'][0],p,req['inputs']['period'],7)[0]
        oracle=fx_total.read(self.root,req['inputs']['total_target']['materialization']['id'],period=req['inputs']['period'],spot_rows=oldspot)
        self.prepare(desc,auth);view=self.view(req,p,auth[1],desc)
        with patch('data.targets.fx_total.construct',side_effect=AssertionError('Warm financing reconstruction')),patch('data.fx_funding._load',side_effect=AssertionError('Warm raw funding')):
            self.assertEqual(self.actual(req,p,auth[1],view),oracle)


    def test_total_extension_reconstructs_only_previously_unverified_anchors(self):
        from data.targets import fx_total
        a=self.variant('2024-01-02','2024-02-01');b=self.variant('2024-01-15','2024-03-01')
        reqs=[self.request(p,7,total=True) for p in (a,b)]
        authorities=self.authorities([self.request(a,7),reqs[0],self.request(b,7),reqs[1]],[a,a,b,b])
        old=series.series_descriptor(reqs[:1],IMPL);self.prepare(old,authorities[:2]);previous=series.reusable_chunks(self.root,store.open_artifact(self.root,old))
        desc=series.series_descriptor(reqs,IMPL)
        with patch('data.targets.fx_total.construct',wraps=fx_total.construct) as arithmetic:
            self.prepare(desc,authorities,previous=previous)
        oldanchors={a for m in previous if m['descriptor']['inputs']['base']['kind']==targets.TOTAL for a in m['descriptor']['inputs']['anchors']}
        chunks=series.reusable_chunks(self.root,store.open_artifact(self.root,desc))
        newanchors={a for m in chunks if m['descriptor']['inputs']['base']['kind']==targets.TOTAL for a in m['descriptor']['inputs']['anchors']}
        constructed={r['prediction_anchor'] for call in arithmetic.call_args_list for r in call.args[1]}
        self.assertEqual(constructed,newanchors-oldanchors)
        self.assertTrue(oldanchors and constructed)
        spot=inputs._load_target_verified(self.root,b['members'][0],b,reqs[1]['inputs']['period'],7)[0]
        oracle=fx_total.read(self.root,reqs[1]['inputs']['total_target']['materialization']['id'],period=reqs[1]['inputs']['period'],spot_rows=spot)
        view=self.view(reqs[1],b,authorities[3],desc)
        self.assertEqual(self.actual(reqs[1],b,authorities[3],view),oracle)

    def test_aligned_samples_and_p1_p2_metrics_evidence_match_original_adapters(self):
        from research.paired_returns import branch_data
        from research.p1_discovery import run_p1
        from research.p2_validation import run_p2
        plan=self.plan
        kernel=self.fixture.fixture.profile['kernel']
        for phase in ('P1','P2'):
            with self.subTest(phase=phase):
                admission=dict(self.fixture.fixture.admit(plan),directions_by_horizon={'1':'POSITIVE','7':'POSITIVE'}) if phase=='P2' else None
                prepared=inputs.prepare_phase(self.root,plan,phase,admission=admission,horizon=1)
                common=inputs.load_phase(self.root,plan,prepared,phase,1,admission)
                expected={family:branch_data(self.root,plan,common,family,phase,1) for family in ('price_return','total_return')}
                reqs=targets.requirements(plan,phase,[1]);authorities=[{'requirement':r,'plan':plan,'request_id':'isolated-aligned'} for r in reqs]
                evidence={'request_id':'isolated-aligned','plan_id':plan['plan_id'],'phase':phase} if phase=='P2' else None
                with patch('runtime.input_preparation.validate_admission',return_value=evidence):
                    views=[]
                    for req,authority in zip(reqs,authorities):
                        desc=series.series_descriptor([req],IMPL);self.prepare(desc,authorities);views.append(self.view(req,plan,authority,desc,admission=evidence))
                    with consumer(self.root,IMPL,plan,request_id='isolated-aligned'),series.view_context(views),patch('research.inputs._load_target_verified',side_effect=AssertionError('Warm original Target verifier')),patch('data.targets.fx_total.construct',side_effect=AssertionError('Warm financing arithmetic')):
                        actualcommon=inputs.load_phase(self.root,plan,prepared,phase,1,admission)
                        actual={family:branch_data(self.root,plan,actualcommon,family,phase,1) for family in expected}
                self.assertEqual(actual,expected)
                for family in expected:
                    kw={'mode':'TS','horizon':1,'members':plan['scope']['members'],'expected_direction':'POSITIVE','profile':dict(kernel,window_start=period_for(plan,phase,1)['start_inclusive'],window_end_exclusive=period_for(plan,phase,1)['end_exclusive'])}
                    compute=run_p1 if phase=='P1' else run_p2
                    if phase=='P2':kw['discovery_effect']=.01
                    self.assertEqual(compute(actual[family]['rows'],**kw),compute(expected[family]['rows'],**kw))

    def test_total_all_horizons_and_funding_gaps_match_original_oracle(self):
        from data import fx_funding
        from data.targets import fx_total
        from data.transformations.identity import reference
        from test_fx_funding import captures
        binding=fx_funding.install(self.root,*captures(start='2024-02-01'))
        plan=deepcopy(self.plan);plan['paired_returns']['funding_snapshot']=binding
        plan['paired_returns']['total_targets']={str(h):fx_total.materialize(self.root,b['materialization'],binding) for h,b in plan['members'][0]['targets'].items()}
        plan['plan_id']=inputs._plan_id(plan)
        found_unavailable=False
        for h in (1,7,21,63,252):
            req=self.request(plan,h,total=True);spot=self.request(plan,h);auth=self.authorities([spot,req],[plan,plan])
            period=req['inputs']['period'];spotrows=inputs._load_target_verified(self.root,plan['members'][0],plan,period,h)[0]
            oracle=fx_total.read(self.root,req['inputs']['total_target']['materialization']['id'],period=period,spot_rows=spotrows)
            found_unavailable|=any(r['reason_code']=='FUNDING_NOT_AVAILABLE' for r in oracle['observations'])
            desc=series.series_descriptor([req],IMPL);self.prepare(desc,auth);view=self.view(req,plan,auth[1],desc)
            self.assertEqual(self.actual(req,plan,auth[1],view),oracle)
        self.assertTrue(found_unavailable)

    def test_sgd_successor_is_date_only_and_values_equal_original_oracle(self):
        from data.targets import fx,fx_total
        from data.fx_records import make_record
        from data.feature_store import FeatureStore
        from data.transformations.identity import reference
        fixture=self.fixture.fixture;prices=fixture.fx.prices
        body=deepcopy(fixture.fx.snapshot_record['body']);body['instrument_id']='USDSGD'
        body['source_metadata']=dict(body.get('source_metadata',{}),base_currency='USD',quote_currency='SGD',unit='SGD_per_USD')
        snapshot=make_record('snapshot_manifest',body);binding=FeatureStore(self.root).install_record(snapshot)
        def price(store,ref,policy,verify_rows=True):
            self.assertEqual(ref,binding);return snapshot,deepcopy(prices) if verify_rows else None
        with patch('data.targets.fx._price_snapshot',side_effect=price),patch('research.inputs._price_snapshot',side_effect=price):
            materialized=fx.materialize(self.root,binding,self.plan['batch_policy'],knowledge_cutoff=self.plan['knowledge_cutoff'])
            plan=deepcopy(self.plan);member=plan['members'][0];member['instrument_id']='USDSGD';member['price_snapshot']=binding
            member['targets']={}
            for result in materialized:
                manifest=json.loads((self.root/'storage/catalog/target_store'/result['materialization']['id']/'manifest.json').read_text())
                definition=series.TargetStore(self.root).resolve(manifest['definition'])
                member['targets'][str(definition['body']['horizon']['amount'])]={'definition':manifest['definition'],'materialization':result['materialization']}
            plan['paired_returns']['total_targets']={str(h):fx_total.materialize(self.root,b['materialization'],plan['paired_returns']['funding_snapshot']) for h,b in member['targets'].items()}
            plan['plan_id']=inputs._plan_id(plan)
            req=self.request(plan,1,total=True);spot=self.request(plan,1);auth=self.authorities([spot,req],[plan,plan]);period=req['inputs']['period']
            spotrows=inputs._load_target_verified(self.root,member,plan,period,1)[0]
            oracle=fx_total.read(self.root,req['inputs']['total_target']['materialization']['id'],period=period,spot_rows=spotrows)
            desc=series.series_descriptor([req],IMPL)
            with patch('data.targets.fx_total.construct',wraps=fx_total.construct) as arithmetic:self.prepare(desc,auth)
            self.assertTrue(arithmetic.call_args_list)
            for call in arithmetic.call_args_list:
                sgd=call.args[2]['SGD'];self.assertTrue(sgd);self.assertIsNone(sgd[-1]['rate_pct']);self.assertGreaterEqual(sgd[-1]['date'],period['end_exclusive'])
            view=self.view(req,plan,auth[1],desc);self.assertEqual(self.actual(req,plan,auth[1],view),oracle)

if __name__=='__main__':unittest.main()
