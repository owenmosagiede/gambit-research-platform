"""Operation-local immutable verification reuse and acceptance-fence evidence."""
from copy import deepcopy
from contextvars import copy_context
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread, Event
import json
import os
import unittest
from unittest.mock import patch

from research.contracts import canonical, ref, ResearchError
from research.store import ResearchStore, artifact_value, install_bytes
from research.record_reads import operation, current, ChangedRecord
from research.record_reads import RecordReads
from data import verified_inputs as vi
from data.catalog_reads import catalog_reads
import test_worker_pool_mutations as fixture
from services import worker_pool_mutations as mutations
from runtime.worker_pool_registry import PoolConflict


class RecordReadTests(unittest.TestCase):
    def setUp(self):
        temporary=TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name).resolve(); self.store=ResearchStore(self.root)
        self.value=self.store.put('relationship',{'label':'café'},{'nested':{'n':[1,2]}})
        self.binding=ref(self.value); self.path=self.store.path('relationship',self.value['id'])

    def test_one_verification_full_reference_every_hit_and_private_return_values(self):
        with patch.object(self.store,'_verify_record',wraps=self.store._verify_record) as verify:
            with operation(self.root) as scope:
                first=self.store.resolve('relationship',self.binding)
                first['body']['nested']['n'].append(3)
                self.assertEqual(self.store.get('relationship',self.value['id']),self.value)
                for changed in ({**self.binding,'version':'2.0.0'},
                                {**self.binding,'content_sha256':'0'*64},
                                {**self.binding,'extra':'untrusted'},
                                {'id':self.value['id']}):
                    with self.assertRaises(ResearchError):self.store.resolve('relationship',changed)
                self.assertEqual(verify.call_count,1)
            self.assertFalse(scope.values); self.assertEqual(scope.bytes,0)
            self.assertTrue(scope.proof.files)
            self.store.resolve('relationship',self.binding)
            with operation(self.root):self.store.resolve('relationship',self.binding)
            self.assertEqual(verify.call_count,3)

    def test_native_accepted_surrogate_strings_preserve_exact_return_types(self):
        value=self.store.put('trial',{'surrogate':'\ud800'},{'text':'\udfff'})
        with operation(self.root):
            self.assertEqual(self.store.resolve('trial',ref(value)),value)
            returned=self.store.resolve('trial',ref(value))
            self.assertEqual(returned,value);self.assertIsInstance(returned['body']['text'],str)

    def test_native_accepted_nested_reference_cannot_alias_the_private_binding(self):
        from research.contracts import digest
        value=self.store.put('trial',{'nested_version':1},{})
        value['version']=['native-accepted',{'nested':[1]}]
        value['record_sha256']=digest({k:v for k,v in value.items() if k!='record_sha256'})
        self.store.path('trial',value['id']).write_bytes(canonical(value)+b'\n')
        binding=ref(value)
        self.assertEqual(self.store.resolve('trial',binding),value)
        with operation(self.root):
            first=self.store.get('trial',value['id'])
            first['version'][1]['nested'].append(2)
            forged=deepcopy(binding);forged['version']=first['version']
            with self.assertRaises(ResearchError):self.store.resolve('trial',forged)
            hit=self.store.resolve('trial',binding)
            self.assertEqual(hit,value)
            hit['version'][1]['nested'].append(3)
            self.assertEqual(self.store.resolve('trial',binding),value)

    def test_same_operation_valid_record_replacement_cannot_rebind_first_observation(self):
        with self.assertRaises(ChangedRecord):
            with operation(self.root):
                self.store.get('relationship',self.value['id'])
                changed=deepcopy(self.value);changed['body']['nested']['n']=[3,4]
                from research.contracts import digest
                changed['record_sha256']=digest({k:v for k,v in changed.items() if k!='record_sha256'})
                old=self.path.stat();self.path.write_bytes(canonical(changed)+b'\n');os.utime(self.path,ns=(old.st_atime_ns,old.st_mtime_ns))
                self.store.get('relationship',self.value['id'])

    def test_delete_recreate_and_ancestor_swap_are_rejected(self):
        for action in ('recreate','ancestor'):
            with self.subTest(action=action),self.assertRaises(ChangedRecord):
                with operation(self.root):
                    self.store.get('relationship',self.value['id'])
                    if action=='recreate':
                        data=self.path.read_bytes();self.path.unlink();self.path.write_bytes(data)
                    else:
                        parent=self.path.parent;old=parent.with_name(parent.name+'-original')
                        parent.rename(old);parent.symlink_to(old,target_is_directory=True)
                    self.store.get('relationship',self.value['id'])
            if action=='ancestor':
                parent.unlink();old.rename(parent)

    def test_preexisting_lexical_authority_symlink_cannot_retarget_to_another_valid_record(self):
        from research.contracts import digest
        logical=self.root/'storage/catalog/signal_library/relationships'
        first=logical.with_name('first');second=logical.with_name('second')
        logical.rename(first);second.mkdir();logical.symlink_to(first,target_is_directory=True)
        changed=deepcopy(self.value);changed['body']['nested']['n']=[3,4]
        changed['record_sha256']=digest({k:v for k,v in changed.items() if k!='record_sha256'})
        (second/self.path.name).write_bytes(canonical(changed)+b'\n')
        with self.assertRaises(ChangedRecord):
            with operation(self.root):
                self.store.get('relationship',self.value['id'])
                logical.unlink();logical.symlink_to(second,target_is_directory=True)
                self.store.get('relationship',self.value['id'])
        self.assertEqual(self.store.get('relationship',self.value['id']),changed)

    def test_resolution_race_is_inside_the_first_lexical_witness(self):
        logical=self.path.parent;first=logical.with_name('first');second=logical.with_name('second')
        logical.rename(first);second.mkdir();logical.symlink_to(first,target_is_directory=True)
        (second/self.path.name).write_bytes((first/self.path.name).read_bytes())
        original=self.store.path;calls=[]
        def resolve(*args):
            value=original(*args);calls.append(value)
            if len(calls)==2:
                logical.unlink();logical.symlink_to(second,target_is_directory=True)
            return value
        with patch.object(self.store,'path',side_effect=resolve),self.assertRaises(ChangedRecord):
            with operation(self.root):self.store.get('relationship',self.value['id'])

    def test_oversize_and_negative_misses_keep_proof_and_do_not_cache(self):
        with patch.object(self.store,'_verify_record',wraps=self.store._verify_record) as verify:
            with operation(self.root,max_bytes=1) as scope:
                self.assertIsNone(self.store.find('admission',{'later':1}))
                created=self.store.put('admission',{'later':1},{'admitted':True})
                self.assertEqual(self.store.find('admission',{'later':1}),created)
                self.store.get('relationship',self.value['id']);self.store.get('relationship',self.value['id'])
                self.assertFalse(scope.values)
            self.assertEqual(verify.call_count,3)
            self.assertIn(str(self.path),scope.proof.files)
        self.path.write_bytes(b'corrupt')
        with self.assertRaises(ChangedRecord):scope.proof.recheck()

    def test_entry_and_witness_bounds_bypass_value_reuse_without_losing_proof(self):
        other=self.store.put('trial',{'second':1},{})
        with operation(self.root,max_entries=1,max_entry_paths=1) as scope:
            self.store.get('relationship',self.value['id']);self.store.get('trial',other['id'])
            self.assertEqual(len(scope.values),0)
            self.assertEqual(len(scope.proof.files),2)
        with self.assertRaisesRegex(ResearchError,'read-proof budget'):
            with operation(self.root,max_proof_paths=1):self.store.get('relationship',self.value['id'])
        with self.assertRaisesRegex(ResearchError,'read-proof budget'):
            with operation(self.root,max_proof_bytes=1):self.store.get('relationship',self.value['id'])
        with operation(self.root,max_bytes=1000) as scope:
            self.store.get('relationship',self.value['id'])
            self.assertFalse(scope.values,'Witness metadata must count towards the cache limit')
            self.assertGreater(scope.proof.retained_bytes,1000)

    def test_root_thread_exception_and_nested_lifetimes(self):
        with operation(self.root) as first:
            self.store.get('relationship',self.value['id'])
            with operation(self.root) as nested:self.assertIs(nested,first)
            seen=[]
            thread=Thread(target=lambda:seen.append(current(self.root)))
            thread.start();thread.join();self.assertEqual(seen,[None])
            inherited=copy_context()
            thread=Thread(target=lambda:inherited.run(lambda:seen.append(current(self.root))))
            thread.start();thread.join();self.assertEqual(seen,[None,None])
            with TemporaryDirectory() as folder,operation(folder) as other:
                self.assertIsNot(first,other);self.assertIsNone(current(self.root))
            self.assertIs(current(self.root),first)
        inherited.run(lambda:self.assertIsNone(current(self.root)))
        inherited.run(lambda:self.store.get('relationship',self.value['id']))
        self.assertFalse(first.values)
        with self.assertRaisesRegex(RuntimeError,'fixture'):
            with operation(self.root) as failed:
                self.store.get('relationship',self.value['id']);raise RuntimeError('fixture')
        self.assertFalse(failed.values);self.assertIsNone(current(self.root))

    def test_generic_event_cache_is_not_activated_and_hits_propagate_outer_reads(self):
        with vi.execution_inputs(self.root,{'fixture':1}),vi.phase_inputs(self.root,{'plan_id':'fixture','periods':{'P1':{'end_exclusive':'2020-01-02'}}},'P1'):
            self.assertIsNone(vi.dependency_capture())
            with operation(self.root):
                self.store.get('relationship',self.value['id'])
                self.assertIsNone(vi.dependency_capture())
                with catalog_reads(self.root) as ui:
                    self.store.get('relationship',self.value['id'])
                    self.assertIn(self.path,ui.files)
                dependencies={};token=vi._DEPENDENCIES.set(dependencies)
                try:self.store.get('relationship',self.value['id'])
                finally:vi._DEPENDENCIES.reset(token)
                self.assertIn(str(self.path),dependencies)

    def test_artifact_payloads_and_manifest_are_verified_once_and_fenced(self):
        artifact=self.store.artifact({'artifact':1},{'sample':{'n':1.25}});binding=ref(artifact)
        with patch.object(self.store,'_verify_artifact',wraps=self.store._verify_artifact) as verify:
            with operation(self.root) as scope:
                a=self.store.verify_artifact(binding);a['members'].clear()
                self.assertEqual(self.store.verify_artifact(binding),artifact)
                with self.assertRaises(ResearchError):self.store.verify_artifact({**binding,'version':'different'})
                self.assertEqual(verify.call_count,1)
            member=artifact['members'][0];sha=member['blob_sha256']
            payload=self.root/f'storage/payloads/sha256/{sha[:2]}/{sha}.json'
            self.assertIn(str(payload),scope.proof.files)
            old=payload.stat();data=payload.read_bytes();payload.write_bytes(data.replace(b'1.25',b'2.25'));os.utime(payload,ns=(old.st_atime_ns,old.st_mtime_ns))
            with self.assertRaises(ChangedRecord):scope.proof.recheck()

    def test_artifact_manifest_change_and_large_member_readset_fail_closed(self):
        artifact=self.store.artifact({'artifact':2},{str(i):{'n':i} for i in range(8)})
        binding=ref(artifact)
        with operation(self.root,max_entry_paths=2) as scope:
            self.store.verify_artifact(binding)
            self.assertFalse(scope.values)
            self.assertEqual(len(scope.proof.files),9)
        manifest=self.root/'storage/catalog/trial_artifacts'/artifact['id']/'manifest.json'
        old=manifest.stat();manifest.write_bytes(manifest.read_bytes());os.utime(manifest,ns=(old.st_atime_ns,old.st_mtime_ns))
        with self.assertRaises(ChangedRecord):scope.proof.recheck()

    def test_accepted_noncanonical_manifest_numeric_types_are_preserved(self):
        payload=self.store.payload('sample',{})
        manifest=artifact_value({'float':1},[payload]);manifest['metadata']=1.25
        from research.contracts import digest
        manifest['id']='ARTIFACT_'+digest({k:v for k,v in manifest.items() if k!='id'})
        path=self.root/'storage/catalog/trial_artifacts'/manifest['id']/'manifest.json'
        install_bytes(path,json.dumps(manifest).encode())
        with operation(self.root):
            self.assertEqual(self.store.verify_artifact(ref(manifest))['metadata'],1.25)
            self.assertIsInstance(self.store.verify_artifact(ref(manifest))['metadata'],float)

    def test_multilink_without_existing_safe_lock_fails_without_creating_it(self):
        alias=self.path.with_suffix('.hardlink');os.link(self.path,alias)
        lock=self.root/'storage/catalog/operations/research-writer.lock'
        with self.assertRaises(FileNotFoundError):
            with operation(self.root):self.store.get('relationship',self.value['id'])
        self.assertFalse(lock.exists())
        lock.parent.mkdir(parents=True);target=lock.with_name('other.lock');target.touch();lock.symlink_to(target)
        with self.assertRaisesRegex(ResearchError,'Unsafe'):
            with operation(self.root):self.store.get('relationship',self.value['id'])

    def test_actual_committed_publication_retires_before_first_read_witness(self):
        import test_worker_pool_broker as broker_fixture
        from research.store import record_value,lock
        fixture_case=broker_fixture.BrokerTests(methodName='runTest');fixture_case.setUp()
        self.addCleanup(fixture_case.doCleanups)
        root=fixture_case.root.resolve();store=ResearchStore(root)
        value=record_value('relationship',{'retirement':1},{'body':'unchanged'})
        destination=store.path('relationship',value['id']).relative_to(root).as_posix()
        files=[fixture_case.file('record',canonical(value)+b'\n',destination)]
        committed,release,barrier,done=Event(),Event(),Event(),Event();errors=[];proofs=[]
        with lock(root,'research-writer'):pass
        def hook(point,detail):
            if point=='commit_durable':
                committed.set()
                if not release.wait(5):raise RuntimeError('Test did not release committed publisher')
        fixture_case.broker.crash_hook=hook
        def publish():
            try:fixture_case.broker.publish(fixture_case.claim,files,validate=broker_fixture.native_validate,
                acknowledge=lambda *a:{'saved':True},publication_guard=lambda:lock(root,'research-writer'))
            except BaseException as exc:errors.append(exc)
        original=RecordReads._settle_publication
        def settle(reads):barrier.set();return original(reads)
        def read():
            try:
                with operation(root) as scope:
                    self.assertEqual(store.resolve('relationship',ref(value)),value)
                    self.assertEqual(store.resolve('relationship',ref(value)),value)
                scope.proof.recheck();proofs.append(scope.proof)
            except BaseException as exc:errors.append(exc)
            finally:done.set()
        publisher=Thread(target=publish);publisher.start()
        self.assertTrue(committed.wait(5));self.assertEqual(store.path('relationship',value['id']).stat().st_nlink,2)
        with patch.object(RecordReads,'_settle_publication',settle):
            reader=Thread(target=read);reader.start()
            try:
                self.assertTrue(barrier.wait(5));self.assertFalse(done.is_set())
            finally:release.set()
            publisher.join(5);reader.join(5)
        self.assertFalse(publisher.is_alive());self.assertFalse(reader.is_alive())
        self.assertEqual(errors,[]);self.assertEqual(len(proofs),1)
        self.assertEqual(store.path('relationship',value['id']).stat().st_nlink,1)


