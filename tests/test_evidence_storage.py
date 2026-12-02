"""Logical scientific identity, bounded codecs, mixed readers and recovery."""
from copy import deepcopy
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import random
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))

from research.contracts import canonical, digest, ref, ResearchError
from research.store import ResearchStore, install_bytes
from research import evidence_storage as e


class EvidenceStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()/'source'; self.root.mkdir()

    def activate(self):
        install_bytes(e.path(self.root,e.ACTIVATION),canonical({'protocol':e.PROTOCOL,'minimum_decoded_bytes':e.MIN_BYTES,'gzip_level':6})+b'\n')

    def member(self, value=None):
        return ResearchStore(self.root).payload('aligned_sample', value if value is not None else [{'feature':'.12345678901234567','target':None,'lineage':{'ref':'same'}}]*18000)

    def loose(self, member):
        sha=member['blob_sha256']; return self.root/f'storage/payloads/sha256/{sha[:2]}/{sha}.json'

    def convert(self, member):
        return e.encode_file(self.root,self.loose(member),member,force=True)

    def test_canonical_stream_exact_for_numeric_missing_unicode_nested_values(self):
        rng=random.Random(8)
        values=[None, True, False, 0, -112, 1.0, -0.0, 1e-310, 1e308, {'x':(None,1.1,'\\\n\"\t\r\b\f/😀\ud800')}, 'é'*10000, {'é'*5000:None}]
        for _ in range(200): values.append({'z':[rng.random(),None,rng.randint(-100,100)],'a':{'b':'é'+chr(rng.randrange(0,65536))}})
        for v in values: self.assertEqual(b''.join(e.canonical_chunks(v)),canonical(v))
        for v in (float('inf'),float('nan'),{1:'bad'},set()):
            with self.assertRaises(ResearchError): b''.join(e.canonical_chunks(v))

    def test_field_name_encoding_memoization_is_pure_and_bounded(self):
        e._encoded_key.cache_clear()
        value={str(i)+'é'*200:None for i in range(500)}
        self.assertEqual(b''.join(e.canonical_chunks(value)),canonical(value))
        self.assertEqual(e._encoded_key.cache_info().maxsize,256)
        self.assertEqual(e._encoded_key.cache_info().currsize,256)
        self.assertEqual(b''.join(e.canonical_chunks({'x'*5000:1})),canonical({'x'*5000:1}))
        self.assertEqual(e._encoded_key.cache_info().currsize,256)

    def test_default_writer_is_backward_compatible_and_streams_large_value(self):
        value=[{'a':1.1,'x':None}]*100000
        with patch('research.store.canonical',side_effect=AssertionError('must stream')):
            member=self.member(value)
        expected=canonical(value)+b'\n'
        self.assertEqual(self.loose(member).read_bytes(),expected)
        self.assertEqual(member,{'role':'aligned_sample','blob_sha256':hashlib.sha256(expected).hexdigest(),'format':'json','byte_count':len(expected)})

    def test_new_encoding_keeps_manifest_and_logical_id_and_exact_bytes(self):
        self.activate(); value=[{'a':1.1,'x':None}]*100000
        artifact=ResearchStore(self.root).artifact({'test':1},{'sample':value})
        member=artifact['members'][0]; payload=e.Payload(self.root,member)
        self.assertIsNotNone(payload.catalog_witness); self.assertFalse(self.loose(member).exists())
        self.assertEqual(b''.join(payload.chunks()),canonical(value)+b'\n')
        self.assertNotEqual(payload.encoded_sha,member['blob_sha256'])
        self.assertEqual(ResearchStore(self.root).verify_artifact(ref(artifact)),artifact)
        self.assertEqual(ResearchStore(self.root).payload('sample',value),member)
        self.assertEqual(list((self.root/'storage/temporary/research-evidence').glob('*.work')),[])

    def test_existing_loose_content_is_reused_without_implicit_conversion(self):
        member=self.member(); before=self.loose(member).read_bytes(); self.activate()
        self.assertEqual(self.member(),member)
        self.assertEqual(self.loose(member).read_bytes(),before)
        self.assertIsNone(e.Payload(self.root,member).catalog_witness)

    def test_small_or_incompressible_payload_retains_loose_representation(self):
        self.activate(); small=self.member([{'a':1}]); self.assertTrue(self.loose(small).exists())
        member=self.member(os.urandom(256).hex())
        self.assertTrue(self.loose(member).exists())

    def test_migration_reconstructs_exact_bytes_without_reserialization(self):
        # Historical lexical bytes can be verified without parsing/re-encoding.
        data=b'[{"x":1.00000, "missing":null,"negative_zero":-0.0}]\n';sha=hashlib.sha256(data).hexdigest()
        member={'blob_sha256':sha,'byte_count':len(data),'format':'json','role':'aligned_sample'}
        install_bytes(self.loose(member),data);before=self.loose(member).read_bytes(); payload=self.convert(member)
        self.assertEqual(self.loose(member).read_bytes(),before)
        self.assertEqual(b''.join(payload.chunks()),data)
        self.loose(member).unlink()  # isolated migration/recovery fixture only
        self.assertEqual(b''.join(e.Payload(self.root,member).chunks()),data)

    def test_catalog_commits_only_after_physical_publication_and_recovers_retry(self):
        member=self.member(); original=self.loose(member).read_bytes()
        with patch('research.store.install_bytes',side_effect=OSError('injected publication interruption')):
            with self.assertRaises(OSError): self.convert(member)
        self.assertIsNone(e.Payload(self.root,member).catalog_witness)
        self.assertEqual(self.loose(member).read_bytes(),original)
        self.assertTrue(list((self.root/'storage/temporary/research-evidence').glob('*.work')))
        self.assertEqual(b''.join(self.convert(member).chunks()),original)

    def test_committed_catalog_never_falls_back_to_loose_on_corruption(self):
        member=self.member(); payload=self.convert(member)
        payload.file.write_bytes(b'corrupt')
        with self.assertRaises(ResearchError): e.Payload(self.root,member).verify()
        self.assertTrue(self.loose(member).exists())

    def test_rejects_truncation_concatenation_size_crc_and_logical_mismatch(self):
        member=self.member(); payload=self.convert(member); original=payload.file.read_bytes()
        variants=[original[:-1],original+b'trailing',original+gzip.compress(b'[]'),original[:-8]+b'12345678']
        for data in variants:
            sha=hashlib.sha256(data).hexdigest(); physical=e.path(self.root,f'storage/payloads/sha256/{sha[:2]}/{sha}.bin');install_bytes(physical,data)
            meta=json.loads(payload.catalog.read_bytes()); meta['physical'].update(blob_sha256=sha,byte_count=len(data));meta['record_sha256']=digest({k:v for k,v in meta.items() if k!='record_sha256'})
            payload.catalog.write_bytes(canonical(meta)+b'\n')
            with self.assertRaises(ResearchError): e.Payload(self.root,member).verify()
        bad=dict(member,byte_count=member['byte_count']+1)
        with self.assertRaises(ResearchError): e.Payload(self.root,bad)

    def test_physical_and_logical_hashes_are_both_checked(self):
        member=self.member(); payload=self.convert(member);meta=json.loads(payload.catalog.read_bytes())
        raw=b'['+b' '* (member['byte_count']-2)+b']';data=gzip.compress(raw,mtime=0);sha=hashlib.sha256(data).hexdigest()
        install_bytes(e.path(self.root,f'storage/payloads/sha256/{sha[:2]}/{sha}.bin'),data)
        meta['physical'].update(blob_sha256=sha,byte_count=len(data));meta['record_sha256']=digest({k:v for k,v in meta.items() if k!='record_sha256'});payload.catalog.write_bytes(canonical(meta)+b'\n')
        with self.assertRaises(ResearchError): e.Payload(self.root,member).verify()

    def test_guards_mutation_during_consumption_and_bounded_checks(self):
        member=self.member();payload=self.convert(member);calls=[]
        with self.assertRaises(ResearchError):
            with payload.open(lambda:calls.append(1)) as stream:
                stream.read(1);os.utime(payload.file,None)
        self.assertGreater(len(calls),5)
        with self.assertRaises(TimeoutError):
            e.Payload(self.root,member).verify(lambda:(_ for _ in ()).throw(TimeoutError()))

    def test_reader_never_uses_unbounded_file_reads(self):
        member=self.member();self.convert(member); original=Path.open
        class Bounded:
            def __init__(self,stream): self.stream=stream
            def __enter__(self):return self
            def __exit__(self,*args):return self.stream.__exit__(*args)
            def read(self,n=-1):
                if n<0 or n>e.CHUNK: raise AssertionError('unbounded read')
                return self.stream.read(n)
            def __getattr__(self,k):return getattr(self.stream,k)
        def opened(p,*args,**kwargs):return Bounded(original(p,*args,**kwargs))
        with patch.object(Path,'open',opened):e.Payload(self.root,member).verify()

    def test_unknown_protocol_symlinks_and_invalid_activation_fail_closed(self):
        member=self.member();payload=self.convert(member);meta=json.loads(payload.catalog.read_bytes());meta['protocol']='unknown';payload.catalog.write_bytes(canonical(meta)+b'\n')
        with self.assertRaises(ResearchError):e.Payload(self.root,member)
        payload.catalog.unlink();payload.catalog.symlink_to(self.loose(member))
        with self.assertRaises(ResearchError):e.Payload(self.root,member)
        install_bytes(e.path(self.root,e.ACTIVATION),b'{}\n')
        with self.assertRaises(ResearchError):e.enabled(self.root)

    def test_charts_pages_and_scientific_manifests_equivalent_after_conversion(self):
        from test_feature_research_dashboard import fixture
        from api.feature_research import trial_evidence
        from read_model.chart_evidence import project_trial,source_read_only
        trial=fixture(self.root,mode='TS')[0]
        api=trial_evidence(self.root,trial['id']);page=trial_evidence(self.root,trial['id'],'aligned_sample',100)
        chart=project_trial(self.root,trial)
        for ar in trial['body']['artifact_manifests']:
            artifact=ResearchStore(self.root).verify_artifact(ar)
            for member in artifact['members']:
                self.convert(member); self.loose(member).unlink()
            self.assertEqual(ResearchStore(self.root).verify_artifact(ar),artifact)
        self.assertEqual(trial_evidence(self.root,trial['id']),api)
        self.assertEqual(trial_evidence(self.root,trial['id'],'aligned_sample',100),page)
        with source_read_only(self.root):after=project_trial(self.root,trial)
        for key in ('chart','artifacts','verified_roles','authority','artifact_manifests'):self.assertEqual(chart[key],after[key])

    def test_backup_restore_and_export_include_encoding_closure(self):
        from test_cloud_backup import backup,FakeServices
        from cloud_migration import export
        from verify_cloud_store import graph
        artifact=ResearchStore(self.root).artifact({'test':1},{'sample':[{'a':1}]*100})
        member=artifact['members'][0];self.convert(member);self.loose(member).unlink()
        output=self.root.parent/'backup';backup.stage({'research_platform':self.root},output,FakeServices(False));backup.verify(output)
        restored=output/'research_platform'
        self.assertEqual(ResearchStore(restored).verify_artifact(ref(artifact)),artifact)
        self.assertEqual(graph(restored)['errors'],[])
        destination=self.root.parent/'export';export(self.root,destination)
        self.assertEqual(ResearchStore(destination).verify_artifact(ref(artifact)),artifact)
        self.assertEqual(graph(destination)['errors'],[])

    def test_finite_plan_excludes_raw_shared_objects_and_rejects_unknown_catalogues(self):
        from compress_research_evidence import plan
        a=ResearchStore(self.root).artifact({'case':1},{'sample':[{'x':'same'}]*90000})
        m=a['members'][0]
        install_bytes(self.root/'storage/catalog/raw_fixture.json',canonical({'member':m})+b'\n')
        reviewed=plan(self.root)
        self.assertEqual(reviewed['entries'],[]);self.assertEqual(reviewed['shared_hashes_excluded'],1)
        # Policy evidence readers accept sha256/byte_count without requiring a
        # row_count field. Conservatively protect that raw JSON binding too.
        (self.root/'storage/catalog/raw_fixture.json').write_bytes(canonical({'payload':{
            'sha256':m['blob_sha256'],'byte_count':m['byte_count']}})+b'\n')
        self.assertEqual(plan(self.root)['entries'],[])
        oversized=self.root/'storage/catalog/unknown.json'
        with oversized.open('wb') as f:f.truncate(8*1024*1024+1)
        with self.assertRaisesRegex(ResearchError,'oversized'):plan(self.root)

    def test_finite_conversion_is_additive_and_interrupted_attempt_can_resume(self):
        from compress_research_evidence import plan,convert
        self.activate();a=ResearchStore(self.root).artifact({'case':1},{'sample':[{'x':'same'}]*90000})
        # Activated publication is already encoded; use an equivalent loose
        # history fixture for the conversion exercise.
        for m in a['members']:
            payload=e.Payload(self.root,m)
            install_bytes(self.loose(m),b''.join(payload.chunks()))
            payload.catalog.unlink()
        reviewed=plan(self.root);self.assertEqual(len(reviewed['entries']),1)
        work=self.root.parent/'migration'
        with patch('compress_research_evidence.shutil.copyfile',side_effect=OSError('injected restore-copy interruption')):
            with self.assertRaises(OSError):convert(self.root,reviewed,work)
        failed=list(work.glob('attempt-*/FAILED.json'));self.assertEqual(len(failed),1)
        convert(self.root,reviewed,work)
        self.assertTrue(failed[0].exists());self.assertEqual(len(list(work.glob('attempt-*/COMPLETE.json'))),1)
        self.assertTrue(self.loose(a['members'][0]).is_file())
        self.assertEqual(ResearchStore(self.root).verify_artifact(ref(a)),a)
        convert(self.root,reviewed,work)  # idempotent proof, new attempt receipt
        self.assertEqual(len(list(work.glob('attempt-*/COMPLETE.json'))),2)

    def test_conversion_obeys_existing_execution_ownership_and_changed_plan(self):
        from compress_research_evidence import plan,convert
        from research.store import lock
        self.activate();reviewed=plan(self.root)
        with lock(self.root,'research-executor'):
            with self.assertRaisesRegex(ResearchError,'drain execution'):convert(self.root,reviewed,self.root.parent/'migration')
        install_bytes(self.root/'config/new.json',b'{}\n')
        with self.assertRaisesRegex(ResearchError,'changed'):convert(self.root,reviewed,self.root.parent/'migration')

    def test_release_and_rollback_require_all_compatible_readers(self):
        from test_release_workflow import server
        self.activate()
        required={'src/research/evidence_storage.py':b'gambit_research_evidence_gzip_v1','src/research/store.py':b'from .evidence_storage import Payload','src/read_model/chart_evidence.py':b'from research.evidence_storage import Payload','src/api/feature_research.py':b'from research.evidence_storage import Payload','tools/verify_cloud_store.py':b'from research.evidence_storage import Payload','tools/cloud_migration.py':b'from research.evidence_storage import Payload'}
        server.require_packed_reader(self.root,required)
        for k in required:
            with self.assertRaisesRegex(RuntimeError,'compatible reader'):server.require_packed_reader(self.root,dict(required,**{k:None}))
