"""Real registry/broker publication of private shared artifacts; isolated files."""
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest
from unittest.mock import patch

from data.shared_inputs import producer, consumer, store
from data.shared_inputs.contracts import descriptor, key_for, InvalidInput, MissingInput
from runtime.worker_pool_registry import Registry, StaleClaim
from runtime.worker_pool_broker import Broker

IMPL={'profile':'isolated_shared_broker','files':{'source.py':'a'*64}}

class SharedBrokerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory(prefix='gambit-isolated-shared-broker-');self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name).resolve();self.root=self.base/'source';self.root.mkdir()
        self.pool=self.base/'inputs';self.pool.mkdir(mode=0o750)
        self.worker=self.base/'private-worker';self.worker.mkdir(mode=0o700)
        env=patch.dict(os.environ,GAMBIT_SHARED_INPUTS_DIR=str(self.pool));env.start();self.addCleanup(env.stop)
        self.registry=Registry(self.root);self.registry.start_coordinator(host_boot_id='isolated-boot')
        self.registry.register_worker('worker','session',implementation=IMPL,host_boot_id='isolated-boot',process_identity={'pid':os.getpid(),'start':'isolated'})
        self.registry.set_mode('running');self.desc=descriptor('isolated_rows',{'test_source':'frozen'},IMPL)
        self.task=self.registry.add_task(kind='preparation',artifact_key=key_for(self.desc),attempt_id='build-attempt')
        self.claim=self.registry.claim('worker','session',self.task)
        self.broker=Broker(self.registry,destinations={'inputs':self.pool},staging=self.base/'trusted-broker',worker_staging={'worker':self.worker})
        self.authorizations=[]

    def authorize(self,task,desc):
        self.assertEqual(task['artifact_key'],key_for(desc));self.assertEqual(desc,self.desc);self.authorizations.append(task['id'])

    def publish(self,desc,stage,manifest):
        self.assertFalse((self.pool/'artifacts'/key_for(desc)).exists())
        self.assertTrue(stage.is_relative_to(self.worker))
        proposal=store.publication_proposal(desc,stage,manifest)
        return store.commit_proposal(self.root,self.broker,self.claim,proposal,authorize=self.authorize)

    def produce(self,writer):
        writer.write_rows('values',[{'date':'2024-01-02','value':'1.0000'},{'date':'2024-01-03','value':None}],date_field='date')
        writer.write_json('identity',{'source':'immutable'})
        return {'row_count':2}

    def test_worker_only_stages_broker_reseals_and_atomically_publishes_ready(self):
        original=[]
        def callback(desc,stage,manifest):original.append(manifest);return self.publish(desc,stage,manifest)
        with producer(self.root,IMPL),store.proposal_publication(self.worker,callback):
            manifest=store.build(self.root,self.desc,self.produce)
        self.assertEqual(original[0]['content_sha256'],manifest['content_sha256'])
        self.assertNotEqual(original[0]['file_witnesses'],manifest['file_witnesses'])
        self.assertGreaterEqual(len(self.authorizations),3)
        self.assertFalse((self.pool/'locks').exists())
        self.assertEqual(list(store.read_rows(self.root,manifest,'values')),[{'date':'2024-01-02','value':'1.0000'},{'date':'2024-01-03','value':None}])
        self.assertFalse(list(self.worker.iterdir()))
        self.assertEqual(self.registry.snapshot()['commit_intents'][0]['state'],'committed')

    def test_wrong_pool_owner_is_rejected_without_changing_v1_owner(self):
        from types import SimpleNamespace
        proposal={'metadata':{'shared_descriptor':self.desc,'shared_content_sha256':'c'*64},'atomic_tree':{'area':'inputs','destination':'artifacts/'+key_for(self.desc)}}
        real=Path.stat
        def stat(path,*args,**kwargs):
            result=real(path,*args,**kwargs)
            return SimpleNamespace(st_uid=os.geteuid()+1,st_gid=result.st_gid) if path==self.pool else result
        with patch.object(Path,'stat',stat),patch('os.chown',side_effect=AssertionError('Existing v1 owner changed')):
            with self.assertRaisesRegex(InvalidInput,'separate v2 shelf'):
                store.proposal_callbacks(self.root,self.broker,proposal,authorize=self.authorize)

    def test_staging_reserves_before_each_write_and_releases_only_after_ack_unlink(self):
        charges=[];released=[]
        def reserve(size):
            self.assertGreater(size,0);charges.append(size)
        def release(size):
            self.assertFalse(list(self.worker.iterdir()));released.append(size)
        def callback(desc,stage,manifest):
            self.assertEqual(sum(charges),sum(p.stat().st_size for p in stage.iterdir()))
            self.assertFalse(released);return self.publish(desc,stage,manifest)
        with producer(self.root,IMPL),store.proposal_publication(self.worker,callback,reserve=reserve,release=release):
            store.build(self.root,self.desc,self.produce)
        self.assertEqual(released,[sum(charges)]);self.assertEqual(len(charges),3)

    def test_stage_capacity_failure_never_publishes_or_releases_retained_bytes(self):
        charges=[];released=[]
        def reserve(size):
            if charges:raise InvalidInput('isolated disk capacity exhausted')
            charges.append(size)
        with producer(self.root,IMPL),store.proposal_publication(self.worker,self.publish,reserve=reserve,release=released.append):
            with self.assertRaisesRegex(InvalidInput,'disk capacity'):store.build(self.root,self.desc,self.produce)
        self.assertTrue(charges);self.assertFalse(released);self.assertTrue(list(self.worker.iterdir()))
        with self.assertRaises(MissingInput):store.open_artifact(self.root,self.desc)

    def test_private_producer_creates_readonly_files_without_metadata_syscalls(self):
        original=os.chmod;previous=os.umask(0o077)
        def chmod(path,*args,**kwargs):
            if Path(path).resolve().is_relative_to(self.worker):raise AssertionError('Worker attempted chmod')
            return original(path,*args,**kwargs)
        def callback(desc,stage,manifest):
            self.assertTrue(all(p.stat().st_mode&0o222==0 for p in stage.iterdir()))
            return self.publish(desc,stage,manifest)
        try:
            with patch('os.chmod',side_effect=chmod),producer(self.root,IMPL),store.proposal_publication(self.worker,callback):
                manifest=store.build(self.root,self.desc,self.produce)
        finally:os.umask(previous)
        self.assertEqual(len(list(store.read_rows(self.root,manifest,'values'))),2)
        self.assertFalse(list(self.worker.iterdir()))

    def test_consumer_cannot_use_the_publication_hook(self):
        with consumer(self.root,IMPL),store.proposal_publication(self.worker,self.publish):
            with self.assertRaisesRegex(InvalidInput,'consumers cannot build'):store.build(self.root,self.desc,self.produce)

    def test_cancellation_fences_late_proposal_without_ready_manifest(self):
        def cancelled(desc,stage,manifest):
            self.registry.cancel(self.task)
            return self.publish(desc,stage,manifest)
        with producer(self.root,IMPL),store.proposal_publication(self.worker,cancelled):
            with self.assertRaises(StaleClaim):store.build(self.root,self.desc,self.produce)
        with self.assertRaises(MissingInput):store.open_artifact(self.root,self.desc)
        self.assertTrue(list(self.worker.iterdir()))

    def test_worker_retained_alias_cannot_change_accepted_shared_rows(self):
        alias=[]
        def callback(desc,stage,manifest):
            path=next(stage.glob('values-*.gz'));os.chmod(path,0o640);handle=path.open('r+b');alias.append(handle);os.chmod(path,0o440)
            def authorize(task,item):
                handle.seek(0);handle.write(b'hostile bytes');handle.flush();self.authorize(task,item)
            return store.commit_proposal(self.root,self.broker,self.claim,store.publication_proposal(desc,stage,manifest),authorize=authorize)
        try:
            with producer(self.root,IMPL),store.proposal_publication(self.worker,callback):manifest=store.build(self.root,self.desc,self.produce)
            self.assertEqual(len(list(store.read_rows(self.root,manifest,'values'))),2)
        finally:
            for handle in alias:handle.close()

    def test_source_witness_change_blocks_before_final_install(self):
        source=self.root/'original.json';source.write_bytes(b'original')
        def create(writer):writer.dependency(source);return self.produce(writer)
        def callback(desc,stage,manifest):
            source.write_bytes(b'changed')
            return self.publish(desc,stage,manifest)
        with producer(self.root,IMPL),store.proposal_publication(self.worker,callback):
            with self.assertRaisesRegex(InvalidInput,'source changed'):store.build(self.root,self.desc,create)
        with self.assertRaises(MissingInput):store.open_artifact(self.root,self.desc)

if __name__=='__main__':unittest.main()
