"""Durable committed-only staging retirement and exact candidate recovery."""
from contextlib import contextmanager
import json
import hashlib
import os
import fcntl
import threading
from pathlib import Path
import unittest
from unittest.mock import patch

from runtime.worker_pool_broker import PoolConflict,StaleClaim,witness
import test_worker_pool_broker as original


class SimulatedExit(BaseException):pass


class RetirementTests(unittest.TestCase):
    def setUp(self):
        self.fixture=original.BrokerTests(methodName='runTest');self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.root=self.fixture.root;self.broker=self.fixture.broker;self.registry=self.fixture.registry;self.claim=self.fixture.claim
        self.files=[self.fixture.file('rows',b'original')]
        self.calls=[]
        def ack(proposal,task,installed):self.calls.append('ack');return {'checkpoint':{'sequence':1},'saved':True}
        self.args={'validate':original.native_validate,'acknowledge':ack,'metadata':{'artifact':'original'}}

    def publish(self,**options):return self.broker.publish(self.claim,self.files,**dict(self.args,**options))
    def intent(self):return self.registry.snapshot()['commit_intents'][0]
    def candidates(self):return list(self.root.rglob('.pool-install-*'))
    def seals(self):return list(self.broker.staging.iterdir())
    def crash(self,point):
        def hook(at,detail):
            if at==point:raise SimulatedExit()
        self.broker.crash_hook=hook
        with self.assertRaises(SimulatedExit):self.publish()
        self.broker.crash_hook=lambda *a:None

    def test_commit_is_durable_and_native_publication_guard_retained_through_cleanup(self):
        held=[];events=[]
        @contextmanager
        def guard():
            held.append(True)
            try:yield
            finally:held.pop()
        def hook(point,detail):
            if point in ('installation_candidate_retired','sealed_member_retired','staging_retired'):
                self.assertTrue(held)
                with self.registry._read() as db:self.assertEqual(db.execute('SELECT state FROM commit_intents').fetchone()[0],'committed')
                events.append(point)
        self.broker.crash_hook=hook;result=self.publish(publication_guard=guard)
        self.assertTrue(events);self.assertEqual(self.candidates(),[]);self.assertEqual(self.seals(),[])
        self.assertEqual(self.intent()['state'],'committed');self.assertIn('installation',self.intent()['proposal'])
        final=self.root/self.files[0]['destination'];self.assertEqual(final.read_bytes(),b'original');self.assertEqual(final.stat().st_nlink,1)
        self.assertTrue(Path(self.files[0]['source']).exists(),'Broker must not remove worker-owned output')
        self.assertEqual(result['acknowledgement']['saved'],True)

    def test_prepare_install_keeps_catalog_generation_and_absent_parents_untouched_until_guard(self):
        from data.feature_store import FeatureStore
        from data.verified_inputs import _signature
        from services.worker_pool_feature_reads import read_guard
        with FeatureStore(self.root).writer():pass
        catalog=self.root/'storage/catalog/lineage_packs';catalog.mkdir()
        self.files=[self.fixture.file('catalog',b'catalog','storage/catalog/lineage_packs/new.json'),
                    self.fixture.file('new',b'new','storage/catalog/not-created/subdir/new.json')]
        before=_signature(str(catalog));prepared=threading.Event();complete=threading.Event();errors=[];original_prepare=self.broker._prepare_install
        def prepare(*args,**kwargs):
            value=original_prepare(*args,**kwargs);prepared.set();return value
        def publish():
            try:self.publish(publication_guard=lambda:FeatureStore(self.root).writer())
            except BaseException as exc:errors.append(exc)
            finally:complete.set()
        with patch.object(self.broker,'_prepare_install',side_effect=prepare),read_guard(self.root):
            thread=threading.Thread(target=publish);thread.start();self.assertTrue(prepared.wait(5))
            self.assertEqual(_signature(str(catalog)),before)
            self.assertEqual(list(catalog.iterdir()),[])
            self.assertFalse((self.root/'storage/catalog/not-created').exists())
            self.assertFalse(complete.is_set())
            self.assertEqual(len(self.candidates()),2)
        self.assertTrue(complete.wait(5));thread.join(5);self.assertEqual(errors,[])
        self.assertEqual((catalog/'new.json').read_bytes(),b'catalog');self.assertEqual(self.candidates(),[])

    def test_candidate_and_new_namespace_fsyncs_precede_durable_acceptance_and_ack(self):
        from runtime import worker_pool_broker as module
        self.files=[self.fixture.file('new',b'new','storage/catalog/new-namespace/sub/record.json')]
        held=[];synced=[];original_sync=module._fsync_directory
        @contextmanager
        def guard():
            held.append(True)
            try:yield
            finally:held.pop()
        def sync(path):
            path=Path(path);original_sync(path)
            synced.append((path,tuple(sorted(p.name for p in path.iterdir())),bool(held)))
        def hook(point,detail):
            if point=='intent_durable':
                with self.registry._read() as db:
                    proposal=json.loads(db.execute('SELECT proposal FROM commit_intents WHERE id=?',(detail,)).fetchone()[0])
                for item in proposal['installation']['members']:
                    candidate=Path(item['candidate'])
                    self.assertTrue(any(path==candidate.parent and candidate.name in names for path,names,_ in synced),'Candidate entry was not fsynced before accepted intent')
            if point=='acknowledgement_written':
                paths=[path for path,_,inside in synced if inside]
                parent=self.root.resolve()/'storage/catalog';middle=parent/'new-namespace';leaf=middle/'sub'
                self.assertLess(paths.index(parent),paths.index(middle));self.assertLess(paths.index(middle),paths.index(leaf))
        self.broker.crash_hook=hook
        with patch.object(module,'_fsync_directory',side_effect=sync):self.publish(publication_guard=guard)
        self.assertEqual(self.intent()['state'],'committed');self.assertEqual(self.seals(),[])

    def test_failed_native_ack_preserves_all_open_staging_and_rejects_retirement(self):
        def fail(*args):raise PoolConflict('native acknowledgement failed')
        with self.assertRaises(PoolConflict):self.publish(acknowledge=fail)
        before=self.candidates()+self.seals();self.assertEqual(self.intent()['state'],'blocked');self.assertTrue(before)
        with self.assertRaisesRegex(PoolConflict,'durably committed'):self.broker._retire_committed(self.intent()['id'])
        self.assertTrue(all(p.exists() for p in before))

    def test_lost_reply_after_commit_retries_cleanup_without_worker_bytes_or_second_ack(self):
        self.crash('commit_durable');intent=self.intent();self.assertEqual(intent['state'],'committed')
        self.assertTrue(self.candidates());self.assertTrue(self.seals());Path(self.files[0]['source']).unlink()
        result=self.publish();self.assertEqual(result['acknowledgement'],intent['acknowledgement']);self.assertEqual(self.calls,['ack'])
        self.assertEqual(self.candidates(),[]);self.assertEqual(self.seals(),[])
        self.assertEqual(self.publish(),result)

    def test_partial_retirement_reconcile_is_idempotent_and_does_not_decode_deleted_bytes(self):
        self.crash('installation_candidate_retired');self.assertEqual(self.intent()['state'],'committed');self.assertTrue(self.seals())
        final=self.root/self.files[0]['destination'];before=witness(final);guards=[]
        @contextmanager
        def retirement(proposal,task):
            guards.append(proposal['id']);yield
        def forbidden(*args):raise AssertionError('Committed retirement invoked native decoding')
        self.assertEqual(self.broker.reconcile(validate=forbidden,acknowledge=forbidden,retirement_guard=retirement),[])
        self.assertEqual(len(guards),1);self.assertEqual(self.candidates(),[]);self.assertEqual(self.seals(),[])
        self.assertEqual(witness(final),before)
        self.assertEqual(self.broker.reconcile(validate=forbidden,acknowledge=forbidden,retirement_guard=retirement),[])

    def test_missing_original_candidate_and_final_blocks_without_creating_replacement(self):
        self.crash('intent_durable');candidate=Path(self.intent()['proposal']['installation']['members'][0]['candidate']);candidate.unlink()
        with patch('runtime.worker_pool_broker.tempfile.mkstemp',side_effect=AssertionError('Unjournalled replacement copy')):
            result=self.broker.reconcile(validate=original.native_validate,acknowledge=self.args['acknowledge'])
        self.assertEqual(result[0]['state'],'blocked');self.assertIn('no replacement',result[0]['error']);self.assertTrue(self.seals())
        self.assertEqual(self.candidates(),[]);self.assertFalse((self.root/self.files[0]['destination']).exists())

    def test_partly_installed_recovery_uses_only_journalled_candidate_inodes(self):
        self.files.append(self.fixture.file('manifest',b'manifest','storage/catalog/records/manifest.json'))
        self.crash('file_installed');intent=self.intent();original_inodes=[x['candidate_witness'][:2] for x in intent['proposal']['installation']['members']]
        with patch('runtime.worker_pool_broker.tempfile.mkstemp',side_effect=AssertionError('Recovery created replacement candidate')):
            result=self.broker.reconcile(validate=original.native_validate,acknowledge=self.args['acknowledge'])
        self.assertEqual(result[0]['state'],'committed');self.assertEqual(self.candidates(),[]);self.assertEqual(self.seals(),[])
        self.assertEqual([witness(self.root/f['destination'])[:2] for f in self.files],original_inodes)

    def test_changed_candidate_is_preserved_and_committed_state_is_never_relabelled(self):
        self.crash('commit_durable');candidate=Path(self.intent()['proposal']['installation']['members'][0]['candidate'])
        candidate.unlink();candidate.write_bytes(b'original');candidate.chmod(0o600)
        with self.assertRaisesRegex(PoolConflict,'candidate changed'):self.publish()
        self.assertTrue(candidate.exists());self.assertTrue(self.seals());self.assertEqual(self.intent()['state'],'committed')
        self.assertEqual((self.root/self.files[0]['destination']).read_bytes(),b'original')

    def test_atomic_tree_cleanup_never_falls_back_to_final_immutable_members(self):
        self.files=[self.fixture.file('rows',b'rows','artifacts/key/rows'),self.fixture.file('manifest',b'{}','artifacts/key/manifest.json')]
        self.args['atomic_tree']={'area':'research','destination':'artifacts/key'}
        self.crash('commit_durable');finals=[self.root/f['destination'] for f in self.files];before=[witness(p) for p in finals]
        # Original private tree moved to final storage. Retirement may only
        # remove the empty private container, never the relocated file paths.
        with patch.object(self.broker,'_sealed_member_path',side_effect=AssertionError('Retirement followed relocated tree')):
            self.publish()
        self.assertEqual([witness(p) for p in finals],before);self.assertEqual([p.read_bytes() for p in finals],[b'rows',b'{}'])
        self.assertEqual(self.seals(),[]);self.assertEqual(self.candidates(),[])

    def initial_hash_ctime_race(self, *, retire_before_hash=False, replace_with=None):
        from runtime import worker_pool_broker as module
        from data.feature_store import FeatureStore
        final=self.root.resolve()/self.files[0]['destination'];final.parent.mkdir(parents=True);final.write_bytes(b'original')
        alias=self.fixture.worker/'winning-install-link';os.link(final,alias)
        first=witness(final);original_hash=module.hash_file;calls=[];held=[]
        @contextmanager
        def guard():
            with FeatureStore(self.root).writer():
                held.append(True)
                try:yield
                finally:held.pop()
        def checked(path):
            if Path(path)!=final:return original_hash(path)
            calls.append(bool(held))
            if len(calls)==1 and retire_before_hash:alias.unlink()
            content=original_hash(path)
            if len(calls)==1 and not retire_before_hash:
                if replace_with is None:alias.unlink()
                else:final.write_bytes(replace_with)
            return content
        with patch.object(module,'hash_file',side_effect=checked):
            try:result=self.publish(publication_guard=guard)
            except PoolConflict as exc:result=exc
        self.assertEqual(calls,[False,True]);self.assertNotEqual(witness(final)[4],first[4])
        return result,final

    def test_initial_hash_then_winner_hardlink_retirement_is_revalidated_under_native_guard(self):
        result,final=self.initial_hash_ctime_race()
        self.assertNotIsInstance(result,Exception);self.assertEqual(self.intent()['state'],'committed')
        item=self.intent()['proposal']['installation']['members'][0]
        self.assertEqual(item['existing'],witness(final));self.assertNotIn('needs_revalidation',item)
        self.assertEqual(final.read_bytes(),b'original');self.assertEqual(final.stat().st_nlink,1);self.assertEqual(self.seals(),[])

    def test_winner_hardlink_retirement_before_hash_also_requires_stable_guarded_rehash(self):
        result,final=self.initial_hash_ctime_race(retire_before_hash=True)
        self.assertNotIsInstance(result,Exception);self.assertEqual(self.intent()['state'],'committed')
        self.assertEqual(final.read_bytes(),b'original');self.assertEqual(self.seals(),[])

    def test_initial_unstable_content_becomes_durable_conflict_when_guarded_hash_differs(self):
        result,final=self.initial_hash_ctime_race(replace_with=b'conflict')
        self.assertIsInstance(result,PoolConflict);self.assertIn('Conflicting bytes',str(result))
        self.assertEqual(self.intent()['state'],'blocked');self.assertEqual(final.read_bytes(),b'conflict')
        self.assertEqual(self.calls,[]);self.assertTrue(self.seals())

    def test_stable_conflict_is_not_cleared_when_another_member_has_only_ctime_race(self):
        from runtime import worker_pool_broker as module
        from data.feature_store import FeatureStore
        first=self.root.resolve()/self.files[0]['destination'];first.parent.mkdir(parents=True);first.write_bytes(b'conflict')
        self.files.append(self.fixture.file('second',b'second','storage/catalog/records/second.json'))
        second=self.root.resolve()/self.files[1]['destination'];second.write_bytes(b'second')
        alias=self.fixture.worker/'winning-link';os.link(second,alias);changed=[];original_hash=module.hash_file
        def checked(path):
            content=original_hash(path)
            if Path(path)==second and not changed:alias.unlink();changed.append(True)
            return content
        with patch.object(module,'hash_file',side_effect=checked):
            with self.assertRaisesRegex(PoolConflict,'Conflicting bytes'):
                self.publish(publication_guard=lambda:FeatureStore(self.root).writer())
        self.assertEqual(self.intent()['state'],'blocked');self.assertTrue(changed)
        self.assertEqual(first.read_bytes(),b'conflict');self.assertEqual(second.read_bytes(),b'second');self.assertEqual(self.calls,[])

    def test_stable_mismatch_is_not_cleared_by_later_equal_replacement(self):
        from data.feature_store import FeatureStore
        final=self.root.resolve()/self.files[0]['destination'];final.parent.mkdir(parents=True);final.write_bytes(b'conflict')
        @contextmanager
        def guard():
            with FeatureStore(self.root).writer():
                final.unlink();final.write_bytes(b'original');yield
        with self.assertRaisesRegex(PoolConflict,'Conflicting bytes'):self.publish(publication_guard=guard)
        self.assertEqual(self.intent()['state'],'blocked');self.assertEqual(final.read_bytes(),b'original');self.assertEqual(self.calls,[])

    def test_recovery_never_adopts_other_inode_after_original_accepted_before_install(self):
        self.crash('intent_durable');accepted=self.intent();original_proposal=accepted['proposal']
        task=self.registry.add_task(kind='research',request_id='other',phase='P1',attempt_id='other')
        claim=self.registry.claim('b','b-session',task);self.broker.worker_staging['b']=self.fixture.worker
        self.broker.publish(claim,self.files,metadata={'artifact':'other'},validate=original.native_validate,acknowledge=self.args['acknowledge'])
        final=self.root/self.files[0]['destination'];before=witness(final);calls=list(self.calls)
        recovered=self.broker.reconcile(validate=original.native_validate,acknowledge=self.args['acknowledge'])
        self.assertEqual([row['state'] for row in recovered],['blocked']);self.assertIn('original final proof or candidate inode',recovered[0]['error'])
        self.assertEqual(witness(final),before);self.assertEqual(final.read_bytes(),b'original');self.assertEqual(self.calls,calls)
        intent=next(item for item in self.registry.snapshot()['commit_intents'] if item['id']==accepted['id'])
        self.assertEqual(intent['state'],'blocked');self.assertEqual(intent['proposal'],original_proposal)
        self.assertTrue(self.candidates());self.assertTrue(self.seals())

    def race_with_other_file(self, data=b'original', *, crash_after_commit=False, crash_point=None):
        """Freeze our absent-destination proof, then finish another publisher."""
        from data.feature_store import FeatureStore
        with FeatureStore(self.root).writer():pass
        other=self.root/'other-worker';other.mkdir()
        source=other/'rows';source.write_bytes(data)
        self.broker.worker_staging['b']=other
        task=self.registry.add_task(kind='research',request_id='other',phase='P1',attempt_id='other')
        claim=self.registry.claim('b','b-session',task)
        files=[dict(self.files[0],source=str(source),sha256=hashlib.sha256(data).hexdigest(),bytes=len(data))]
        prepared=threading.Event();release=threading.Event();errors=[];results=[]
        original_prepare=self.broker._prepare_install
        def prepare(proposal,**options):
            value=original_prepare(proposal,**options)
            if proposal['claim']['task_id']==self.claim['task_id']:
                self.assertIsNone(value['members'][0]['existing'])
                prepared.set()
                if not release.wait(10):raise AssertionError('Equal-race fixture was not released')
            return value
        def run():
            try:results.append(self.publish(publication_guard=lambda:FeatureStore(self.root).writer()))
            except BaseException as exc:errors.append(exc)
        with patch.object(self.broker,'_prepare_install',side_effect=prepare):
            thread=threading.Thread(target=run);thread.start()
            try:
                self.assertTrue(prepared.wait(10))
                self.broker.publish(claim,files,validate=original.native_validate,
                    acknowledge=self.args['acknowledge'],metadata={'artifact':'other'},
                    publication_guard=lambda:FeatureStore(self.root).writer())
                final=self.root/self.files[0]['destination'];before=witness(final)
                if crash_after_commit or crash_point:
                    def crash(point,detail):
                        if point==(crash_point or 'commit_durable'):raise SimulatedExit()
                    self.broker.crash_hook=crash
            finally:release.set();thread.join(10)
        self.assertFalse(thread.is_alive());self.broker.crash_hook=lambda *args:None
        return results,errors,before

    def test_equal_race_adopts_exact_final_outside_registry_and_retires_unused_candidate(self):
        from runtime import worker_pool_broker as module
        original_hash=module.hash_file
        def checked(path):
            with self.registry.guard_path.open('rb') as stream:
                fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
                fcntl.flock(stream,fcntl.LOCK_UN)
            return original_hash(path)
        with patch.object(module,'hash_file',side_effect=checked):results,errors,before=self.race_with_other_file()
        self.assertEqual(errors,[]);self.assertEqual(len(results),1)
        intent=next(i for i in self.registry.snapshot()['commit_intents'] if i['task_id']==self.claim['task_id'])
        item=intent['proposal']['installation']['members'][0]
        self.assertEqual(item['existing'],before)
        self.assertNotEqual(item['candidate_witness'][:2],before[:2])
        self.assertEqual(witness(self.root/self.files[0]['destination']),before)
        self.assertEqual(self.candidates(),[]);self.assertEqual(self.seals(),[])
        self.assertTrue(all(i['state']=='committed' for i in self.registry.snapshot()['commit_intents']))

    def test_changed_destination_symlink_or_directory_is_never_adopted(self):
        for representation in ('symlink','directory'):
            with self.subTest(representation=representation):
                final=self.root/self.files[0]['destination'];original_prepare=self.broker._prepare_install
                def prepare(*args,**options):
                    value=original_prepare(*args,**options)
                    final.parent.mkdir(parents=True,exist_ok=True)
                    if representation=='symlink':final.symlink_to(Path(self.files[0]['source']))
                    else:final.mkdir()
                    return value
                with patch.object(self.broker,'_prepare_install',side_effect=prepare):
                    with self.assertRaises(PoolConflict):self.publish()
                self.assertEqual(self.registry.snapshot()['commit_intents'],[])
                if final.is_symlink():final.unlink()
                else:final.rmdir()
        self.assertTrue(self.seals())

    def test_claim_cancellation_during_equal_destination_rehash_still_prevents_acceptance(self):
        from runtime import worker_pool_broker as module
        final=self.root.resolve()/self.files[0]['destination'];original_hash=module.hash_file;cancellations=[]
        def checked(path):
            value=original_hash(path)
            if Path(path)==final and not cancellations:
                self.registry.cancel(self.claim['task_id']);cancellations.append(True)
            return value
        with patch.object(module,'hash_file',side_effect=checked):results,errors,before=self.race_with_other_file()
        self.assertEqual(results,[]);self.assertEqual(len(errors),1);self.assertIsInstance(errors[0],StaleClaim)
        self.assertEqual(cancellations,[True]);self.assertEqual(witness(final),before)
        self.assertFalse(any(i['task_id']==self.claim['task_id'] for i in self.registry.snapshot()['commit_intents']))
        self.assertTrue(self.candidates());self.assertTrue(self.seals())

    def test_destination_changed_during_equal_rehash_is_never_adopted(self):
        from runtime import worker_pool_broker as module
        final=self.root.resolve()/self.files[0]['destination'];original_hash=module.hash_file;changed=[]
        def checked(path):
            value=original_hash(path)
            if Path(path)==final and not changed:
                path.touch();changed.append(True)
            return value
        with patch.object(module,'hash_file',side_effect=checked):results,errors,_=self.race_with_other_file()
        self.assertEqual(results,[]);self.assertEqual(len(errors),1);self.assertIsInstance(errors[0],PoolConflict)
        self.assertIn('changed while revalidating',str(errors[0]));self.assertEqual(changed,[True])
        self.assertFalse(any(i['task_id']==self.claim['task_id'] for i in self.registry.snapshot()['commit_intents']))
        self.assertTrue(self.candidates());self.assertTrue(self.seals())

    def test_different_bytes_race_is_durable_conflict_and_never_overwrites_final(self):
        results,errors,before=self.race_with_other_file(b'conflict')
        self.assertEqual(results,[]);self.assertEqual(len(errors),1)
        self.assertIsInstance(errors[0],PoolConflict);self.assertIn('Conflicting bytes',str(errors[0]))
        intent=next(i for i in self.registry.snapshot()['commit_intents'] if i['task_id']==self.claim['task_id'])
        self.assertEqual(intent['state'],'blocked')
        self.assertEqual(witness(self.root/self.files[0]['destination']),before)
        self.assertEqual((self.root/self.files[0]['destination']).read_bytes(),b'conflict')
        self.assertTrue(self.candidates());self.assertTrue(self.seals())
        with self.assertRaisesRegex(PoolConflict,'reconciliation'):self.publish()

    def test_equal_race_lost_ack_retires_only_unused_candidate_and_preserves_final_witness(self):
        results,errors,before=self.race_with_other_file(crash_after_commit=True)
        self.assertEqual(results,[]);self.assertEqual(len(errors),1);self.assertIsInstance(errors[0],SimulatedExit)
        intent=next(i for i in self.registry.snapshot()['commit_intents'] if i['task_id']==self.claim['task_id'])
        self.assertEqual(intent['state'],'committed');self.assertTrue(self.candidates())
        Path(self.files[0]['source']).unlink();calls=list(self.calls)
        result=self.publish()
        self.assertEqual(result['acknowledgement'],intent['acknowledgement']);self.assertEqual(self.calls,calls)
        self.assertEqual(witness(self.root/self.files[0]['destination']),before)
        self.assertEqual(self.candidates(),[]);self.assertEqual(self.seals(),[])

    def test_equal_race_accepted_recovery_uses_adopted_proof_and_original_unused_candidate(self):
        results,errors,before=self.race_with_other_file(crash_point='intent_durable')
        self.assertEqual(results,[]);self.assertEqual(len(errors),1);self.assertIsInstance(errors[0],SimulatedExit)
        intent=next(i for i in self.registry.snapshot()['commit_intents'] if i['task_id']==self.claim['task_id'])
        self.assertEqual(intent['state'],'accepted');self.assertEqual(intent['proposal']['installation']['members'][0]['existing'],before)
        self.assertTrue(self.candidates())
        with patch('runtime.worker_pool_broker.tempfile.mkstemp',side_effect=AssertionError('Recovery made an unjournalled candidate')):
            recovered=self.broker.reconcile(validate=original.native_validate,acknowledge=self.args['acknowledge'])
        self.assertEqual([item['state'] for item in recovered],['committed'])
        self.assertEqual(witness(self.root/self.files[0]['destination']),before)
        self.assertEqual(self.candidates(),[]);self.assertEqual(self.seals(),[])

    def test_equal_race_partial_cleanup_recovery_never_changes_existing_final(self):
        results,errors,before=self.race_with_other_file(crash_after_commit=True)
        self.assertEqual(len(errors),1)
        def crash(point,detail):
            if point=='installation_candidate_retired':raise SimulatedExit()
        self.broker.crash_hook=crash
        with self.assertRaises(SimulatedExit):self.publish()
        self.broker.crash_hook=lambda *args:None
        def forbidden(*args):raise AssertionError('Committed cleanup repeated native validation')
        self.assertEqual(self.broker.reconcile(validate=forbidden,acknowledge=forbidden),[])
        self.assertEqual(witness(self.root/self.files[0]['destination']),before)
        self.assertEqual(self.candidates(),[]);self.assertEqual(self.seals(),[])

    def test_unknown_file_inside_committed_seal_is_preserved(self):
        self.crash('commit_durable');seal=self.seals()[0];unknown=seal/'operator-evidence';unknown.write_bytes(b'preserve')
        with self.assertRaises(OSError):self.publish()
        self.assertEqual(unknown.read_bytes(),b'preserve');self.assertEqual(self.intent()['state'],'committed')


if __name__=='__main__':unittest.main()
