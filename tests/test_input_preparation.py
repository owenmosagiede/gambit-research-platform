"""External preparation queue and P2 authority from actual saved P1 records."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4
import json
import os

from data import fx_funding
from data.shared_inputs import funding,store,targets
from data.shared_inputs.contracts import InvalidInput,key_for
from research.contracts import DISCOVERY_DIRECTION,ResearchError,digest,ref
from runtime import input_preparation as prep
from runtime.research_jobs import ResearchJobs,implementation
from test_fx_funding import captures
from test_research_runtime import KernelSpy


class FundingPreparationQueueTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        base=Path(self.tmp.name).resolve();self.root=base/'research';self.root.mkdir()
        self.shared=base/'shared';self.env=patch.dict(os.environ,{'GAMBIT_SHARED_INPUTS_DIR':str(self.shared)})
        self.env.start();self.addCleanup(self.env.stop)
        self.binding=fx_funding.install(self.root,*captures('2024-01-01','2024-01-12'))
        self.impl=implementation();self.plan={'carry_source':{'funding_snapshot':self.binding}}

    def request(self,**kwargs):
        return prep.request_requirement(self.root,funding.requirement(self.binding),self.impl,
                                        kwargs.pop('plan',self.plan),'P1',**kwargs)

    def test_two_requesters_and_plans_share_one_external_funding_build(self):
        first=self.request(request_id=str(uuid4()))
        second=self.request(plan={'paired_returns':{'funding_snapshot':self.binding}},request_id=str(uuid4()))
        self.assertEqual(first['id'],second['id'])
        self.assertEqual(len(list((self.shared/'requests').glob('*.json'))),1)
        self.assertEqual(prep.status(self.root,first)['state'],'pending')
        with patch.object(fx_funding,'_load',wraps=fx_funding._load) as oracle:
            result=prep.process_pending(self.root,limit=1)
            self.assertEqual([r['state'] for r in result],['ready'])
            self.assertEqual(oracle.call_count,1)
            self.assertEqual(prep.process_pending(self.root,limit=1),[])
            self.assertEqual(oracle.call_count,1)
        self.assertEqual(prep.status(self.root,first)['state'],'ready')
        self.assertEqual(prep.status(self.root,second)['state'],'ready')
        with patch.object(store,'open_artifact',side_effect=AssertionError('idle publication re-audit')):
            self.assertEqual(prep.process_pending(self.root,limit=1),[])
        self.assertFalse((self.root/'storage/catalog/operations/jobs').exists())
        self.assertFalse((self.root/'storage/catalog/trial_ledger').exists())

    def test_failure_is_retained_and_not_automatically_retried(self):
        receipt=self.request()
        with patch.object(fx_funding,'_load',side_effect=ValueError('synthetic source mismatch')) as oracle:
            result=prep.process_pending(self.root,limit=1)
            self.assertEqual(result[0]['state'],'failed')
            self.assertEqual(prep.status(self.root,receipt)['state'],'failed')
            self.assertEqual(prep.process_pending(self.root,limit=1),[])
            self.assertEqual(oracle.call_count,1)

    def test_corrupt_ready_publication_blocks_and_other_task_can_progress(self):
        first=self.request();prep.process_pending(self.root,limit=1)
        manifest=store.open_artifact(self.root,funding.descriptor(self.binding,self.impl))
        chunk=manifest['files']['rates_EUR']['chunks'][0]
        path=self.shared/'artifacts'/key_for(manifest['descriptor'])/chunk['file']
        path.chmod(0o640);path.write_bytes(b'corrupt');path.chmod(0o440)
        self.assertEqual(prep.status(self.root,first)['state'],'invalid')
        other=fx_funding.install(self.root,*captures('2024-01-01','2024-01-15'))
        second=prep.request_requirement(self.root,funding.requirement(other),self.impl,
                {'carry_source':{'funding_snapshot':other}},'P1')
        result=prep.process_pending(self.root,limit=2,audit_ready=True)
        self.assertIn('ready',[r['state'] for r in result])
        self.assertEqual(prep.status(self.root,first)['state'],'invalid')
        self.assertEqual(prep.status(self.root,second)['state'],'ready')

    def test_changed_implementation_fails_before_running_source_verifier(self):
        receipt=self.request();changed=deepcopy(self.impl);changed['numeric_environment']['python']+=' changed'
        with patch('runtime.research_jobs.implementation',return_value=changed):
            with patch.object(fx_funding,'_load',side_effect=AssertionError('wrong implementation executed')):
                prep.process_pending(self.root,limit=1)
        state=prep.status(self.root,receipt)
        self.assertEqual(state['state'],'failed')
        self.assertEqual(state['blockers'][0]['code'],'PREPARATION_IMPLEMENTATION_CHANGED')
        path=self.shared/'state'/(receipt['tasks'][0]['id']+'.json')
        before=(path.read_bytes(),path.stat().st_mtime_ns)
        self.assertEqual(prep.process_pending(self.root,limit=1),[])
        self.assertEqual(before,(path.read_bytes(),path.stat().st_mtime_ns))

    def test_requirement_and_receipt_cannot_substitute_other_inputs(self):
        other=dict(self.binding,id='SNAPSHOT_'+'0'*64)
        with self.assertRaises(ResearchError):
            prep.request_requirement(self.root,funding.requirement(other),self.impl,self.plan,'P1')
        receipt=self.request();forged=deepcopy(receipt)
        forged['tasks'][0]['descriptor']=funding.descriptor(other,self.impl)
        with self.assertRaises(ResearchError):prep.status(self.root,forged)


class SavedAdmissionPreparationTests(TestCase):
    def setUp(self):
        # The fixture publishes real synthetic prices, Features, Targets and
        # funding inputs. KernelSpy isolates the admission policy arithmetic.
        from test_paired_returns import PairedTests
        self.fixture=PairedTests(methodName='runTest');self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups);self.root=self.fixture.root
        self.temp=TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.shared=Path(self.temp.name).resolve()/'shared'
        self.env=patch.dict(os.environ,{'GAMBIT_SHARED_INPUTS_DIR':str(self.shared)})
        self.env.start();self.addCleanup(self.env.stop)
        (self.root/'config/research_execution.json').write_text(json.dumps(self.fixture.fixture.profile))

    def execute_discovery(self,admitted=('price_return','total_return'),*,partial=False,run=True):
        class Kernels(KernelSpy):
            def run_p1(inner,rows,**kwargs):
                count=len([c for c in inner.calls if c[0]=='P1'])
                if partial and count>=2:raise RuntimeError('Stop before remaining discovery branches')
                family='price_return' if count%2==0 else 'total_return'
                value=super(Kernels,inner).run_p1(rows,**kwargs)
                value['admission']='admitted' if kwargs['horizon']==1 and family in admitted else 'rejected'
                value['metrics']['primary_effect']=1 if family=='price_return' else -2
                return value
            def run_p2(inner,rows,**kwargs):
                raise RuntimeError('Fixture stops after saved discovery; no P2 calculation')
        self.jobs=ResearchJobs(self.root,kernels=Kernels());self.addCleanup(self.jobs.close)
        self.rid=str(uuid4());intent=dict(self.fixture.intent,request_id=self.rid)
        with patch.dict(os.environ,{'GAMBIT_SHARED_INPUTS_DIR':''}):
            with (patch('research.contracts.profile_blockers',return_value=[]),
                  patch('runtime.research_jobs.profile_blockers',return_value=[])):
                self.jobs.submit(intent)
                if run:self.jobs.run_pending_once()
        self.plan=self.jobs._submission(self.rid)['frozen_plan']
        self.impl=self.jobs._submission(self.rid)['implementation']
        return self.plan

    def token(self,family,direction):
        return {'plan_id':self.plan['plan_id'],'admitted_horizons':[1],
                'target_family':family,'directions_by_horizon':{'1':direction}}

    def validate(self,kind,token=None,*,plan=None,request_id=None,horizon=1):
        return prep.validate_admission(self.root,plan or self.plan,horizon,
                requirement_kind=kind,request_id=request_id or self.rid,admission=token)

    def test_total_only_admission_authorizes_its_spot_prerequisite_and_total(self):
        self.execute_discovery(('total_return',))
        token=self.token('total_return','NEGATIVE')
        for kind in ['spot_target_phase','total_target_phase']:
            evidence=self.validate(kind,token)
            self.assertEqual(evidence['authorizing_target_family'],'total_return')
            self.assertEqual(evidence['direction'],'NEGATIVE')
        before={p:p.read_bytes() for p in (self.root/'storage/catalog/operations/jobs').glob('*.json')}
        receipt=prep.request(self.root,self.plan,self.impl,phase='P2',horizons=[1],admission=token,request_id=self.rid)
        kinds={r['kind'] for r in receipt['requirements']}
        self.assertEqual(kinds,{'funding','spot_target_phase','total_target_phase'})
        self.assertEqual(before,{p:p.read_bytes() for p in before})

    def test_spot_only_admission_does_not_grant_total_return(self):
        self.execute_discovery(('price_return',));token=self.token('price_return','POSITIVE')
        self.assertEqual(self.validate('spot_target_phase',token)['authorizing_target_family'],'price_return')
        with self.assertRaises(ResearchError):self.validate('total_target_phase',token)
        receipt=prep.request(self.root,self.plan,self.impl,phase='P2',horizons=[1],admission=token,request_id=self.rid)
        self.assertEqual({r['kind'] for r in receipt['requirements']},{'funding','spot_target_phase'})

    def test_forged_token_without_saved_admission_is_denied(self):
        self.execute_discovery(run=False)
        with self.assertRaises(ResearchError):self.validate('total_target_phase',self.token('total_return','NEGATIVE'))
        with self.assertRaises(ResearchError):
            prep.request(self.root,self.plan,self.impl,phase='P2',horizons=[1],
                         admission=self.token('total_return','NEGATIVE'),request_id=self.rid)

    def test_partial_paired_discovery_cannot_open_any_p2_view(self):
        self.execute_discovery(partial=True)
        with self.assertRaisesRegex(ResearchError,'all paired P1'):
            self.validate('spot_target_phase',self.token('price_return','POSITIVE'))

    def test_wrong_direction_horizon_period_and_requester_are_denied(self):
        self.execute_discovery(('total_return',))
        with self.assertRaises(ResearchError):self.validate('total_target_phase',self.token('total_return','POSITIVE'))
        with self.assertRaises(ResearchError):self.validate('total_target_phase',self.token('total_return','NEGATIVE'),horizon=7)
        changed=deepcopy(self.plan);changed['periods']['P2']['end_exclusive']='2024-04-01'
        changed.pop('plan_id');changed['plan_id']='RESEARCH_PLAN_'+digest(changed)
        with self.assertRaises(ResearchError):self.validate('total_target_phase',plan=changed)
        other=str(uuid4())
        with patch.dict(os.environ,{'GAMBIT_SHARED_INPUTS_DIR':''}):
            with patch('research.contracts.profile_blockers',return_value=[]):
                self.jobs.submit(dict(self.fixture.intent,target_family='price_return',request_id=other))
        with self.assertRaises(ResearchError):self.validate('total_target_phase',request_id=other)

    def test_different_phase_requirement_is_rejected_before_queue_publication(self):
        self.execute_discovery(('total_return',));token=self.token('total_return','NEGATIVE')
        requirement=next(r for r in targets.requirements(self.plan,'P2',[1]) if r['kind']=='total_target_phase')
        requirement['inputs']['period']['end_exclusive']='2024-04-01'
        with self.assertRaises(ResearchError):
            prep.request_requirement(self.root,requirement,self.impl,self.plan,'P2',admission=token,request_id=self.rid)

    def test_saved_p1_cannot_substitute_another_research_spec_or_target_binding(self):
        self.execute_discovery(('total_return',))
        job=self.jobs._read_job(self.rid);original_links=deepcopy(job['results'])
        for change in ['research_spec','targets']:
            links=deepcopy(original_links)
            for index,binding in enumerate(links):
                link=self.jobs.store.resolve('link',binding)['body']
                relation=self.jobs.store.resolve('relationship',link['relationship'])['body']
                if relation['horizon']!=1 or relation['target_family']!='total_return':continue
                p1=self.jobs.store.resolve('trial',link['trial_results'][0]);key=deepcopy(p1['scientific_key'])
                if change=='research_spec':key['research_spec']['content_sha256']='0'*64
                else:key['targets'][0]['binding']['materialization']['content_sha256']='0'*64
                replacement=self.jobs.store.put('trial',key,deepcopy(p1['body']))
                decision=self.jobs.store.resolve('admission',link['admission_results'][0])
                body=deepcopy(decision['body']);body['trial']=ref(replacement)
                decision=self.jobs.store.put('admission',{'trial':ref(replacement)},body)
                body=deepcopy(link);body['trial_results']=[ref(replacement)];body['admission_results']=[ref(decision)]
                links[index]=ref(self.jobs.store.put('link',body,body));break
            self.jobs._update(self.rid,results=links)
            with self.assertRaisesRegex(ResearchError,'provenance'):
                self.validate('total_target_phase',self.token('total_return','NEGATIVE'))
            self.jobs._update(self.rid,results=deepcopy(original_links))