class NativeRecordReadTests(unittest.TestCase):
    def setUp(self):fixture.MutationTests.setUp(self)
    def task(self,phase='P1'):return fixture.MutationTests.task(self,phase)

    def test_actual_spot_and_total_closures_reuse_records_per_operation_and_recheck_fence(self):
        from research.contracts import DISCOVERY_DIRECTION
        from services.worker_pool_phase import phase_state
        paired=fixture.intent(mode='TS',direction=DISCOVERY_DIRECTION);paired['target_family']='total_return'
        self.jobs.submit(paired);self.rid=paired['request_id'];self.jobs.kernels=fixture.KernelSpy()
        with patch('data.shared_inputs.configured',return_value=True), \
             patch('runtime.input_preparation.request',side_effect=lambda *a,**kw:{'id':'isolated','phase':kw['phase'],'horizons':kw['horizons']}), \
             patch('runtime.input_preparation.status',return_value={'state':'ready'}), \
             patch('research.paired_returns.branch_data',side_effect=lambda root,plan,data,*a:deepcopy(data)):
            self.jobs._run(self.rid,phase='P1');self.jobs._run(self.rid,phase='P2')
        self.assertEqual(self.jobs._read_job(self.rid)['status'],'succeeded')
        state=phase_state(self.jobs,self.rid)
        self.assertEqual(set(state),{'p1_complete','missing_p1','pending_p2','complete','file_witnesses'})
        json.dumps(state)  # No proof/cache objects enter scheduler/report payloads.
        self.jobs._update(self.rid,status='p2',stage='P2')
        task=self.task('P2');payload={'request_id':self.rid,'changes':{'message':'same science'}}
        with patch.object(self.jobs.store,'_verify_record',wraps=self.jobs.store._verify_record) as verify:
            proof=mutations.validate(self.native,'update',payload,task)
            paths=[call.args[:2] for call in verify.call_args_list]
            self.assertEqual(len(paths),len(set(paths)))
            before=verify.call_count
            next_proof=mutations.validate(self.native,'update',payload,task,recovery=True)
            self.assertGreater(verify.call_count,before)
        self.assertEqual(proof['proposed'],next_proof['proposed'])
        self.assertEqual({value[0]['body']['target_family'] for value in proof['relationship_context']._values.values()},
                         {'price_return','total_return'})
        self.assertNotIn('record_reads',self.jobs._read_job(self.rid))
        path=next(Path(p) for p in proof['record_reads'].files if '/trial_ledger/' in p)
        old=path.stat();path.write_bytes(path.read_bytes());os.utime(path,ns=(old.st_atime_ns,old.st_mtime_ns))
        with self.assertRaises(ChangedRecord):
            fixture.MutationTests.apply(self,'update',{'changes':{'message':'same science'}},task,proof)

    def test_recovery_role_transition_does_not_inherit_a_previous_publication_readset(self):
        from research.record_reads import ReadProof
        stale=ReadProof({'/does-not-exist':('old',)})
        def research(proposal,task):
            self.native._local.publication_reads=stale
            return {'native_kind':'research_record','references':[]}
        def feature(proposal,task):
            self.assertFalse(hasattr(self.native._local,'publication_reads'))
            return {'native_kind':'feature_bytes'}
        def reconcile(**callbacks):
            task=self.task()
            callbacks['validate']({'metadata':{'native_kind':'research_record'}},task)
            callbacks['validate']({'metadata':{'native_kind':'feature_bytes'}},task)
            return [{'state':'blocked'}]
        with patch.object(self.native,'_validate_files',side_effect=research), \
             patch.object(self.native,'_validate_feature_files',side_effect=feature), \
             patch.object(self.broker,'reconcile',side_effect=reconcile):
            self.assertEqual(self.native.reconcile(),[{'state':'blocked'}])
        self.assertFalse(hasattr(self.native._local,'publication_reads'))
