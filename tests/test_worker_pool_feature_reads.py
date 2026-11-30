"""Deterministic coherent packed reads while another real producer publishes."""
from pathlib import Path
import multiprocessing
import os
import threading
import unittest
from unittest.mock import patch

from data.alfred_onboarding import Store
from data.feature_store import FeatureStore
from data.shared_inputs import producer,consumer,series,store,MissingInput,InvalidInput
from research import inputs
from services.worker_pool_feature_reads import read_guard,active,LOCK
from services.worker_pool_native import PoolInputAdapter
import test_worker_pool_native as native_fixture
IMPL=native_fixture.IMPL


def paused_original_publication(root,plan,admission,connection):
    original=Store.install
    paused=False
    def install(source,relative,raw):
        nonlocal paused
        result=original(source,relative,raw)
        if relative.startswith('storage/catalog/lineage_packs/') and not paused:
            paused=True;connection.send('catalog_installed');connection.recv()
        return result
    try:
        with patch.object(Store,'install',install):inputs.prepare_phase(root,plan,'P2',admission=admission,horizon=1)
        connection.send('complete')
    except BaseException as exc:connection.send({'error':type(exc).__name__,'message':str(exc)})
    finally:connection.close()


class FeatureReaderSafetyTests(unittest.TestCase):
    def setUp(self):
        self.fixture=native_fixture.NativeFeaturePoolTests(methodName='runTest');self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.root=self.fixture.root;self.plan=self.fixture.plan
        self.fixture.foundation();self.manifest=self.fixture.build();self.prepared=store.read_json(self.root,self.manifest,'prepared')
        self.authority={'plan':self.plan,'request_id':self.fixture.request,'requirement':series.targets.requirements(self.plan,'P1',[1],families=('price_return',))[0]}

    def ensure(self,desc):
        try:return store.open_artifact(self.root,desc)
        except MissingInput:pass
        while True:
            children=series.dependencies(self.root,desc)
            for child in children:self.ensure(child)
            if children==series.dependencies(self.root,desc):break
        with producer(self.root,IMPL):return series.build(self.root,desc,authorities=[self.authority])

    def view(self):
        req=self.authority['requirement'];desc=series.series_descriptor([req],IMPL);self.ensure(desc)
        view=series.make_view(self.root,req,IMPL,plan=self.plan,request_id=self.fixture.request,series=desc);self.ensure(view)
        return view

    def test_unrelated_pack_append_preserves_prepared_manifest_and_native_corruption_checks(self):
        expected=inputs.load_phase(self.root,self.plan,self.prepared,'P1',1)
        deps=self.manifest['dependencies']
        self.assertNotIn(str(self.root/'storage/temporary/lineage-packs.sqlite3'),deps)
        self.assertNotIn(str(self.root/'storage/catalog/lineage_packs'),deps)
        catalogs=[Path(p) for p in deps if '/storage/catalog/lineage_packs/' in p]
        self.assertTrue(catalogs)
        inputs.prepare_phase(self.root,self.plan,'P2',admission=self.fixture.fixture.admit(self.plan),horizon=1)
        self.assertEqual(store.open_artifact(self.root,self.fixture.desc),self.manifest)
        with read_guard(self.root):self.assertEqual(inputs.load_phase(self.root,self.plan,self.prepared,'P1',1),expected)
        import json
        catalog=json.loads(catalogs[0].read_text());member=catalog['payload'];sha=member['blob_sha256']
        payload=self.root/f'storage/payloads/sha256/{sha[:2]}/{sha}.bin';payload.chmod(0o640);payload.write_bytes(payload.read_bytes()+b'corrupt')
        with self.assertRaises(ValueError):
            with read_guard(self.root):inputs.load_phase(self.root,self.plan,self.prepared,'P1',1)

    def test_consumer_waits_for_catalog_and_index_atomic_visibility_without_worker_rebuild(self):
        view=self.view();expected=inputs.load_phase(self.root,self.plan,self.prepared,'P1',1)
        parent,child=multiprocessing.get_context('fork').Pipe()
        process=multiprocessing.get_context('fork').Process(target=paused_original_publication,args=(self.root,self.plan,self.fixture.fixture.admit(self.plan),child))
        process.start();child.close();self.addCleanup(lambda:process.is_alive() and process.terminate())
        self.assertTrue(parent.poll(10));self.assertEqual(parent.recv(),'catalog_installed')
        entered=threading.Event();started=threading.Event();done=threading.Event();values=[];errors=[];original=inputs.load_phase
        def loaded(*args,**kwargs):entered.set();return original(*args,**kwargs)
        def consume():
            started.set()
            try:
                with consumer(self.root,IMPL,self.plan,self.fixture.request),series.view_context([view]):
                    values.append(PoolInputAdapter(None).load_phase(self.root,self.plan,self.prepared,'P1',1))
            except BaseException as exc:errors.append(exc)
            finally:done.set()
        try:
            with patch('data.lineage_packs._locked',side_effect=AssertionError('Confined consumer attempted locator maintenance')),patch('research.inputs.load_phase',side_effect=loaded):
                thread=threading.Thread(target=consume,daemon=True);thread.start();self.assertTrue(started.wait(5))
                self.assertFalse(entered.wait(.1),'Consumer entered before publisher completed its index')
                parent.send('continue');self.assertTrue(parent.poll(10));self.assertEqual(parent.recv(),'complete')
                self.assertTrue(done.wait(10));thread.join(1)
            process.join(5);self.assertEqual(process.exitcode,0);self.assertEqual(errors,[]);self.assertEqual(values,[expected])
            self.assertEqual(store.open_artifact(self.root,self.fixture.desc),self.manifest)
        finally:
            if process.is_alive():
                try:parent.send('continue')
                except (BrokenPipeError,OSError):pass
                process.join(2)
            parent.close()

    def test_reader_opens_existing_lock_readonly_and_missing_lock_is_not_created(self):
        original=os.open;flags=[]
        def opened(path,mode,*args,**kwargs):
            if Path(path).resolve()==self.root.resolve()/LOCK:flags.append(mode)
            return original(path,mode,*args,**kwargs)
        with patch('os.open',side_effect=opened):
            with read_guard(self.root):self.assertTrue(active(self.root))
        self.assertEqual(len(flags),1);self.assertEqual(flags[0]&os.O_ACCMODE,os.O_RDONLY)
        (self.root/LOCK).unlink()
        with self.assertRaisesRegex(InvalidInput,'Coordinator must prepare'):
            with read_guard(self.root):pass
        self.assertFalse((self.root/LOCK).exists())


if __name__=='__main__':unittest.main()
