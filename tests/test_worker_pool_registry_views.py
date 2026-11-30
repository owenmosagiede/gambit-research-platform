"""Routine scheduling reads stay bounded as completed history grows."""
from contextlib import nullcontext
import tempfile
import unittest
from unittest.mock import patch

from runtime.worker_pool_registry import Registry, canonical, PoolConflict


class RegistryReadViews(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(); self.addCleanup(self.temporary.cleanup)
        self.registry = Registry(self.temporary.name)
        self.registry.start_coordinator(host_boot_id='boot',session_id='coordinator')
        self.registry.set_mode('running')
        self.ids = [self.registry.add_task(kind='research',request_id='r'+str(i),phase='P1',attempt_id='a'+str(i)) for i in range(5)]
        self.registry.register_worker('worker','worker-session',implementation={'id':'fixture'},host_boot_id='boot',process_identity={'pid':1})
        self.claim = self.registry.claim('worker','worker-session',self.ids[0])

    def test_pages_counts_and_mode_do_not_take_publication_fence(self):
        with patch.object(self.registry,'guard',side_effect=AssertionError('Read acquired writer fence')):
            self.assertEqual(self.registry.mode(),'running')
            self.assertEqual(self.registry.counts()['tasks'],{'ready':4,'running':1})
            first = self.registry.tasks(limit=2)
            rest = self.registry.tasks(limit=2,after=first[-1]['id'])
            self.assertEqual(len(first),2); self.assertEqual(len(rest),2)
            self.assertEqual(len({r['id'] for r in first+rest}),4)
            self.assertEqual(len(self.registry.claims(states=['active'],limit=1)),1)
            self.assertEqual(self.registry.claims(states=[]),[])
            self.assertEqual(self.registry.intents(limit=1),[])

    def test_seal_selection_returns_only_requested_metadata_without_decoding_history(self):
        with self.registry.guard() as guard:
            for i in range(20):
                proposal = {'id':'seal'+str(i),'claim':{'worker_id':'worker'},'extra':'x'*1000}
                guard.connection.execute('INSERT INTO commit_intents VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                    ('intent'+str(i),self.ids[0],self.claim['token'],self.claim['epoch'],'publish_files',
                     canonical(proposal),'null','committed','{}',None,0,0))
        self.assertEqual(self.registry.sealed_states(['seal7','absent']),
            {'seal7':{'intent_id':'intent7','state':'committed','worker_id':'worker','session_id':None}})
        self.assertEqual(len(self.registry.intents(states=['committed'],limit=3)),3)
        self.assertEqual(self.registry.counts()['commit_intents'],{'committed':20})

    def test_page_and_selection_bounds_cannot_be_disabled(self):
        for limit in (0,10001,True):
            with self.assertRaises(ValueError): self.registry.tasks(limit=limit)
        with self.assertRaises(ValueError): self.registry.sealed_states(['x']*257)
        with self.assertRaises(ValueError): self.registry.claims(states='active')

    def test_actual_seal_and_chunk_reads_use_metadata_indexes(self):
        queries=[]
        with self.registry._read() as database:
            database.set_trace_callback(queries.append)
            with patch.object(self.registry,'_read',side_effect=lambda:nullcontext(database)):
                self.registry.sealed_states(['seal'])
                self.registry.compatible_chunks({}, {'fingerprint':'a'*64}, '2024')
            database.set_trace_callback(None)
            plans=[' '.join(str(row[3]) for row in database.execute('EXPLAIN QUERY PLAN '+query))
                   for query in queries if query.startswith('SELECT')]
        self.assertEqual(len(plans),2)
        self.assertIn('sealed_proposal_id',plans[0])
        self.assertIn('reusable_chunk_lookup',plans[1])
        self.assertTrue(all('SCAN ' not in plan for plan in plans),plans)

    def test_reverse_graph_finds_all_requesters_without_truncating_repairs(self):
        source=self.registry.add_task(kind='preparation',artifact_key='shared',attempt_id='source')
        left=self.registry.add_task(kind='preparation',artifact_key='left',attempt_id='left',dependencies=[source])
        right=self.registry.add_task(kind='preparation',artifact_key='right',attempt_id='right',dependencies=[source])
        self.registry.add_task(kind='research',request_id='linked-a',phase='P1',attempt_id='linked-a',dependencies=[left,right])
        self.registry.add_task(kind='research',request_id='linked-b',phase='P2',attempt_id='linked-b',dependencies=[right])
        cancelled=self.registry.add_task(kind='research',request_id='withdrawn',phase='P1',attempt_id='withdrawn',dependencies=[left])
        self.registry.cancel(cancelled)
        self.assertEqual(self.registry.dependent_requests(source),['linked-a','linked-b'])
        with self.assertRaisesRegex(PoolConflict,'repair budget'):
            self.registry.dependent_requests(source,limit=1)


if __name__=='__main__':unittest.main()
