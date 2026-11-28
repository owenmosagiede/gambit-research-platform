"""Exact shared funding reuse across jobs, cutoffs and independent consumers."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import os
import sys
import csv
from datetime import date
from decimal import Decimal
import io
import json
from zipfile import ZipFile,ZIP_DEFLATED

from data import fx_funding
from data.shared_inputs import consumer,producer
from data.shared_inputs.contracts import MissingInput,InvalidInput
from data.shared_inputs import funding,store
from test_fx_funding import captures


class SharedFundingTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        base=Path(self.tmp.name).resolve();self.root=base/'research';self.root.mkdir()
        self.shared=base/'shared';self.impl={'fingerprint':'isolated-funding-verifier','numeric_environment':{'python':sys.version}}
        self.binding=fx_funding.install(self.root,*captures('2024-01-01','2024-01-12'))
        self.expected=fx_funding._load(self.root,self.binding)
        self.env=patch.dict(os.environ,{'GAMBIT_SHARED_INPUTS_DIR':str(self.shared)})
        self.env.start();self.addCleanup(self.env.stop)

    def test_prepare_verifies_once_and_many_jobs_never_call_oracle(self):
        with patch.object(fx_funding,'_load',wraps=fx_funding._load) as oracle:
            first=funding.prepare(self.root,self.binding,self.impl);second=funding.prepare(self.root,self.binding,self.impl)
            self.assertEqual(first,second);self.assertEqual(oracle.call_count,1)
        with patch.object(fx_funding,'_load',side_effect=AssertionError('worker called raw verifier')):
            for request in ['recipe_growth','recipe_inflation','recipe_carry']:
                with consumer(self.root,self.impl,request_id=request):
                    self.assertEqual(fx_funding.load(self.root,self.binding),self.expected)

    def test_bounded_currency_views_preserve_exact_rows_and_sgd_date_only_witness(self):
        funding.prepare(self.root,self.binding,self.impl)
        snapshot,rows=funding.read(self.root,self.binding,self.impl,currencies=['EUR','SGD'],end_exclusive='2024-01-08')
        self.assertEqual(snapshot,self.expected[0]);self.assertEqual(set(rows),{'EUR','SGD'})
        self.assertEqual(rows['EUR'],[r for r in self.expected[1]['EUR'] if r['date']<'2024-01-08'])
        self.assertEqual(rows['SGD'][:-1],[r for r in self.expected[1]['SGD'] if r['date']<'2024-01-08'])
        witness=next(r for r in self.expected[1]['SGD'] if r['date']>='2024-01-08')
        self.assertEqual(rows['SGD'][-1],dict(witness,rate_pct=None))
        self.assertIsNone(rows['SGD'][-1]['rate_pct'])

    def test_absent_or_changed_implementation_requires_external_preparation(self):
        with consumer(self.root,self.impl):
            with patch.object(fx_funding,'_load',side_effect=AssertionError('fallback')):
                with self.assertRaises(MissingInput):fx_funding.load(self.root,self.binding)
        funding.prepare(self.root,self.binding,self.impl)
        new=dict(self.impl,fingerprint='changed')
        with consumer(self.root,new):
            with self.assertRaises(MissingInput):fx_funding.load(self.root,self.binding)

    def test_source_dependency_corruption_and_revocation_block_reuse(self):
        manifest=funding.prepare(self.root,self.binding,self.impl)
        source=self.root/'storage/catalog/snapshots'/self.binding['id']/'manifest.json'
        source.write_bytes(source.read_bytes()+b' ')
        with self.assertRaises(InvalidInput):funding.read(self.root,self.binding,self.impl)
        with self.assertRaises(InvalidInput):funding.prepare(self.root,self.binding,self.impl)

    def test_producer_uses_ready_shared_funding_without_reverification(self):
        funding.prepare(self.root,self.binding,self.impl)
        with producer(self.root,self.impl):
            with patch.object(fx_funding,'_load',side_effect=AssertionError('producer repeated raw verifier')):
                self.assertEqual(fx_funding.load(self.root,self.binding),self.expected)

    def test_no_configuration_preserves_explicit_legacy_audit(self):
        with patch.dict(os.environ,{},clear=True):
            with consumer(self.root,self.impl):self.assertEqual(fx_funding.load(self.root,self.binding),self.expected)

    def test_independent_reads_do_not_share_mutable_rows(self):
        funding.prepare(self.root,self.binding,self.impl)
        _,first=funding.read(self.root,self.binding,self.impl,currencies=['EUR'])
        first['EUR'][0]['rate_pct']='999'
        _,second=funding.read(self.root,self.binding,self.impl,currencies=['EUR'])
        self.assertEqual(second['EUR'],self.expected[1]['EUR'])

    def test_currency_selection_never_opens_unrequested_rate_chunks_or_deepcopies_dataset(self):
        funding.prepare(self.root,self.binding,self.impl)
        with patch.object(store,'_bytes',wraps=store._bytes) as reads:
            with patch.object(funding,'deepcopy',side_effect=AssertionError('consumer dataset copy')):
                _,rows=funding.read(self.root,self.binding,self.impl,currencies=['EUR'],end_exclusive='2024-01-08')
        names=[call.args[2]['file'] for call in reads.call_args_list]
        self.assertTrue(all(name=='snapshot.json' or name.startswith('rates_EUR-') for name in names))
        self.assertEqual(rows['EUR'],[r for r in self.expected[1]['EUR'] if r['date']<'2024-01-08'])

    def test_invalid_currency_and_cutoff_fail_before_returning_a_view(self):
        funding.prepare(self.root,self.binding,self.impl)
        for currencies,cutoff in [(['CNH'],None),(['EUR','EUR'],None),(['EUR'],'2024-1-2')]:
            with self.assertRaises(InvalidInput):funding.read(self.root,self.binding,self.impl,currencies=currencies,end_exclusive=cutoff)

    def test_all_five_actual_carry_calculations_match_legacy_with_shared_funding(self):
        from data import fx_carry
        from data.feature_store import FeatureStore
        from data.imf_weo_archive import CURRENCIES as IMF_CURRENCIES
        from data.transformations.identity import canonical_bytes,digest
        from test_fx_carry import fixture
        from test_fx_targets import approve
        prices,_,days=fixture(1265)
        bis,sora=captures('2010-01-01','2015-02-01')
        with ZipFile(io.BytesIO(bis)) as archive:
            reader=csv.DictReader(io.StringIO(archive.read('WS_CBPOL_csv_flat.csv').decode()))
            headers=reader.fieldnames;rows=list(reader)
        # Real published-capture parsers are exercised with varying synthetic
        # rates so the 1,260-weekday family has genuine nonzero variance.
        for row in rows:
            if row['REF_AREA:Reference area'].startswith('XM:'):
                age=(date.fromisoformat(row['TIME_PERIOD:Time period or range'])-date(2010,1,1)).days
                row['OBS_VALUE:Observation Value']=str(Decimal(4)+Decimal(age)/10000)
        csv_stream=io.StringIO();writer=csv.DictWriter(csv_stream,headers);writer.writeheader();writer.writerows(rows)
        blob=io.BytesIO()
        with ZipFile(blob,'w',ZIP_DEFLATED) as archive:archive.writestr('WS_CBPOL_csv_flat.csv',csv_stream.getvalue())
        binding=fx_funding.install(self.root,blob.getvalue(),sora)
        source=FeatureStore(self.root)
        policy=approve(source,{'approval_state':'approved','representation':'simple','horizons':[1,7,21,63,252],
            'calendar_id':'RESEARCH_WEEKDAYS','calendar_version':'1.0.0','clock':'scheduled_bars',
            'entry':{'rule':'anchor_mark','delay':{'amount':0,'unit':'calendar_days'}},
            'endpoint':{'rule':'exact','tolerance':{'amount':0,'unit':'calendar_days'}}})
        (self.root/'config').mkdir(exist_ok=True)
        (self.root/'config/fx_retrospective_completion.json').write_text(json.dumps({'return_policy':policy}))
        # The inflation-adjusted family uses the actual original IMF TSV parser
        # and a complete synthetic country/group edition, rather than a patched
        # carry or macro calculation.
        country=io.StringIO();cw=csv.writer(country,delimiter='\t');cw.writerow(['ISO','WEO Subject Code','Estimates Start After','2006','2007','2008','2009'])
        for currency,entity in IMF_CURRENCIES.items():
            if entity!='G163':cw.writerow([entity,'PCPIPCH','2009','1','1','1','1'])
        group='WEO Country Group Code\tWEO Subject Code\tEstimates Start After\t2006\t2007\t2008\t2009\n163\tPCPIPCH\t2009\t2\t2\t2\t2\n'
        capture={'schema':'fx_value_macro_capture_v1','family':'weo_bilateral','editions':[
            {'id':'2010-apr','published':'2010-04-21','available_on':'2010-04-22','files':{
                'countries':source.io.blob(country.getvalue().encode(),'bin','synthetic_imf_country',None),
                'groups':source.io.blob(group.encode(),'bin','synthetic_imf_group',None)}}]}
        inflation=source.io.blob(canonical_bytes(capture),'json','synthetic_macro_capture',None)
        price_ref={'id':'SNAPSHOT_'+digest('isolated-carry-prices'),'version':'1.0.0','content_sha256':digest('isolated-carry-prices')}
        end=days[-1]
        def calculate(family):
            return fx_carry.calculate(self.root,family,'EURUSD',price_ref,binding,
                inflation if family=='real_actual' else None,end_exclusive=end)
        with patch('data.targets.fx._price_snapshot',return_value=({'body':{'instrument_id':'EURUSD'}},prices)):
            legacy={family:calculate(family) for family in fx_carry.FAMILIES}
            funding.prepare(self.root,binding,self.impl)
            with consumer(self.root,self.impl,request_id='synthetic-five-carry-recipes'):
                with patch.object(fx_funding,'_load',side_effect=AssertionError('carry worker repeated primary verification')):
                    for family in fx_carry.FAMILIES:
                        with self.subTest(family=family):
                            actual=calculate(family)
                            self.assertEqual(actual,legacy[family])
                            self.assertTrue(any(row['value'] is not None for row in actual[0]))
