"""Operation-local pure relationships do not cache native authorization/evidence."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from research.contracts import ref
from runtime.worker_pool_registry import PoolConflict
from services.worker_pool_phase import phase_state
from services import worker_pool_mutations as mutations
import test_worker_pool_mutations as fixture


class RelationshipContextTests(TestCase):
    def setUp(self):
        fixture.MutationTests.setUp(self)

    def finished(self):
        return fixture.MutationTests.completed_science(self)

    def task(self, phase='P1'):
        return fixture.MutationTests.task(self, phase)

    def test_one_map_serves_all_record_checks_and_phase_closure_in_each_mutation(self):
        finished = self.finished(); self.jobs._update(self.rid, status='p2', stage='P2')
        task = self.task('P2'); payload = {'request_id':self.rid,'changes':{'message':'Operational progress only'}}
        with patch.object(self.native, '_relations', wraps=self.native._relations) as maps, \
             patch.object(self.native, '_bound_record', wraps=self.native._bound_record) as bound, \
             patch.object(self.jobs.store, 'resolve', wraps=self.jobs.store.resolve) as resolves:
            first = mutations.validate(self.native, 'update', payload, task)
            self.assertEqual(maps.call_count, 1)
            self.assertGreater(bound.call_count, 4)
            before = resolves.call_count
            second = mutations.validate(self.native, 'update', payload, task)
            self.assertEqual(maps.call_count, 2)
            self.assertGreater(resolves.call_count, before, 'Native evidence must be independently resolved again')
        self.assertIsNot(first['relationship_context'], second['relationship_context'])
        self.assertEqual(first['files'], second['files'])
        self.assertEqual(phase_state(self.jobs,self.rid,results=finished['results']),
                         phase_state(self.jobs,self.rid,results=finished['results'],relationship_context=first['relationship_context']))

    def test_one_map_per_multirecord_publication_and_new_recovery_validation(self):
        self.finished(); original = self.jobs._submission(self.rid)
        records = list(self.native._relations(original).values())
        self.assertGreater(len(records), 1)
        proposal = {'metadata':{'native_kind':'research_record','record_kind':'relationship'},'files':[
            {'area':'research','destination':self.jobs.store.path('relationship',record['id']).relative_to(self.root).as_posix(),
             'sealed_path':str(self.jobs.store.path('relationship',record['id']))} for record,_ in records]}
        task = self.task()
        with patch.object(self.native,'_relations',wraps=self.native._relations) as maps, \
             patch.object(self.native,'_bound_record',wraps=self.native._bound_record) as bound:
            first = self.native._validate_files(proposal,task)
            self.assertEqual(maps.call_count,1)
            self.assertEqual(bound.call_count,len(records))
            recovered = self.native._validate_files(proposal,task)
            self.assertEqual(maps.call_count,2)
        self.assertEqual(first,recovered)
        self.assertEqual(first['references'],[ref(record) for record,_ in records])

    def test_context_rejects_changed_request_submission_and_plan_without_rebuilding(self):
        original = self.jobs._submission(self.rid)
        with patch.object(self.native,'_relations',wraps=self.native._relations) as maps:
            context = self.native._relationship_context(original)
            record = next(iter(context.for_original(original).values()))[0]
            for field in ('request_id','record_sha256','frozen_plan'):
                changed = deepcopy(original)
                if field == 'frozen_plan': changed[field]['horizons'] = [1]
                else: changed[field] = 'another-origin'
                with self.subTest(field=field), self.assertRaisesRegex(PoolConflict,'request/submission/plan'):
                    self.native._bound_record('relationship',record,changed,self.task(),relationship_context=context)
            self.assertEqual(maps.call_count,1)
        other = fixture.intent(mode='TS'); other['feature']['id'] = 'FEATURE_RECIPE_'+'b'*64
        self.jobs.submit(other)
        with self.assertRaises(PoolConflict): context.for_original(self.jobs._submission(other['request_id']))

    def test_relationship_branches_and_nested_bindings_own_the_private_plan_snapshot(self):
        original = self.jobs._submission(self.rid); saved = deepcopy(original['frozen_plan'])
        with patch.object(self.native,'_relations',wraps=self.native._relations) as maps:
            context = self.native._relationship_context(original)
            values = context.for_original(original); before = deepcopy(values)
            record, branch = next(iter(values.values()))
            self.assertIsNot(branch,original['frozen_plan'])
            self.assertIsNot(branch['recipe'],original['frozen_plan']['recipe'])
            self.assertIsNot(record['body']['targets'][0],original['frozen_plan']['members'][0]['targets']['1']['definition'])
            original['frozen_plan']['recipe']['id'] = 'CHANGED_RECIPE'
            original['frozen_plan']['members'][0]['targets']['1']['definition']['id'] = 'CHANGED_TARGET'
            self.assertEqual(values,before)
            with self.assertRaises(PoolConflict): context.for_original(original)
            original['frozen_plan'].clear(); original['frozen_plan'].update(saved)
            self.assertEqual(context.for_original(original),before)
            self.assertEqual(maps.call_count,1)

    def test_orphan_event_recovery_builds_fresh_map_and_reuses_exact_event(self):
        task = self.task(); payload = {'request_id':self.rid,'changes':{'status':'resolving','stage':'preflight'}}
        original_install = __import__('runtime.research_jobs',fromlist=['install_bytes']).install_bytes
        class InterruptedProjection(BaseException): pass
        def install(path,data,**options):
            if options.get('mutable') and path == self.jobs._job_path(self.rid): raise InterruptedProjection()
            return original_install(path,data,**options)
        with patch.object(self.native,'_relations',wraps=self.native._relations) as maps:
            first = mutations.validate(self.native,'update',payload,task,intent_id='COMMIT_context_recovery')
            with patch('runtime.research_jobs.install_bytes',side_effect=install), self.assertRaises(InterruptedProjection):
                with self.native._writer(), self.registry.guard():
                    mutations.apply(self.native,'update',payload,task,'COMMIT_context_recovery',first)
            recovered = mutations.validate(self.native,'update',payload,task,intent_id='COMMIT_context_recovery',recovery=True)
            self.assertEqual(maps.call_count,2)
        self.assertIsNot(first['relationship_context'],recovered['relationship_context'])
        self.assertIsNotNone(recovered['orphan'])
        before = self.jobs._read_job(self.rid)
        with self.native._writer(), self.registry.guard():
            mutations.apply(self.native,'update',payload,task,'COMMIT_context_recovery',recovered)
        self.assertEqual(self.jobs._read_job(self.rid),before)
