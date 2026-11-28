"""Persistent verification witnesses preserve exact scope across registry growth."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json,os

from data import fx_funding,verified_inputs
from data.shared_inputs import consumer,producer,funding,store
from data.shared_inputs.contracts import InvalidInput,descriptor
from data.shared_inputs.witnesses import precise_definition_witnesses
from runtime.research_jobs import implementation
from test_fx_funding import captures


class SharedInputReviewTests(TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        base=Path(self.temp.name).resolve();self.root=base/'research';self.root.mkdir()
        self.shared=base/'shared'
        self.environment=patch.dict(os.environ,{'GAMBIT_SHARED_INPUTS_DIR':str(self.shared)})
        self.environment.start();self.addCleanup(self.environment.stop)
        self.folders=('feature_recipes','features','datasets','source_views','transformations','policies','providers','scopes')
        for name in self.folders:(self.root/'definitions'/name).mkdir(parents=True)
        self.binding=fx_funding.install(self.root,*captures('2024-01-01','2024-01-12'))
        self.impl=implementation()

    def test_unrelated_recipe_registration_preserves_funding_verification_and_data(self):
        manifest=funding.prepare(self.root,self.binding,self.impl)
        before=funding.read(self.root,self.binding,self.impl)
        other=self.root/'definitions/features/FEATURE_UNRELATED';other.mkdir()
        (other/'1.0.0.json').write_text('{}')
        same=store.open_artifact(self.root,funding.descriptor(self.binding,self.impl))
        self.assertEqual(same,manifest)
        self.assertEqual(funding.read(self.root,self.binding,self.impl),before)
        for name in self.folders:
            self.assertNotIn(str(self.root/'definitions'/name),manifest['dependencies'])

    def test_new_exact_conflicting_definition_invalidates_without_losing_ambiguity_checks(self):
        funding.prepare(self.root,self.binding,self.impl)
        conflict=self.root/'definitions/features'/self.binding['id'];conflict.mkdir()
        (conflict/(self.binding['version']+'.json')).write_text('{}')
        with self.assertRaises(InvalidInput):
            store.open_artifact(self.root,funding.descriptor(self.binding,self.impl))
        with self.assertRaises(InvalidInput):
            funding.prepare(self.root,self.binding,self.impl)

    def test_legacy_execution_keeps_compact_directory_witnesses_and_precise_context_resets(self):
        candidate=self.root/'definitions/features/FEATURE_NEW/1.0.0.json'
        ordinary={};token=verified_inputs._DEPENDENCIES.set(ordinary)
        try:
            verified_inputs.probe_definition(candidate)
            self.assertIn(str(self.root/'definitions/features'),ordinary)
            exact={};inner=verified_inputs._DEPENDENCIES.set(exact)
            try:
                with precise_definition_witnesses():
                    verified_inputs.probe_definition(candidate)
                self.assertEqual(exact,{str(candidate):None})
            finally:verified_inputs._DEPENDENCIES.reset(inner)
            ordinary.clear();verified_inputs.probe_definition(candidate)
            self.assertIn(str(self.root/'definitions/features'),ordinary)
        finally:verified_inputs._DEPENDENCIES.reset(token)

    def test_worker_consumer_cannot_invoke_a_builder_even_for_an_existing_artifact(self):
        wanted=descriptor('review_input',{'source':'exact'},self.impl)
        calls=[]
        def produce(writer):calls.append(1);writer.write_json('value',{'value':'1'});return {}
        with consumer(self.root,self.impl):
            with self.assertRaisesRegex(InvalidInput,'cannot build'):store.build(self.root,wanted,produce)
        self.assertFalse(self.shared.exists());self.assertFalse(calls)
        with producer(self.root,self.impl):store.build(self.root,wanted,produce)
        with consumer(self.root,self.impl):
            with self.assertRaisesRegex(InvalidInput,'cannot build'):store.build(self.root,wanted,produce)
        self.assertEqual(calls,[1])

    def test_concurrent_precise_builders_do_not_change_unrelated_thread_witnesses(self):
        original=verified_inputs.probe_definition
        entered=[Event(),Event()];release=[Event(),Event()]
        candidate=self.root/'definitions/features/FEATURE_NEW/1.0.0.json'
        def worker(index):
            observed={};token=verified_inputs._DEPENDENCIES.set(observed)
            try:
                with precise_definition_witnesses():
                    verified_inputs.probe_definition(candidate)
                    entered[index].set()
                    if not release[index].wait(5):raise TimeoutError('Concurrent witness fixture timed out')
                return observed
            finally:verified_inputs._DEPENDENCIES.reset(token)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures=[pool.submit(worker,index) for index in range(2)]
            try:
                self.assertTrue(all(event.wait(5) for event in entered))
                ordinary={};token=verified_inputs._DEPENDENCIES.set(ordinary)
                try:verified_inputs.probe_definition(candidate)
                finally:verified_inputs._DEPENDENCIES.reset(token)
                self.assertEqual(set(ordinary),{str(self.root/'definitions/features')})
                release[0].set();self.assertEqual(futures[0].result(5),{str(candidate):None})
                self.assertIsNot(verified_inputs.probe_definition,original)
                release[1].set();self.assertEqual(futures[1].result(5),{str(candidate):None})
            finally:
                for event in release:event.set()
                for future in futures:future.result(5)
        self.assertIs(verified_inputs.probe_definition,original)
