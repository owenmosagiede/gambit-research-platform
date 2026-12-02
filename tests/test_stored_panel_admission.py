"""Real stored-panel intake and paired execution in isolated synthetic stores."""
from contextlib import ExitStack
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
import zipfile

from data import panel_import as panels
from data.transformations.identity import canonical_bytes
from research import feature_applications, inputs, panel_features
from research.contracts import ResearchBlocked
from runtime.research_jobs import ResearchJobs
from test_panel_import import fixture as panel_fixture
import test_paired_returns as paired_fixture
from test_research_runtime import KernelSpy


class StoredPanelAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.paired = paired_fixture.PairedTests(methodName='runTest')
        self.paired.setUp()
        self.addCleanup(self.paired.doCleanups)
        self.root = self.paired.root
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        (self.root/'config/research_execution.json').write_text(json.dumps(self.paired.fixture.profile))
        self.profile = panel_features.install_profile(self.root)
        self.features = []
        for kind, layer in (('common', 'archive'), ('etf', 'retrospective')):
            folder = self.base/kind
            package = panel_fixture(folder, kind)
            db = sqlite3.connect(folder/panels.FILES[kind][1])
            if kind == 'common':
                for key in ('available_from','available_until','period_start','period_end','reference_date','reference_end'):
                    db.execute('UPDATE feature_states SET '+key+'=replace('+key+",'2020-','2024-')")
                (folder/'engineering.json').write_text(json.dumps({'capture_at':'2024-05-02T20:00:00Z'}))
            else:
                for key in ('date','assumed_available_from'):
                    db.execute('UPDATE feature_vectors SET '+key+'=replace('+key+",'2020-','2024-')")
                db.execute("UPDATE feature_vectors SET observed_from='2024-05-02T20:00:00Z'")
            db.commit(); db.close()
            with zipfile.ZipFile(folder.with_suffix('.zip'),'w') as archive:
                for member in folder.iterdir(): archive.write(member,folder.name+'/'+member.name)
            package = panels.package_plan(folder,kind,folder.with_suffix('.zip'))
            plan = panels.make_plan([package])
            panels.install(self.root,plan,plan['plan_sha256'],isolated=True)
            feature = next(json.loads(p.read_text()) for p in (self.root/'definitions/features').glob('*/*.json')
                if json.loads(p.read_text()).get('schema_version') == panels.SCHEMA
                and json.loads(p.read_text())['body']['projection']['package'] == kind
                and json.loads(p.read_text())['body']['projection']['layer'] == layer)
            self.features.append(feature)

    def approved_fixture(self):
        # Only the test's short 2024 windows replace the fixed production boundary.
        stack = ExitStack()
        for name in ('research.contracts.profile_blockers','research.panel_features.profile_blockers',
                     'runtime.research_jobs.profile_blockers'):
            stack.enter_context(patch(name, return_value=[]))
        return stack

    def request(self, feature, rid=None):
        return dict(self.paired.intent, feature={k:feature[k] for k in ('id','version')},
                    request_id=rid or str(uuid4()))

    def test_stored_sources_skip_global_catalogue_and_preserve_frozen_packets(self):
        for feature in self.features:
            with self.subTest(package=feature['body']['projection']['package']):
                request = self.request(feature)
                baseline = self.base/(feature['id']+'-baseline')
                candidate = self.base/(feature['id']+'-candidate')
                shutil.copytree(self.root, baseline); shutil.copytree(self.root, candidate)
                a, b = ResearchJobs(baseline), ResearchJobs(candidate)
                self.addCleanup(a.close); self.addCleanup(b.close)
                with self.approved_fixture(), patch('runtime.research_jobs._requires_feature_manifest_index',return_value=True), \
                        patch('research.inputs.feature_manifest_routes',wraps=inputs.feature_manifest_routes) as routes:
                    _, created = a.submit(request)
                    self.assertTrue(created); self.assertEqual(routes.call_count,2)
                with self.approved_fixture(), patch('research.inputs.feature_manifest_routes',side_effect=AssertionError('Unrelated catalogue read')):
                    _, created = b.submit(request)
                    self.assertTrue(created)
                left, right = a._submission(request['request_id']), b._submission(request['request_id'])
                for key in ('intent','research_spec','implementation','frozen_plan','feature_application'):
                    self.assertEqual(left[key], right[key], key)
                self.assertEqual(left['frozen_plan']['paired_returns']['families'],['price_return','total_return'])

    def test_paired_saved_science_is_identical_with_and_without_catalogue_prefetch(self):
        for feature in self.features:
            with self.subTest(package=feature['body']['projection']['package']):
                request = self.request(feature)
                cases=[]
                for name, force in (('baseline',True),('candidate',False)):
                    root=self.base/(feature['id']+'-'+name);shutil.copytree(self.root,root)
                    jobs=ResearchJobs(root,kernels=KernelSpy());self.addCleanup(jobs.close)
                    with self.approved_fixture(), patch('runtime.research_jobs._requires_feature_manifest_index',return_value=force):
                        jobs.submit(request);jobs.run_pending_once()
                    job=jobs.get(request['request_id']);self.assertEqual(job['status'],'succeeded',job)
                    cases.append({kind:[p.read_bytes() for p in sorted((root/'storage/catalog'/folder).glob('*.json'))]
                        for kind,folder in (('trial','trial_ledger/records'),('admission','admission_ledger/records'),
                                            ('validation','validation_ledger/records'),('relationship','signal_library/relationships'),
                                            ('links','signal_library/research_links'))})
                self.assertEqual(cases[0],cases[1])
                self.assertEqual(len(cases[1]['trial']),20)

    def test_stored_source_scope_gate_still_rejects_universe_broadcast(self):
        self.paired.fixture.scope.update(kind='universe',members=['EURUSD','USDJPY'])
        jobs=ResearchJobs(self.root);self.addCleanup(jobs.close)
        request=self.request(self.features[0])
        with self.approved_fixture(), patch('research.inputs.feature_manifest_routes',side_effect=AssertionError('Unrelated catalogue read')), self.assertRaises(ResearchBlocked):
            jobs.submit(request)
        self.assertFalse(jobs._submission_path(request['request_id']).exists())

    def test_binding_changes_between_classification_and_freeze_still_block(self):
        feature=self.features[0];request=self.request(feature)
        path=self.root/'definitions/feature_applications/bindings'/feature['id']/'1.0.0.json'
        real=feature_applications.binding_for;calls=0
        def changed(*args):
            nonlocal calls
            calls+=1
            if calls==2:
                value=json.loads(path.read_text());value['feature']['content_sha256']='0'*64
                path.write_bytes(canonical_bytes(value)+b'\n')
            return real(*args)
        jobs=ResearchJobs(self.root);self.addCleanup(jobs.close)
        with self.approved_fixture(), patch('research.feature_applications.binding_for',side_effect=changed), self.assertRaises(ResearchBlocked):
            jobs.submit(request)
        self.assertFalse(jobs._submission_path(request['request_id']).exists())

    def test_changed_contract_is_not_a_permission_to_skip_checks(self):
        feature=self.features[0];request=self.request(feature)
        path=self.root/'definitions/feature_applications/contracts/APPLICATION_FROZEN_PANEL_SERIES/1.0.0.json'
        value=json.loads(path.read_text());value['orientation']='invalid'
        path.write_bytes(canonical_bytes(value)+b'\n')
        jobs=ResearchJobs(self.root);self.addCleanup(jobs.close)
        with self.approved_fixture(), patch('research.inputs.feature_manifest_routes',wraps=inputs.feature_manifest_routes) as routes, self.assertRaises(ResearchBlocked):
            jobs.submit(request)
        self.assertEqual(routes.call_count,2)
        self.assertFalse(jobs._submission_path(request['request_id']).exists())

    def test_existing_uuid_retry_retains_receipt_without_reconsulting_catalogue(self):
        request=self.request(self.features[0]);jobs=ResearchJobs(self.root);self.addCleanup(jobs.close)
        with self.approved_fixture(): first,created=jobs.submit(request)
        self.assertTrue(created)
        with patch('research.inputs.feature_manifest_routes',side_effect=AssertionError('Catalogue read')), \
                patch('runtime.research_jobs._requires_feature_manifest_index',side_effect=AssertionError('New classification')):
            again,created=jobs.submit(request)
        self.assertFalse(created);self.assertEqual(again['submission_receipt'],first['submission_receipt'])


if __name__ == '__main__': unittest.main()
