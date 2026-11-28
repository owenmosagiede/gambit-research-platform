"""Shared Target equivalence and reuse in isolated synthetic research stores."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest
from unittest.mock import patch

from data.shared_inputs import consumer
from data.shared_inputs import store
from data.shared_inputs.contracts import InvalidInput, MissingInput, key_for
from data.shared_inputs import targets
from research import inputs
from research.schedule import period_for
import test_research_inputs as source_fixture
import test_paired_returns as paired_fixture
import test_fx_targets as native_fixture


IMPLEMENTATION = {'profile': 'isolated_shared_target_equivalence',
                  'files': {'synthetic_verifier.py': 'a' * 64},
                  'numeric_environment': {'python': 'ISOLATED_TEST_ONLY'},
                  'fingerprint': 'b' * 64}


class SharedTargetTests(unittest.TestCase):
    def setUp(self):
        fixture = source_fixture.ResearchInputsTests(methodName='runTest')
        fixture.setUp(); self.addCleanup(fixture.tearDown)
        self.fixture, self.root, self.plan = fixture, fixture.root, fixture.plan()
        self.pool = TemporaryDirectory(prefix='gambit-isolated-shared-targets-')
        self.addCleanup(self.pool.cleanup)
        settings = patch.dict(os.environ, {'GAMBIT_SHARED_INPUTS_DIR': str(Path(self.pool.name).resolve())})
        settings.start(); self.addCleanup(settings.stop)

    def request(self, horizon=1, phase='P1'):
        return targets.requirements(self.plan, phase, [horizon])[0]

    def test_spot_rows_exclusions_and_semantic_ids_equal_oracle_without_warm_replay(self):
        member = self.plan['members'][0]; period = period_for(self.plan, 'P1', 1)
        expected = inputs._load_target_verified(self.root, member, self.plan, period, 1)
        targets.prepare(self.root, self.request(), IMPLEMENTATION)
        with (consumer(self.root, IMPLEMENTATION, self.plan),
              patch('research.inputs._load_target_verified', side_effect=AssertionError('Target replay')),
              patch('research.inputs.construct_rows', side_effect=AssertionError('Target arithmetic')),
              patch('research.inputs._price_snapshot', side_effect=AssertionError('Price replay'))):
            actual = inputs._load_target(self.root, member, self.plan, period, 1)
        self.assertEqual(expected, actual)
        self.assertTrue(actual[0])
        self.assertTrue(all(row['entry_time'] >= period['start_inclusive'] and
                            row['exit_time'] < period['end_exclusive'] for row in actual[0]))

    def test_different_recipes_share_target_key_and_reused_publication(self):
        original = targets.descriptors(self.plan, 'P1', IMPLEMENTATION, [1])[0]
        other = deepcopy(self.plan)
        other['recipe'] = {'id': 'OTHER_ISOLATED_RECIPE', 'version': '1.0.0', 'content_sha256': 'c'*64}
        other['plan_id'] = inputs._plan_id(other)
        same = targets.descriptors(other, 'P1', IMPLEMENTATION, [1])[0]
        self.assertEqual(key_for(original), key_for(same))
        first = targets.prepare(self.root, self.request(), IMPLEMENTATION)
        with patch('research.inputs._load_target_verified', side_effect=AssertionError('Duplicate preparation')):
            second = targets.prepare(self.root, targets.requirements(other, 'P1', [1])[0], IMPLEMENTATION)
        self.assertEqual(first, second)
        changed = deepcopy(IMPLEMENTATION); changed['files']['synthetic_verifier.py'] = 'd'*64
        self.assertNotEqual(key_for(original), key_for(targets.descriptors(other, 'P1', changed, [1])[0]))

    def test_horizons_share_prepared_price_endpoints_and_schedule(self):
        with patch('research.inputs._price_snapshot', side_effect=self.fixture.price) as replay:
            targets.prepare(self.root, self.request(1), IMPLEMENTATION)
            count = replay.call_count
            self.assertGreater(count, 0)
            targets.prepare(self.root, self.request(7), IMPLEMENTATION)
        self.assertEqual(count, replay.call_count)
        self.assertNotEqual(key_for(targets.descriptors(self.plan, 'P1', IMPLEMENTATION, [1])[0]),
                            key_for(targets.descriptors(self.plan, 'P1', IMPLEMENTATION, [7])[0]))

    def test_missing_target_never_prepares_in_consumer(self):
        before = sorted(str(p.relative_to(self.pool.name)) for p in Path(self.pool.name).rglob('*'))
        member = self.plan['members'][0]; period = period_for(self.plan, 'P1', 1)
        with (consumer(self.root, IMPLEMENTATION, self.plan),
              patch('research.inputs._load_target_verified', side_effect=AssertionError('Worker prepared'))):
            with self.assertRaises(MissingInput):
                inputs._load_target(self.root, member, self.plan, period, 1)
        self.assertEqual(before, sorted(str(p.relative_to(self.pool.name)) for p in Path(self.pool.name).rglob('*')))

    def test_original_source_replacement_invalidates_parent_artifact(self):
        targets.prepare(self.root, self.request(), IMPLEMENTATION)
        path = self.root / 'storage/catalog/snapshots' / self.fixture.fx.snapshot['id'] / 'manifest.json'
        raw = path.read_bytes(); path.write_bytes(raw)
        with consumer(self.root, IMPLEMENTATION, self.plan):
            with self.assertRaises(InvalidInput):
                inputs._load_target(self.root, self.plan['members'][0], self.plan,
                                    period_for(self.plan, 'P1', 1), 1)

    def test_p2_preparation_requires_actual_request_before_oracle(self):
        with patch('research.inputs._load_target_verified', side_effect=AssertionError('Unadmitted P2 replay')):
            with self.assertRaisesRegex(InvalidInput, 'authoritative request'):
                targets.prepare(self.root, self.request(1, 'P2'), IMPLEMENTATION)

    def test_p1_publisher_rejects_a_requirement_outside_its_supplied_plan(self):
        wrong = deepcopy(self.request())
        wrong['inputs']['period']['end_exclusive'] = '2024-02-01'
        with patch('research.inputs._load_target_verified', side_effect=AssertionError('Mismatched P1 replay')):
            with self.assertRaisesRegex(InvalidInput, 'frozen request'):
                targets.prepare(self.root, wrong, IMPLEMENTATION, plan=self.plan)

    def test_consumer_cannot_substitute_another_period(self):
        member = self.plan['members'][0]
        wrong = dict(period_for(self.plan, 'P1', 1), end_exclusive='2024-02-01')
        with consumer(self.root, IMPLEMENTATION, self.plan):
            with self.assertRaisesRegex(InvalidInput, 'exact frozen phase'):
                inputs._load_target(self.root, member, self.plan, wrong, 1)

    def test_p2_artifact_content_is_independent_of_the_authorizing_job(self):
        requirement = self.request(1, 'P2')
        references = []
        with TemporaryDirectory(prefix='gambit-isolated-other-shared-targets-') as second:
            for folder, owner in [(self.pool.name, 'first'), (second, 'second')]:
                with (patch.dict(os.environ, {'GAMBIT_SHARED_INPUTS_DIR': str(Path(folder).resolve())}),
                      patch('runtime.input_preparation.validate_admission', return_value={'request_id': owner, 'P1': owner})):
                    result = targets.prepare(self.root, requirement, IMPLEMENTATION,
                                             plan=self.plan, request_id=owner)
                references.append(store.manifest_reference(result))
        self.assertEqual(references[0], references[1])


class SharedPairedTargetTests(unittest.TestCase):
    def setUp(self):
        fixture = paired_fixture.PairedTests(methodName='runTest')
        fixture.setUp(); self.addCleanup(fixture.doCleanups)
        self.fixture, self.root = fixture, fixture.root
        self.plan = inputs.resolve_plan(self.root, fixture.intent, fixture.fixture.profile)
        self.pool = TemporaryDirectory(prefix='gambit-isolated-shared-paired-')
        self.addCleanup(self.pool.cleanup)
        settings = patch.dict(os.environ, {'GAMBIT_SHARED_INPUTS_DIR': str(Path(self.pool.name).resolve())})
        settings.start(); self.addCleanup(settings.stop)

    def test_paired_labels_and_lineage_equal_without_duplicate_spot_or_funding_replay(self):
        from research.paired_returns import branch_data
        prepared = inputs.prepare_phase(self.root, self.plan, 'P1')
        common = inputs.load_phase(self.root, self.plan, prepared, 'P1', 1)
        expected = branch_data(self.root, self.plan, common, 'total_return', 'P1', 1)
        for requirement in targets.requirements(self.plan, 'P1', [1]):
            targets.prepare(self.root, requirement, IMPLEMENTATION)
        with (consumer(self.root, IMPLEMENTATION, self.plan),
              patch('research.inputs._load_target', side_effect=AssertionError('Duplicate spot read')),
              patch('research.inputs._load_target_verified', side_effect=AssertionError('Spot replay')),
              patch('data.fx_funding._load', side_effect=AssertionError('Raw funding replay')),
              patch('data.targets.fx_total.construct', side_effect=AssertionError('Financing reconstruction'))):
            actual = branch_data(self.root, self.plan, common, 'total_return', 'P1', 1)
        self.assertEqual(expected, actual)

    def test_total_horizons_share_one_primary_funding_verification(self):
        from data import fx_funding
        with patch('data.fx_funding._load', wraps=fx_funding._load) as replay:
            for requirement in targets.requirements(self.plan, 'P1', [1, 7]):
                targets.prepare(self.root, requirement, IMPLEMENTATION)
        self.assertEqual(1, replay.call_count)


class SharedNativeTargetTests(unittest.TestCase):
    def test_actual_source_closure_and_target_oracle_reuse_without_source_mocks(self):
        fixture = native_fixture.FXTargetPersistenceTests(methodName='runTest')
        fixture.setUp(); self.addCleanup(fixture.tearDown)
        root = fixture.root
        built = fixture.build()
        output = built[0]
        saved = native_fixture.read_materialization(root, output['materialization']['id'])
        from data.transformations.identity import reference
        binding = {'definition': reference(saved['definition']),
                   'materialization': output['materialization']}
        member = {'instrument_id': 'EURUSD', 'price_snapshot': fixture.snapshot, 'targets': {'1': binding}}
        plan = {'members': [member], 'horizons': [1], 'mode': 'TS',
                'batch_policy': fixture.policy, 'knowledge_cutoff': '2026-10-09',
                'periods': {'P1': {'start_inclusive': '2020-01-01', 'end_exclusive': '2020-02-01'},
                            'P2': {'start_inclusive': '2020-02-01', 'end_exclusive': '2020-03-01'}}}
        period = plan['periods']['P1']
        expected = inputs._load_target_verified(root, member, plan, period, 1)
        with TemporaryDirectory(prefix='gambit-isolated-shared-native-') as pool:
            with patch.dict(os.environ, {'GAMBIT_SHARED_INPUTS_DIR': str(Path(pool).resolve())}):
                targets.prepare(root, targets.requirements(plan, 'P1')[0], IMPLEMENTATION)
                # An unrelated append cannot alter the already frozen price,
                # calendar or return semantics and should not revoke this key.
                native_fixture.add(inputs.TargetStore(root), 'onboarding_evidence',
                                   {'kind': 'ISOLATED_UNRELATED_SHARED_INPUT_APPEND'})
                with (consumer(root, IMPLEMENTATION, plan),
                      patch('research.inputs._load_target_verified', side_effect=AssertionError('Target replay')),
                      patch('research.inputs._price_snapshot', side_effect=AssertionError('Source replay'))):
                    actual = inputs._load_target(root, member, plan, period, 1)
        self.assertEqual(expected, actual)


if __name__ == '__main__':
    unittest.main()
