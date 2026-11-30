"""Persisted native Feature production through the fenced coordinator broker.

The in-process transport restores broker-only native writers at the RPC boundary,
matching the separate producer/coordinator processes without fitting research.
"""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import os
import threading
import shutil
import unittest
from unittest.mock import patch

from data.shared_inputs import producer, consumer, series, store
from data.shared_inputs.contracts import key_for, InvalidInput, MissingInput
from data.alfred_onboarding import Store
from data.feature_store import FeatureStore
from data import lineage_packs,fx_feature_store
from research import inputs
from runtime.worker_pool_registry import Registry, PoolConflict
from runtime.worker_pool_broker import Broker
from services.worker_pool_native import NativeBroker, WorkerChannel, PoolInputAdapter
from services import worker_pool_features as features
import test_research_inputs as fixture_module

IMPL={'profile':'isolated_native_feature_pool','files':{'native.py':'a'*64}}


class NativeFeaturePoolTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixture_module.ResearchInputsTests(methodName='runTest');self.fixture.setUp();self.addCleanup(self.fixture.tearDown)
        self.root=self.fixture.root;self.plan=self.fixture.plan();self.request='isolated-native-feature'
        self.scratch=TemporaryDirectory(prefix='gambit-native-feature-pool-');self.addCleanup(self.scratch.cleanup)
        self.base=Path(self.scratch.name).resolve();self.pool=self.base/'inputs';self.pool.mkdir(mode=0o750)
        self.worker=self.base/'worker';self.worker.mkdir(mode=0o700)
        env=patch.dict(os.environ,GAMBIT_SHARED_INPUTS_DIR=str(self.pool),GAMBIT_FX_LINEAGE_STORAGE='packed_v1');env.start();self.addCleanup(env.stop)
        self.authority={'plan':self.plan,'request_id':self.request,'horizon':1,'admission':None}
        self.desc=features.requirement(self.root,self.plan,'P1',1,IMPL,request_id=self.request)
        self.registry=Registry(self.root);self.registry.start_coordinator(host_boot_id='isolated')
        self.registry.register_worker('worker','session',implementation=IMPL,host_boot_id='isolated',process_identity={'pid':os.getpid(),'start':'isolated'})
        self.registry.set_mode('running')
        self.task=self.registry.add_task(kind='preparation',artifact_key=key_for(self.desc),attempt_id='isolated-build',body={'descriptor':self.desc,'authority':self.authority})
        self.claim=self.registry.claim('worker','session',self.task)
        self.broker=Broker(self.registry,destinations={'research':self.root,'inputs':self.pool},staging=self.base/'broker',worker_staging={'worker':self.worker})
        self.authorities=[]
        def authorize(task,desc):
            self.assertEqual(task['artifact_key'],key_for(desc));self.assertEqual(desc,self.desc)
            features.authorize(self.root,desc,self.authority);self.authorities.append(task['id'])
        self.native=NativeBroker(SimpleNamespace(root=self.root),self.registry,self.broker,shared_authorize=authorize)
        self.original_writers=(Store.install,FeatureStore.writer,lineage_packs.install_records,FeatureStore.verify_closure,fx_feature_store.read_fx_materialization,inputs._feature_lookup,lineage_packs._locked)
        with self.original_writers[1](FeatureStore(self.root)):pass
        parent=self;self.current_publication=None
        class LocalRPC:
            def call(self,operation,payload):
                parent.current_publication=payload.get('metadata',{}).get('native_kind')
                from data.verified_inputs import _DEPENDENCIES
                token=_DEPENDENCIES.set(None)
                try:
                    with patch.object(Store,'install',parent.original_writers[0]),patch.object(FeatureStore,'writer',parent.original_writers[1]),patch.object(lineage_packs,'install_records',parent.original_writers[2]),patch.object(FeatureStore,'verify_closure',parent.original_writers[3]),patch.object(fx_feature_store,'read_fx_materialization',parent.original_writers[4]),patch.object(inputs,'_feature_lookup',parent.original_writers[5]),patch.object(lineage_packs,'_locked',parent.original_writers[6]):
                        return parent.native.handle(operation,payload,parent.claim)
                finally:_DEPENDENCIES.reset(token)
        self.channel=WorkerChannel(LocalRPC(),self.worker)
        evidence=patch('runtime.input_preparation._job_evidence',return_value=({'frozen_plan':self.plan},{'status':'waiting_inputs','cancel_requested':False}));evidence.start();self.addCleanup(evidence.stop)

    def foundation(self):
        req=series.targets.requirements(self.plan,'P1',[1],families=('price_return',))[0]
        desc=series.price_descriptor(series._base(req),IMPL)
        with producer(self.root,IMPL):series.build(self.root,desc)

    def publication(self,desc,stage,manifest):
        return self.channel.call('publish_files',store.publication_proposal(desc,stage,manifest))

    def build(self):
        with producer(self.root,IMPL,self.plan,self.request),series.source_context(self.root,self.plan,'P1',1,request_id=self.request),store.proposal_publication(self.worker,self.publication):
            return features.build(self.root,self.desc,authority=self.authority,channel=self.channel)

    def test_native_feature_prepared_rows_lineage_and_shared_consumer_equal_original(self):
        oracle=self.base/'independent-oracle';shutil.copytree(self.root,oracle)
        expected=inputs.prepare_phase(oracle,self.plan,'P1')
        expected_rows=inputs.load_phase(oracle,self.plan,expected,'P1',1)
        self.foundation()
        with patch('data.fx_feature_store._price_snapshot',side_effect=AssertionError('Raw Feature source verifier repeated')),patch('research.inputs._price_snapshot',side_effect=AssertionError('Raw Target source verifier repeated')),patch('data.lineage_packs._locked',side_effect=AssertionError('Worker attempted locator maintenance')):
            manifest=self.build()
        prepared=store.read_json(self.root,manifest,'prepared');self.assertEqual(prepared,expected)
        with consumer(self.root,IMPL,self.plan,self.request),series.source_context(self.root,self.plan,'P1',1,request_id=self.request):
            self.assertEqual(features.read(self.root,self.desc,plan=self.plan,phase='P1',horizon=1,request_id=self.request),expected)
        # The independently reproduced native store reader validates all original
        # packed lineage/index references and unchanged observations after commit.
        with patch.dict(os.environ,GAMBIT_SHARED_INPUTS_DIR=''):
            self.assertEqual(inputs.load_phase(self.root,self.plan,prepared,'P1',1),expected_rows)
        intents=self.registry.snapshot()['commit_intents'];self.assertTrue(intents);self.assertTrue(all(i['state']=='committed' for i in intents))
        self.assertEqual(any(i['proposal']['metadata'].get('native_kind')=='feature_lineage_pack' for i in intents),os.environ.get('GAMBIT_FX_LINEAGE_STORAGE')=='packed_v1')
        self.assertTrue(self.authorities)

    def test_parallel_native_implementation_blobs_share_exact_existing_bytes_without_retry(self):
        from runtime.worker_pool_broker import witness
        second_plan=inputs.resolve_plan(self.root,dict(self.fixture.intent,expected_direction='NEGATIVE'),self.fixture.profile)
        self.assertNotEqual(second_plan['plan_id'],self.plan['plan_id'])
        other_request='second-native-feature'
        authority={'plan':second_plan,'request_id':other_request,'horizon':1,'admission':None}
        desc=features.requirement(self.root,second_plan,'P1',1,IMPL,request_id=other_request)
        self.registry.register_worker('second','second-session',implementation=IMPL,host_boot_id='isolated',
            process_identity={'pid':os.getpid(),'start':'second'})
        task=self.registry.add_task(kind='preparation',artifact_key=key_for(desc),attempt_id='second-build',
            body={'descriptor':desc,'authority':authority})
        claim=self.registry.claim('second','second-session',task)
        other=self.base/'other-worker';other.mkdir(mode=0o700);self.broker.worker_staging['second']=other
        oracle=self.base/'implementation-oracle';shutil.copytree(self.root,oracle)
        recipe=self.fixture.fx.feature['body']['recipe']
        expected=fx_feature_store._implementation(FeatureStore(oracle),recipe)
        paths=[f"storage/payloads/sha256/{m['blob_sha256'][:2]}/{m['blob_sha256']}.{m['format']}"
               for m in expected['code_artifacts']]
        destination=next(path for path in paths if not (self.root/path).exists())
        prepared=threading.Event();release=threading.Event();errors=[];results={};winner=[]
        original_prepare=self.broker._prepare_install;parent=self;local=threading.local()
        def prepare(proposal,**options):
            value=original_prepare(proposal,**options)
            if proposal['claim']['task_id']==self.task and proposal['files'][0]['destination']==destination:
                self.assertIsNone(value['members'][0]['existing']);prepared.set()
                if not release.wait(20):raise AssertionError('Native implementation race was not released')
            return value
        class RPC:
            def __init__(self,own):self.claim=own
            def call(self,operation,payload):
                value=parent.native.handle(operation,payload,self.claim)
                if (self.claim['task_id']==claim['task_id'] and operation=='publish_files'
                        and payload['files'][0]['destination']==destination):
                    winner.append(witness(parent.root/destination));release.set()
                return value
        class Channels:
            def publish(self,*args,**options):return local.channel.publish(*args,**options)
        channels=[WorkerChannel(RPC(self.claim),self.worker),WorkerChannel(RPC(claim),other)]
        def run(index):
            local.channel=channels[index]
            try:results[index]=fx_feature_store._implementation(FeatureStore(self.root),recipe)
            except BaseException as exc:errors.append(exc);release.set()
        def evidence(root,request_id):
            return ({'frozen_plan':second_plan if request_id==other_request else self.plan},
                    {'status':'waiting_inputs','cancel_requested':False})
        # Both real native constructors use the producer publication hook. The
        # local transport keeps the coordinator's actual Feature writer enabled;
        # production has separate confined producer and coordinator processes.
        with patch('runtime.input_preparation._job_evidence',side_effect=evidence), \
                features.brokered_features(self.root,Channels()), \
                patch.object(FeatureStore,'writer',self.original_writers[1]), \
                patch.object(self.broker,'_prepare_install',side_effect=prepare):
            first=threading.Thread(target=run,args=(0,));second=threading.Thread(target=run,args=(1,))
            first.start()
            try:
                self.assertTrue(prepared.wait(20));second.start();first.join(30);second.join(30)
            finally:
                release.set();first.join(5)
                if second.ident is not None:second.join(5)
        self.assertFalse(first.is_alive());self.assertFalse(second.is_alive());self.assertEqual(errors,[])
        self.assertEqual(results,{0:expected,1:expected});self.assertEqual(len(winner),1)
        intents=self.registry.snapshot()['commit_intents'];self.assertTrue(all(i['state']=='committed' for i in intents))
        raced=next(i for i in intents if i['task_id']==self.task and i['proposal']['files'][0]['destination']==destination)
        item=raced['proposal']['installation']['members'][0]
        self.assertEqual(item['existing'],winner[0]);self.assertNotEqual(item['candidate_witness'][:2],winner[0][:2])
        self.assertEqual(witness(self.root/destination),winner[0]);self.assertEqual(list(self.broker.staging.iterdir()),[])
        self.assertEqual(len(intents),2*(len(expected['code_artifacts'])+len(expected['environment_artifacts'])))

    def test_loose_native_lineage_has_same_prepared_samples_and_original_identities(self):
        with patch.dict(os.environ,GAMBIT_FX_LINEAGE_STORAGE='loose'):
            self.test_native_feature_prepared_rows_lineage_and_shared_consumer_equal_original()

    def test_packed_lineage_ack_recovery_rebuilds_only_native_index_without_arithmetic(self):
        class SimulatedProcessExit(BaseException):pass
        self.foundation()
        def die(point,detail):
            if point=='files_installed' and self.current_publication=='feature_lineage_pack':raise SimulatedProcessExit()
        self.broker.crash_hook=die
        with self.assertRaises(SimulatedProcessExit):self.build()
        pending=[i for i in self.registry.snapshot()['commit_intents'] if i['state']=='accepted']
        self.assertEqual(len(pending),1);self.assertEqual(pending[0]['proposal']['metadata']['native_kind'],'feature_lineage_pack')
        self.broker.crash_hook=lambda *args:None
        fresh=NativeBroker(SimpleNamespace(root=self.root),self.registry,self.broker,shared_authorize=self.native.shared_authorize)
        self.registry.set_mode('paused')
        with patch('data.fx_feature_store._calculate',side_effect=AssertionError('Recovery recalculated Feature')):
            result=fresh.reconcile()
        self.assertEqual([r['state'] for r in result],['committed'])
        self.assertTrue((self.root/lineage_packs.INDEX).exists())
        for ref in pending[0]['proposal']['validated']['references']:
            self.assertEqual(FeatureStore(self.root).resolve(ref)['body']['operation'],self.plan['members'][0]['feature'])

    def test_external_stored_feature_prepared_and_phase_reads_equal_native_without_materialization(self):
        from test_external_feature_alignment import merge_external,install_policy
        from data.transformations.identity import reference
        args,_=merge_external(self.root)
        profile=install_policy(self.root,self.fixture.profile)
        intent=dict(self.fixture.intent,feature={k:args['feature'][k] for k in ('id','version')})
        self.plan=inputs.resolve_plan(self.root,intent,profile)
        self.assertEqual(self.plan['application_class'],'external_stored_feature_to_individual_ts')
        self.registry.release(self.claim)
        self.foundation()
        def ensure(desc,authority):
            try:return store.open_artifact(self.root,desc)
            except MissingInput:pass
            while True:
                children=series.dependencies(self.root,desc)
                for child in children:ensure(child,authority)
                if children==series.dependencies(self.root,desc):break
            with producer(self.root,IMPL):return series.build(self.root,desc,authorities=[authority])
        with patch('runtime.input_preparation._job_evidence',side_effect=lambda *a:({'frozen_plan':self.plan},{'status':'waiting_inputs','cancel_requested':False})):
            for phase in ('P1','P2'):
                with self.subTest(phase=phase):
                    admission=self.fixture.admit(self.plan) if phase=='P2' else None
                    expected=inputs.prepare_phase(self.root,self.plan,phase,admission=admission,horizon=1)
                    expected_rows=inputs.load_phase(self.root,self.plan,expected,phase,1,admission)
                    self.authority={'plan':self.plan,'request_id':self.request,'horizon':1,'admission':admission}
                    evidence={'request_id':self.request,'plan_id':self.plan['plan_id'],'phase':phase} if phase=='P2' else None
                    with patch('runtime.input_preparation.validate_admission',return_value=evidence):
                        self.desc=features.requirement(self.root,self.plan,phase,1,IMPL,request_id=self.request,admission=admission)
                        self.task=self.registry.add_task(kind='preparation',artifact_key=key_for(self.desc),attempt_id='external-'+phase,body={'descriptor':self.desc,'authority':self.authority})
                        self.claim=self.registry.claim('worker','session',self.task);self.channel.checkpoint=None
                        with producer(self.root,IMPL,self.plan,self.request),store.proposal_publication(self.worker,self.publication),patch('data.feature_store.publish_feature',side_effect=AssertionError('Stored Feature was rematerialized')):
                            manifest=features.build(self.root,self.desc,authority=self.authority,channel=self.channel)
                        self.assertEqual(store.read_json(self.root,manifest,'prepared'),expected)
                        requirement=series.targets.requirements(self.plan,phase,[1],families=('price_return',))[0]
                        authority=dict(self.authority,requirement=requirement)
                        desc=series.series_descriptor([requirement],IMPL);ensure(desc,authority)
                        view=series.make_view(self.root,requirement,IMPL,plan=self.plan,request_id=self.request,series=desc,admission=admission);ensure(view,authority)
                        with consumer(self.root,IMPL,self.plan,self.request),series.view_context([view]),patch('research.inputs.prepare_phase',side_effect=AssertionError('Consumer prepared inline')),patch('research.inputs._load_target_verified',side_effect=AssertionError('Consumer reconstructed Targets')):
                            prepared=features.read(self.root,self.desc,plan=self.plan,phase=phase,horizon=1,request_id=self.request,admission=admission)
                            self.assertEqual(PoolInputAdapter(self.channel).load_phase(self.root,self.plan,prepared,phase,1,admission),expected_rows)
                    self.registry.release(self.claim,completed=True)

    def test_research_role_cannot_publish_feature_records(self):
        self.registry.release(self.claim,completed=True)
        research=self.registry.add_task(kind='research',request_id='other',phase='P1',attempt_id='attempt',body={})
        claim=self.registry.claim('worker','session',research)
        with self.assertRaisesRegex(PoolConflict,'own preparation claim'):
            self.native._feature_authority(self.registry.verify(claim))

    def test_feature_preparation_missing_source_yields_without_inline_verification(self):
        with patch('data.fx_feature_store._price_snapshot',side_effect=AssertionError('Unclaimed source reconstruction')):
            from data.shared_inputs import MissingInput
            with self.assertRaises(MissingInput):self.build()
        self.assertFalse(self.registry.snapshot()['commit_intents'])


if __name__=='__main__':unittest.main()
