"""Bounded read-only service heartbeat and pool monitoring for existing views.

This observes assigned processes and operational capacity, never scientific
completion. It opens only existing files and never constructs a scheduler/index.
"""
from copy import deepcopy
import fcntl
import os
from pathlib import Path
import re
import time

from read_model.storage import read_document

HEARTBEAT='storage/catalog/operations/worker_service.json'
STATES={'running','idle','paused','draining','recovering','starting','failed','stopped'}
STAGING=('maximum_bytes','reserved_bytes','retained_uncommitted_bytes','available_bytes',
         'worker_write_limit_bytes','minimum_worker_bytes')


class Unavailable(ValueError):
    def __init__(self,state='unavailable'):
        self.state=state;super().__init__('Verified worker status is unavailable')


def path(root,relative):
    value=root/relative
    if value.resolve()!=value.absolute() or not value.is_relative_to(root):raise Unavailable()
    return value


def _integer(value,maximum=2**53-1):
    if type(value) is not int or not 0<=value<=maximum:raise Unavailable()
    return value


def pool_status(activity):
    """Closed safe operational fields; no plans, claim tokens or credentials."""
    if not isinstance(activity,dict) or 'pool' not in activity:return None
    value=activity['pool'];tasks=activity.get('tasks')
    if not isinstance(value,dict) or value.get('mode') not in ('running','paused','draining'):raise Unavailable()
    capacity=_integer(value['capacity'],20)
    if not isinstance(tasks,list) or len(tasks)>20 or len(tasks)>capacity:raise Unavailable()
    assignments=[];workers=set();counts={'research':0,'preparation':0}
    for task in tasks:
        if not isinstance(task,dict) or task.get('kind') not in counts:raise Unavailable()
        worker=task.get('worker_id');tid=task.get('task_id');rid=task.get('request_id');phase=task.get('phase')
        if (not isinstance(worker,str) or not 1<=len(worker)<=160 or worker in workers
                or not isinstance(tid,str) or not re.fullmatch('TASK_[a-f0-9]{64}',tid)
                or phase not in (None,'P1','P2')):raise Unavailable()
        if rid is not None and (not isinstance(rid,str) or not re.fullmatch('[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',rid)):raise Unavailable()
        if task['kind']=='research' and (rid is None or phase is None):raise Unavailable()
        workers.add(worker);counts[task['kind']]+=1
        assignment={k:task.get(k) for k in ('task_id','worker_id','kind','phase','request_id')}
        if isinstance(task.get('artifact_kind'),str) and re.fullmatch('[a-z][a-z0-9_]{0,63}',task['artifact_kind']):assignment['artifact_kind']=task['artifact_kind']
        assignments.append(assignment)
    staging=value.get('staging')
    if not isinstance(staging,dict):raise Unavailable()
    clean={k:_integer(staging[k]) for k in STAGING if k in staging}
    if not {'maximum_bytes','reserved_bytes','retained_uncommitted_bytes','available_bytes'}<=clean.keys():raise Unavailable()
    if type(staging.get('waiting_for_staging_capacity',False)) is not bool:raise Unavailable()
    clean['waiting_for_staging_capacity']=staging.get('waiting_for_staging_capacity',False)
    result={'schema_version':'worker_pool_status_v1','mode':value['mode'],'capacity':capacity,
            'assigned':len(assignments),'research':counts['research'],'preparation':counts['preparation'],
            'assignments':assignments,'staging':clean,'counting_unit':'assigned_worker_processes'}
    if isinstance(value.get('task_counts'),dict):
        allowed={'ready','waiting','running','suspect','completed','failed','cancelled','paused'}
        result['task_counts']={k:_integer(v) for k,v in value['task_counts'].items() if k in allowed}
    return result


def snapshot(root, *, reader=None):
    reader=read_document if reader is None else reader
    root=Path(root).resolve();heartbeat=path(root,HEARTBEAT)
    try:
        value=reader(heartbeat,64*1024)
        age=(time.monotonic_ns()-value['monotonic_ns'])/1e9
        if value['workspace']!=str(root) or not 0<=age<=15:raise Unavailable('stale')
        if type(value['pid']) is not int or value['pid']<=0:raise Unavailable()
        try:os.kill(value['pid'],0)
        except PermissionError:pass  # Another account may observe a live worker.
        with path(root,'storage/catalog/operations/research-worker-service.lock').open('rb') as stream:
            try:fcntl.flock(stream,fcntl.LOCK_SH|fcntl.LOCK_NB)
            except BlockingIOError:pass
            else:
                fcntl.flock(stream,fcntl.LOCK_UN);raise Unavailable()
        health=value['health']
        if (not isinstance(health,dict) or health.get('state') not in STATES
                or ('healthy' in health and type(health['healthy']) is not bool)):raise Unavailable()
        pool=pool_status(value.get('activity'))
        latest=reader(heartbeat,64*1024)
        if any(latest.get(k)!=value.get(k) for k in ('workspace','pid','session_id','health','activity')):raise Unavailable()
        return value,round(age,2),pool
    except Unavailable:raise
    except (OSError,ValueError,KeyError,TypeError) as exc:raise Unavailable() from exc


def observe(root):
    unknown={'healthy':False,'state':'unavailable','worker_alive':False,'supervisor_alive':False,'execution_process':'separate'}
    try:
        value,age,pool=snapshot(root)
        health=deepcopy(value['health'])
        health.update(execution_process='separate',pid=value['pid'],session_id=value['session_id'],heartbeat_age_seconds=age)
        if pool is not None:health['pool']=pool
        return health
    except Unavailable as exc:return dict(unknown,state=exc.state)


def execution_mode(health):
    if isinstance(health.get('pool'),dict):return 'worker_pool'
    return 'unknown' if health.get('state') in ('unavailable','unknown','stale','not_live_checked') else 'sequential'
