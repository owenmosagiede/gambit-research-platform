"""Verified metadata-only pool monitoring, with legacy heartbeat compatibility."""
from copy import deepcopy
import fcntl
import json
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from services.worker_status import observe,execution_mode,HEARTBEAT
from services.research_worker import external_health
from api.live_activity import observe as live
from api.application import ApplicationRoutes
from api.catalog_cache import CatalogCache
from api.experiment_views import ExperimentView
from runtime.research_jobs import ResearchJobs


class PoolStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name).resolve()
        ops=self.root/'storage/catalog/operations';ops.mkdir(parents=True)
        self.handle=(ops/'research-worker-service.lock').open('a+b');fcntl.flock(self.handle,fcntl.LOCK_EX);self.addCleanup(self.handle.close)
        self.heartbeat={'workspace':str(self.root),'pid':os.getpid(),'session_id':'service-session','monotonic_ns':time.monotonic_ns(),
            'health':{'healthy':True,'state':'running','worker_alive':True,'supervisor_alive':True},
            'activity':{'request_id':None,'tasks':[], 'pool':{'mode':'running','capacity':20,'staging':{
                'maximum_bytes':1200,'reserved_bytes':300,'retained_uncommitted_bytes':100,'available_bytes':800,
                'worker_write_limit_bytes':100,'minimum_worker_bytes':10,'waiting_for_staging_capacity':False}}}}
        self.write()

    def write(self):
        (self.root/HEARTBEAT).write_text(json.dumps(self.heartbeat))
    def files(self):return {p:p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
    def task(self,n,kind):
        return {'kind':kind,'task_id':'TASK_'+f'{n:064x}','worker_id':'worker-'+str(n),
                'request_id':f'{n:08x}-1111-4111-8111-111111111111' if kind=='research' else None,
                'phase':'P1' if kind=='research' else None}

    def test_twenty_assignments_prep_research_capacity_and_legacy_fields_no_scans_or_writes(self):
        self.heartbeat['activity']['tasks']=[self.task(n,'research' if n<12 else 'preparation') for n in range(20)];self.write();before=self.files()
        with patch.object(Path,'glob',side_effect=AssertionError('status scan')),patch.object(Path,'rglob',side_effect=AssertionError('status scan')):
            result=external_health(self.root);activity=live(self.root)
        self.assertEqual(result['state'],'running');self.assertTrue(result['healthy']);self.assertEqual(execution_mode(result),'worker_pool')
        self.assertEqual((result['pool']['research'],result['pool']['preparation'],result['pool']['assigned']),(12,8,20))
        self.assertEqual(len(activity['active_tasks']),20);self.assertIsNone(activity['active']);self.assertEqual(before,self.files())

    def test_paused_control_is_healthy_and_producer_only_activity_is_visible(self):
        self.heartbeat['health']['state']='paused';self.heartbeat['activity']['pool']['mode']='paused'
        self.heartbeat['activity']['tasks']=[self.task(1,'preparation')];self.write()
        result=live(self.root)
        self.assertEqual(result['worker']['state'],'paused');self.assertEqual(result['pool']['preparation'],1)
        self.assertTrue(observe(self.root)['healthy']);self.assertIsNone(result['active'])

    def test_staging_capacity_wait_and_only_safe_fields_exposed(self):
        pool=self.heartbeat['activity']['pool'];pool['staging']['waiting_for_staging_capacity']=True
        pool['secret']='never expose';pool['last_peer_denial']={'private':'never expose'}
        self.heartbeat['activity']['tasks']=[dict(self.task(1,'preparation'),descriptor={'values':'never expose'},claim_token=42)]
        self.write();result=observe(self.root)['pool'];text=json.dumps(result)
        self.assertTrue(result['staging']['waiting_for_staging_capacity']);self.assertNotIn('never expose',text);self.assertNotIn('claim_token',text)

    def test_live_other_uid_with_signal_permission_denied_remains_verified(self):
        with patch('services.worker_status.os.kill',side_effect=PermissionError('different account')):
            self.assertTrue(observe(self.root)['healthy']);self.assertEqual(observe(self.root)['pool']['capacity'],20)

    def test_stale_or_missing_existing_lock_never_claims_pool_or_creates_files(self):
        self.heartbeat['monotonic_ns']=0;self.write();self.assertEqual(observe(self.root)['state'],'stale')
        self.assertNotIn('pool',observe(self.root));self.assertEqual(execution_mode(observe(self.root)),'unknown')
        self.heartbeat['monotonic_ns']=time.monotonic_ns();self.write();self.handle.close();(self.root/'storage/catalog/operations/research-worker-service.lock').unlink();before=self.files()
        self.assertFalse(observe(self.root)['healthy']);self.assertEqual(before,self.files())

    def test_bounds_or_conflicting_worker_assignments_fail_closed_without_truncation(self):
        for tasks in ([self.task(n,'preparation') for n in range(21)],[self.task(1,'preparation')]*2):
            self.heartbeat['activity']['tasks']=tasks;self.write();self.assertNotIn('pool',observe(self.root));self.assertFalse(observe(self.root)['healthy'])

    def test_legacy_activity_and_health_remain_compatible(self):
        self.heartbeat['activity']={'request_id':None,'request_ids':[]};self.write()
        result=external_health(self.root);self.assertTrue(result['healthy']);self.assertNotIn('pool',result);self.assertEqual(execution_mode(result),'sequential')
        self.assertIsNone(live(self.root)['active'])

    @unittest.skipUnless(shutil.which('node'),'Node.js UI runtime')
    def test_existing_queue_summary_shows_pool_work_paused_and_capacity_wait_without_ids(self):
        script=r"""
const fs=require('fs'),vm=require('vm');const data=JSON.parse(fs.readFileSync(0,'utf8'));
const elements={};const get=id=>elements[id]||(elements[id]={textContent:'',setAttribute(){},addEventListener(){}});
const document={hidden:false,getElementById:get,addEventListener(){}};
const window={location:{hash:''},setTimeout(){return 1;},clearTimeout(){},addEventListener(){}};
vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8'),{document,window,AbortController,Date,
 fetch:async()=>({ok:true,json:async()=>data})});
setImmediate(()=>console.log(get('queue-status').textContent));
"""
        from datetime import datetime,timezone
        data={'schema_version':'research_metrics_v1','counting_unit':'canonical_research_jobs',
              'observed_at':datetime.now(timezone.utc).isoformat(),'queued':1,'completed_last_hour':2,'waiting_for_inputs':3,
              'worker':{'pool':{'schema_version':'worker_pool_status_v1','mode':'paused','capacity':20,'assigned':5,
                  'research':3,'preparation':2,'staging':{'waiting_for_staging_capacity':True}}}}
        result=subprocess.run([shutil.which('node'),'-e',script,str(Path(__file__).resolve().parents[1]/'ui/queue-metrics.js')],
            input=json.dumps(data),text=True,capture_output=True,check=True)
        self.assertIn('Paused. 3 research workers + 2 preparing of 20.',result.stdout)
        self.assertIn('Waiting for output capacity.',result.stdout);self.assertNotIn('TASK_',result.stdout)

    def test_queue_execution_and_fresh_metrics_status_are_not_inferred_from_web_environment(self):
        worker=observe(self.root)
        jobs=object.__new__(ResearchJobs);jobs.root=self.root
        with patch.object(jobs,'health',return_value=worker):self.assertEqual(jobs.list_jobs()['execution'],'worker_pool')
        view=object.__new__(ExperimentView);view.jobs=jobs;view.worker=worker;view.index=type('Index',(),{'base':self.root/'absent'})()
        self.assertEqual(view.list()['execution'],'worker_pool')
        counts={'schema_version':'research_metrics_v1','queued':0,'completed_last_hour':0,'waiting_for_inputs':0}
        cache=CatalogCache()
        with patch('api.research_metrics.observe_counts',return_value=counts) as read_counts:
            route=ApplicationRoutes(self.root,None,cache,'GET','/api/research-metrics');route.read()
            self.assertEqual(json.loads(route.response[1])['worker']['pool']['mode'],'running')
            self.heartbeat['health']['state']='paused';self.heartbeat['activity']['pool']['mode']='paused';self.write()
            route=ApplicationRoutes(self.root,None,cache,'GET','/api/research-metrics');route.read()
            self.assertEqual(json.loads(route.response[1])['worker']['pool']['mode'],'paused');self.assertEqual(read_counts.call_count,1)


if __name__=='__main__':unittest.main()
