"""Real P1/P2 kernels with encoded evidence and the original byte contract."""
from pathlib import Path
import hashlib
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
from benchmark_shared_inputs import run_fixture
from research import evidence_storage as storage
from research.contracts import canonical


class EvidenceScientificEquivalenceTests(unittest.TestCase):
    def test_actual_paired_p1_p2_preserve_every_canonical_payload(self):
        original=storage.publish; checked=[];encoded=[]
        def compare(root,role,value):
            # Qualification oracle only: the original full serializer is never
            # invoked by the production streaming publication path.
            expected=canonical(value)+b'\n';member=original(root,role,value)
            self.assertEqual(member['blob_sha256'],hashlib.sha256(expected).hexdigest())
            self.assertEqual(member['byte_count'],len(expected))
            payload=storage.Payload(root,member)
            with payload.open() as stream:
                offset=0
                for block in iter(lambda:stream.read(storage.CHUNK),b''):
                    self.assertEqual(block,expected[offset:offset+len(block)]);offset+=len(block)
                self.assertEqual(offset,len(expected))
            checked.append(role)
            if payload.catalog_witness:encoded.append(role)
            return member
        with patch.object(storage,'publish',compare),patch.object(storage,'enabled',return_value=True),patch.object(storage,'MIN_BYTES',0):
            result=run_fixture()
        self.assertTrue(result['comparison']['exact_saved_scientific_equality'])
        self.assertGreater(result['cases']['legacy']['operation_counts']['worker']['real_p2_kernel'],0)
        self.assertTrue(encoded)
        for role in ('aligned_sample','observation_exclusions','lineage'):self.assertIn(role,checked)
