"""Immutable external publications, bounded reads and fail-closed invalidation."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json
import os
import subprocess
import sys

from data.shared_inputs import consumer,current,directory,producer
from data.shared_inputs.contracts import InvalidInput,MissingInput,descriptor,key_for
from data.shared_inputs import store


class SharedStoreTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name).resolve();self.root=self.base/'research';self.root.mkdir()
        self.shared=self.base/'shared';self.env=patch.dict(os.environ,{'GAMBIT_SHARED_INPUTS_DIR':str(self.shared)})
        self.env.start();self.addCleanup(self.env.stop)
        self.impl={'fingerprint':'isolated-verifier','numeric_environment':{'python':sys.version}}
        self.desc=descriptor('test_input',{'snapshot':'frozen'},self.impl)
        self.source=self.root/'source.json';self.source.write_text('{"value":"1.000"}')

    def publish(self,rows=None):
        def produce(writer):
            writer.dependency(self.source)
            writer.write_json('metadata',{'unit':'decimal_text'})
            writer.write_rows('rows',rows or [{'date':'2024-01-01','value':'1.000'}],date_field='date')
            return {'source':'unchanged'}
        return store.build(self.root,self.desc,produce)

    def test_missing_consumer_never_creates_store(self):
        with self.assertRaises(MissingInput) as raised:store.open_artifact(self.root,self.desc)
        self.assertEqual(raised.exception.requirements,[self.desc]);self.assertFalse(self.shared.exists())

    def test_roundtrip_is_read_only_and_private_values_are_independent(self):
        manifest=self.publish();before={p: p.stat().st_mtime_ns for p in self.shared.rglob('*')}
        self.assertEqual(store.read_json(self.root,manifest,'metadata'),{'unit':'decimal_text'})
        rows=list(store.read_rows(self.root,manifest,'rows'));rows[0]['value']='changed'
        self.assertEqual(list(store.read_rows(self.root,manifest,'rows'))[0]['value'],'1.000')
        self.assertEqual(before,{p:p.stat().st_mtime_ns for p in self.shared.rglob('*')})
        ref=store.manifest_reference(manifest);self.assertEqual(ref['id'],'SHAREDINPUT_'+key_for(self.desc))

    def test_two_concurrent_builders_publish_once(self):
        calls=[]
        def produce(writer):calls.append(1);writer.write_rows('rows',[{'value':'1'}]);return {}
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(lambda _:store.build(self.root,self.desc,produce),range(4)))
        self.assertEqual(calls,[1]);self.assertTrue(all(m==results[0] for m in results))

    def test_single_flight_is_cross_process(self):
        script='''from pathlib import Path
import json,os,sys,time
from data.shared_inputs import store
root=Path(sys.argv[1]);desc=json.loads(sys.argv[2]);calls=Path(sys.argv[3])
def produce(writer):
    with calls.open('a') as stream:stream.write('one\\n')
    time.sleep(.1)
    writer.write_rows('rows',[{'value':'1'}])
    return {}
store.build(root,desc,produce)
'''
        env=dict(os.environ,PYTHONPATH=str(Path(__file__).resolve().parents[1]/'src'),PYTHONDONTWRITEBYTECODE='1')
        args=[sys.executable,'-B','-c',script,str(self.root),json.dumps(self.desc),str(self.base/'calls')]
        processes=[subprocess.Popen(args,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE) for _ in range(2)]
        results=[(process,process.communicate(timeout=30)) for process in processes]
        for process,(stdout,stderr) in results:self.assertEqual(process.returncode,0,stderr.decode())
        self.assertEqual((self.base/'calls').read_text(),'one\n')

    def test_publication_is_invisible_until_producer_completes(self):
        def produce(writer):
            writer.write_rows('rows',[{'value':'1'}])
            with self.assertRaises(MissingInput):store.open_artifact(self.root,self.desc)
            return {}
        manifest=store.build(self.root,self.desc,produce);self.assertEqual(manifest['metadata'],{})

    def test_failed_build_does_not_publish_and_can_retry(self):
        def fail(writer):writer.write_json('unfinished',{'value':'1'});raise RuntimeError('interrupted')
        with self.assertRaises(RuntimeError):store.build(self.root,self.desc,fail)
        with self.assertRaises(MissingInput):store.open_artifact(self.root,self.desc)
        self.assertEqual(list((self.shared/'staging').iterdir()),[])
        self.publish()

    def test_changed_source_even_with_restored_mtime_is_invalid(self):
        self.publish();before=self.source.stat();self.source.write_text('{"value":"2.000"}')
        os.utime(self.source,ns=(before.st_atime_ns,before.st_mtime_ns))
        with self.assertRaises(InvalidInput):store.open_artifact(self.root,self.desc)
        with self.assertRaises(InvalidInput):store.build(self.root,self.desc,lambda writer:self.fail('must not rebuild'))

    def test_replaced_ancestor_and_symlink_are_invalid(self):
        self.publish();moved=self.base/'old-research';self.root.rename(moved)
        self.root.mkdir();(self.root/'source.json').write_bytes((moved/'source.json').read_bytes())
        with self.assertRaises(InvalidInput):store.open_artifact(self.root,self.desc)
        (self.root/'source.json').unlink();(self.root/'source.json').symlink_to(moved/'source.json')
        with self.assertRaises(InvalidInput):store.open_artifact(self.root,self.desc)

    def test_changed_or_corrupt_publication_is_not_rebuilt(self):
        manifest=self.publish();folder=self.shared/'artifacts'/key_for(self.desc)
        chunk=folder/manifest['files']['rows']['chunks'][0]['file'];chunk.chmod(0o640)
        chunk.write_bytes(b'corrupt');chunk.chmod(0o440)
        with self.assertRaises(InvalidInput):store.open_artifact(self.root,self.desc)
        with self.assertRaises(InvalidInput):list(store.read_rows(self.root,manifest,'rows'))
        with self.assertRaises(InvalidInput):store.build(self.root,self.desc,lambda writer:self.fail('must not rebuild'))

    def test_manifest_corruption_and_revocation_fail_closed(self):
        self.publish();folder=self.shared/'artifacts'/key_for(self.desc);manifest=folder/'manifest.json'
        manifest.chmod(0o640);manifest.write_text('{}');manifest.chmod(0o440)
        with self.assertRaises(InvalidInput):store.open_artifact(self.root,self.desc)
        (self.shared/'revoked'/(key_for(self.desc)+'.json')).write_text('{"reason":"integrity"}')
        with self.assertRaisesRegex(InvalidInput,'revoked'):store.open_artifact(self.root,self.desc)

    def test_date_chunks_are_bounded_and_source_identity_changes_key(self):
        with patch.object(store,'CHUNK_BYTES',50):manifest=self.publish([{'date':'2024-01-0'+str(n),'value':'1.000'} for n in range(1,5)])
        rows=list(store.read_rows(self.root,manifest,'rows',start_inclusive='2024-01-02',end_exclusive='2024-01-04',date_field='date'))
        self.assertEqual([r['date'] for r in rows],['2024-01-02','2024-01-03'])
        changed=descriptor('test_input',{'snapshot':'different'},self.impl)
        with self.assertRaises(MissingInput):store.open_artifact(self.root,changed)

    def test_date_filter_excludes_future_values_before_json_decode(self):
        manifest=self.publish([{'date':'2024-01-01','value':'allowed'},
                               {'date':'2024-02-01','value':'future-value'}])
        original=store._json
        def safe(raw):
            if isinstance(raw,bytes) and b'future-value' in raw:
                self.fail('Out-of-phase value was decoded')
            return original(raw)
        with patch.object(store,'_json',side_effect=safe):
            rows=list(store.read_rows(self.root,manifest,'rows',end_exclusive='2024-01-02',date_field='date'))
        self.assertEqual(rows,[{'date':'2024-01-01','value':'allowed'}])

    def test_source_change_during_build_cannot_be_published(self):
        def produce(writer):
            writer.dependency(self.source);self.source.write_text('changed')
            writer.write_json('data',{});return {}
        with self.assertRaises(InvalidInput):store.build(self.root,self.desc,produce)
        with self.assertRaises(MissingInput):store.open_artifact(self.root,self.desc)

    def test_store_path_must_be_external_and_context_roles_are_explicit(self):
        with patch.dict(os.environ,{'GAMBIT_SHARED_INPUTS_DIR':str(self.root/'cache')}):
            with self.assertRaises(InvalidInput):directory(self.root)
        self.assertIsNone(current(self.root))
        with consumer(self.root,self.impl,request_id='request'):
            self.assertEqual(current(self.root).role,'consumer');self.assertEqual(current(self.root).request_id,'request')
            with producer(self.root,self.impl):self.assertEqual(current(self.root).role,'producer')
            self.assertEqual(current(self.root).role,'consumer')
        self.assertIsNone(current(self.root))
