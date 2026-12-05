"""Bounded request-scoped metadata replay, with unchanged authority checks."""
import json
import sqlite3
import time
import unittest
from unittest.mock import patch
from read_model.extract import VerifiedEventRoutes, Extractor
from read_model.storage import IntegrityFailure, encoded
from read_model.unit_cache import pack
from research.contracts import digest


class EventRouteTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE units(kind TEXT,id TEXT,dependencies TEXT,value TEXT,PRIMARY KEY(kind,id))')
        self.routes=VerifiedEventRoutes(self.db)

    def add(self,rid,sequence,*,plain=False):
        event={'request_id':rid,'sequence':sequence,'previous':None,'job':{'status':'p1','metadata':'saved-'+('x'*4096)}}
        name='RESEVENT_'+digest(event);path='storage/catalog/attempts/'+rid+'/events/'+name+'.json'
        self.db.execute('INSERT INTO units VALUES(?,?,?,?)',('event',path,'{}',encoded(event) if plain else pack(event)))
        self.routes.add(rid,name,path)
        return path,event

    def test_other_history_does_not_increase_selected_replay_work(self):
        self.add('selected',0);self.add('selected',1)
        for n in range(2000):self.add('unrelated-'+str(n),0)
        queries=[];self.db.set_trace_callback(queries.append)
        events=self.routes.get('selected',[])
        self.assertEqual([e['sequence'] for _,e in events],[0,1])
        self.assertEqual(len(queries),2)
        self.assertTrue(all('unrelated-' not in q for q in queries))
        # Only addresses, never decoded bodies, survive between requests.
        self.assertTrue(all(isinstance(path,str) for refs in dict.values(self.routes) for _,path in refs))

    def test_legacy_and_encoded_units_reconstruct_the_same_events(self):
        _,first=self.add('selected',0,plain=True);_,second=self.add('selected',1)
        self.assertEqual([e for _,e in self.routes.get('selected')],[first,second])

    def test_readers_cannot_mutate_a_later_replay_through_returned_objects(self):
        _,expected=self.add('selected',0)
        self.routes.get('selected')[0][1]['job']['status']='changed'
        self.assertEqual(self.routes.get('selected')[0][1],expected)

    def test_missing_or_changed_backing_units_fail_closed(self):
        path,event=self.add('selected',0)
        for changed in (dict(event,request_id='other'),dict(event,sequence=99)):
            self.db.execute('UPDATE units SET value=? WHERE id=?',(pack(changed),path))
            with self.assertRaises(IntegrityFailure):self.routes.get('selected')
        self.db.execute('DELETE FROM units WHERE id=?',(path,))
        with self.assertRaises(IntegrityFailure):self.routes.get('selected')

    def test_corrupt_cache_encoding_is_not_replayed(self):
        path,_=self.add('selected',0)
        self.db.execute('UPDATE units SET value=? WHERE id=?',('zlib1:1:invalid:invalid',path))
        with self.assertRaises(IntegrityFailure):self.routes.get('selected')

    def test_unreadable_event_markers_and_absent_requests_preserve_semantics(self):
        self.routes.setdefault(None,[]).append('unreadable.json')
        self.assertEqual(self.routes.get(None),['unreadable.json'])
        self.assertEqual(self.routes.get('absent',[]),[])
        self.assertIsNone(self.routes.get('absent'))

    def test_metadata_discovery_limit_remains_finite_and_enforced(self):
        extractor=object.__new__(Extractor);extractor.seen={'one':None,'two':None};extractor.deadline=time.monotonic()+60
        with patch('read_model.extract.MAX_FILES',1):
            with self.assertRaises(TimeoutError):extractor.budget()


if __name__=='__main__':unittest.main()
