"""Pinned synthetic source-admission boundary for isolated pool qualifications.

Only source metadata/admission is synthetic. Native recipes, prices, funding,
Target verification, preparation, kernels, publications and phase gates execute.
This module has no production source-root option or environment-based activation.
"""
from contextlib import ExitStack, contextmanager
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
from unittest.mock import patch


# Preserve the original prefix for existing one/four-request qualifications.
# Every continuation is an existing approved native operator and daily grid.
OPERATORS = ('TR_BASE_change_diff', 'TR_BASE_vol_downside', 'TR_BASE_distribution_skew',
             'TR_BASE_smooth_ew_change', 'TR_BASE_trend_ma_distance', 'TR_BASE_trend_ema_distance',
             'TR_BASE_trend_slope', 'TR_BASE_trend_slope_tstat', 'TR_BASE_momentum_skip_diff')


def _bytes(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode() + b'\n'


def generate(destination, *, jobs=20):
    from data.fx_feature_recipes import _typed_parameters, get_fx_policy
    from data.reusable_features import _definition
    from data.transformations.identity import reference
    from data.transformations.registry import Registry
    from research.feature_applications import install_binding, PER_MEMBER
    from test_feature_store import _copy_metadata_closure
    from test_paired_returns import PairedTests

    if type(jobs) is not int or not 1 <= jobs <= 40:
        raise ValueError('The isolated fixture supports one through forty recipe requests')
    destination = Path(destination).resolve()
    if not any(p.name.startswith('gambit-worker-pool-benchmark-') for p in destination.parents):
        raise ValueError('Fixture generation requires its private benchmark directory')
    fixture = PairedTests(methodName='runTest')
    fixture.setUp()
    try:
        f = fixture.fixture
        approved = Registry(Path(__file__).resolve().parents[1])
        _copy_metadata_closure(fixture.root, [approved.operator(name) for name in OPERATORS[3:]])
        registry = Registry(fixture.root)
        recipes = []
        for name in OPERATORS:
            entry = registry.operator(name)
            grid = entry['body']['execution_contract']['grid_profile']
            for parameters in registry.enumerate_grid(entry, 'daily', grid, max_combinations=10000):
                if parameters.get('basis', 'log') != 'log':
                    continue
                feature = f.fx.build_recipe(name, parameters)
                variant = {'operator': reference(entry), 'parameters': _typed_parameters(entry, parameters),
                    'grid_policy': grid, 'mode': 'internal_log_basis' if 'basis' in parameters else 'log_first',
                    'parameter_frequency': 'daily'}
                recipe = _definition(registry, get_fx_policy(fixture.root), variant)
                f.store.install_record(recipe)
                install_binding(fixture.root, recipe, PER_MEMBER)
                recipes.append({'recipe': recipe, 'feature': feature,
                    'intent': dict(fixture.intent, feature={'id': recipe['id'], 'version': recipe['version']})})
                if len(recipes) == jobs:
                    break
            if len(recipes) == jobs:
                break
        if len(recipes) != jobs:
            raise ValueError('Not enough distinct approved-grid fixture recipes')
        bundle = {'schema': 'gambit_worker_pool_data_fixture_v1', 'recipes': recipes,
            'profile': f.profile, 'scope': f.scope, 'price_snapshot': f.fx.snapshot,
            'prices': f.fx.prices, 'source_view': f.fx.view, 'source_dates': len(f.fx.days)}
        (fixture.root / 'config/research_execution.json').write_bytes(_bytes(f.profile))
        (fixture.root / 'worker-pool-fixture.json').write_bytes(_bytes(bundle))
        shutil.copytree(fixture.root, destination)
        return {'requests': jobs, 'source_dates': bundle['source_dates'],
                'fixture_sha256': hashlib.sha256(_bytes(bundle)).hexdigest()}
    finally:
        fixture.doCleanups()


def bind(root):
    root = Path(root).resolve()
    data = root / 'worker-pool-fixture.json'
    marker = root / 'ISOLATED-WORKER-POOL-FIXTURE.json'
    marker.write_bytes(_bytes({'schema': 'gambit_worker_pool_fixture_v1',
        'source_root': str(root), 'fixture_sha256': hashlib.sha256(data.read_bytes()).hexdigest()}))
    module = Path(__file__).resolve()
    return {'module_path': str(module), 'sha256': hashlib.sha256(module.read_bytes()).hexdigest(),
        'marker_path': str(marker), 'marker_sha256': hashlib.sha256(marker.read_bytes()).hexdigest(),
        'factory': 'context'}


@contextmanager
def context(root):
    root = Path(root).resolve()
    if not any(p.name.startswith('gambit-worker-pool-benchmark-') for p in root.parents):
        raise ValueError('The synthetic boundary refuses a production or arbitrary root')
    marker = json.loads((root / 'ISOLATED-WORKER-POOL-FIXTURE.json').read_bytes())
    raw = (root / 'worker-pool-fixture.json').read_bytes()
    if marker != {'schema': 'gambit_worker_pool_fixture_v1', 'source_root': str(root),
                  'fixture_sha256': hashlib.sha256(raw).hexdigest()}:
        raise ValueError('The fixture root or content differs from its pinned marker')
    bundle = json.loads(raw)
    if bundle['schema'] != 'gambit_worker_pool_data_fixture_v1':
        raise ValueError('Unknown synthetic fixture contract')
    by_recipe = {r['recipe']['id']: r for r in bundle['recipes']}
    by_feature = {r['feature']['id']: r for r in bundle['recipes']}
    def recipe(root, identity, version):
        result = by_recipe[identity]['recipe']
        if result['version'] != version:
            raise ValueError('Fixture recipe version differs')
        return deepcopy(result)
    def price(store, binding, policy, verify_rows=True):
        if binding != bundle['price_snapshot']:
            raise ValueError('Fixture price snapshot differs')
        return store.resolve(binding), deepcopy(bundle['prices']) if verify_rows else None
    def bindings(root, binding, **kwargs):
        row = by_recipe[binding['id']]
        return [{'instrument_id': 'EURUSD', 'feature': reference(row['feature']),
                 'source_view': bundle['source_view']}]
    from data.transformations.identity import reference
    with ExitStack() as stack:
        for replacement in (
            patch('research.inputs._structural_start', side_effect=lambda s, v: v['body']['coverage']['start']),
            patch('research.inputs.load_reusable_recipe', side_effect=recipe),
            patch('research.inputs.resolve_scope', side_effect=lambda *args: deepcopy(bundle['scope'])),
            patch('research.inputs.list_instruments', return_value=[{'instrument_id': 'EURUSD', 'price_snapshot': bundle['price_snapshot']}]),
            patch('research.inputs.legacy_bindings_for_recipe', side_effect=bindings),
            patch('research.inputs.legacy_recipe_projector', side_effect=lambda *args: lambda feature: deepcopy(by_feature[feature['id']]['recipe'])),
            patch('research.inputs._price_snapshot', side_effect=price),
            patch('data.targets.fx._price_snapshot', side_effect=price),
            patch('data.fx_feature_store._price_snapshot', side_effect=price),
            patch('research.contracts.profile_blockers', return_value=[]),
            patch('runtime.research_jobs.profile_blockers', return_value=[]),
        ):
            stack.enter_context(replacement)
        yield
