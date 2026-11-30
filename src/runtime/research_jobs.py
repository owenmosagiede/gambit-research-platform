"""Durable local Submit worker. No computation occurs without a recorded request.

Immutable submissions/events and scientific records are authority. Job JSON files
are replaceable projections; OS locks prevent competing local writers/workers.
"""
from pathlib import Path
from copy import deepcopy
from datetime import datetime,timezone
import hashlib, json, threading, uuid, logging, time
from research.contracts import (normalize_submission,request_id,canonical,digest,ref,
    profile_blockers,load_profile,ResearchError,ResearchConflict,ResearchBlocked,HORIZONS,DISCOVERY_DIRECTION)
from research.schedule import period_for
from research.store import ResearchStore,inside,install_bytes,read_json,lock
from research.performance import measure, counter, profiling
from runtime.event_history import EventHistory

ACTIVE={'queued','resolving','preparing','p1','p2','waiting_for_inputs'}
RUNNABLE=ACTIVE-{'waiting_for_inputs'}
TERMINAL={'blocked','failed','cancelled','succeeded'}
SHARED_IDLE_RECHECK_SECONDS=30
class Cancelled(Exception):pass
class PhaseDependencies(Exception):
    """A pool phase yields before source/kernel work; the coordinator owns waiting."""
    def __init__(self, requirements):
        self.requirements=list(requirements)
        super().__init__('Request phase requires separately claimed preparation tasks')
class WaitingForInputs(Exception):
    """A durable external preparation request, never a scientific outcome."""
    def __init__(self, receipt):
        self.receipt=receipt
        super().__init__('Required shared inputs are being prepared outside the research worker')

def now():return datetime.now(timezone.utc).isoformat(timespec='microseconds')

def implementation():
    base=Path(__file__).resolve().parents[1]
    files={}
    # Pin input preparation and source contracts as well as numerical kernels.
    # A code-only adapter change must never reuse a result from different code.
    for folder in ('research','runtime','data','contracts'):
        for p in sorted((base/folder).rglob('*.py')):
            files[p.relative_to(base).as_posix()]=hashlib.sha256(p.read_bytes()).hexdigest()
    # Pool phase, preparation and publication adapters are execution authority.
    # Service health/status and other serving code remain operational only.
    for p in sorted((base/'services').glob('worker_pool*.py')):
        files[p.relative_to(base).as_posix()]=hashlib.sha256(p.read_bytes()).hexdigest()
    return {'profile':'research_execution_0.8','files':files,'numeric_environment':{'python':__import__('sys').version},'fingerprint':digest(files)}

class ResearchJobs:
    def __init__(self,root,*,adapter=None,kernels=None,start_worker=False):
        self.root=Path(root).resolve();self.store=ResearchStore(root)
        self.event_history = EventHistory(self.root / 'storage/catalog/attempts')
        self.adapter=adapter;self.kernels=kernels;self.stop_event=threading.Event();self.wake=threading.Event();self.thread=None
        self.supervisor=None;self.health_lock=threading.RLock()
        self.worker_state='stopped';self.worker_error=None;self.restarts=0
        self.session_id=str(uuid.uuid4());self.diagnostic_sequence=0;self.last_diagnostic=None
        self._shared_waiting_initialized=False
        self._shared_idle_snapshot=None;self._shared_idle_checked=0
        self._execution_snapshot=threading.local()
        self._intake_routing=None
        if start_worker:self.start()
    RESTART_DELAYS=(1,2,4)

    def _diagnostic(self,code,**context):
        """Operational evidence only; never a scientific result or disposition."""
        self.diagnostic_sequence+=1
        event={'code':code,'at':now(),'session_id':self.session_id,
               'sequence':self.diagnostic_sequence,**context}
        self.last_diagnostic=event
        path=inside(self.root,'storage/catalog/operations/worker_events/'+self.session_id+
                    '/'+str(self.diagnostic_sequence)+'.json')
        try:install_bytes(path,canonical(event)+b'\n')
        except Exception as exc:
            self.last_diagnostic=dict(event,diagnostic_write_error=type(exc).__name__)
            logging.getLogger(__name__).exception('Could not persist worker diagnostic')

    def _worker_entry(self):
        try:
            self._loop()
            if not self.stop_event.is_set():raise RuntimeError('Worker returned unexpectedly')
        except BaseException as exc:
            with self.health_lock:
                self.worker_error={'type':type(exc).__name__,'message':str(exc)[:600]}
                self.worker_state='recovering'

    def _launch_worker(self):
        with self.health_lock:
            self.worker_state='starting';self.worker_error=None
            self.thread=threading.Thread(target=self._worker_entry,daemon=True,name='research-worker')
            self.thread.start()

    def start(self):
        with self.health_lock:
            if self.thread is not None:return # one bounded restart budget per process instance
            self._launch_worker()
            self.supervisor=threading.Thread(target=self._supervise,daemon=True,name='research-supervisor')
            self.supervisor.start()

    def _supervise(self):
        try:
            while not self.stop_event.is_set():
                self.thread.join(timeout=.1)
                if self.thread.is_alive():continue
                if self.stop_event.is_set():break
                self._diagnostic('WORKER_TERMINATED',error=self.worker_error)
                if self.restarts>=len(self.RESTART_DELAYS):
                    with self.health_lock:self.worker_state='failed'
                    self._diagnostic('WORKER_RETRIES_EXHAUSTED',restarts=self.restarts)
                    return
                delay=self.RESTART_DELAYS[self.restarts];self.restarts+=1
                with self.health_lock:self.worker_state='recovering'
                self._diagnostic('WORKER_RESTART_SCHEDULED',attempt=self.restarts,delay_seconds=delay)
                if self.stop_event.wait(delay):break
                self._launch_worker()
        except BaseException as exc:
            with self.health_lock:
                self.worker_state='failed'
                self.worker_error={'type':type(exc).__name__,'message':str(exc)[:600]}
            self._diagnostic('SUPERVISOR_FAILED',error=self.worker_error)

    def health(self):
        with self.health_lock:
            alive=bool(self.thread and self.thread.is_alive())
            watched=bool(self.supervisor and self.supervisor.is_alive())
            healthy=alive and watched and not self.stop_event.is_set() and self.worker_state in ('idle','running')
            state=self.worker_state
            if not healthy and state in ('idle','running'):state='failed'
            return {'healthy':healthy,'state':state,'worker_alive':alive,'supervisor_alive':watched,
                    'restart_count':self.restarts,'restart_limit':len(self.RESTART_DELAYS),
                    'last_error':deepcopy(self.worker_error),'last_diagnostic':deepcopy(self.last_diagnostic)}

    def operational_status(self):
        directory=inside(self.root,'storage/catalog/operations/submission_incidents')
        incidents=[read_json(p) for p in sorted(directory.glob('*.json'))] if directory.exists() else []
        return {'worker':self.health(),'submission_incidents':incidents}

    def close(self):
        self.stop_event.set();self.wake.set()
        if self.supervisor:self.supervisor.join(timeout=2)
        if self.thread:self.thread.join(timeout=2)
        with self.health_lock:self.worker_state='stopped'

    def _incident_path(self,path):
        relative=path.relative_to(self.root).as_posix()
        return inside(self.root,'storage/catalog/operations/submission_incidents/'+digest(relative)+'.json')

    def _incident(self,path,exc):
        """Quarantine by location, retain original bytes and publish once under writer lock."""
        destination=self._incident_path(path)
        if destination.exists():return read_json(destination)
        relative=path.relative_to(self.root).as_posix();rid=None
        try:rid=request_id(path.stem)
        except ResearchError:pass
        raw=None;read_error=None
        try:raw=path.read_bytes()
        except OSError as error:read_error=type(error).__name__
        envelope_id=None
        if raw is not None:
            try:envelope_id=request_id(json.loads(raw).get('request_id'))
            except (ValueError,TypeError,AttributeError,ResearchError):pass
        sha=hashlib.sha256(raw).hexdigest() if raw is not None else None
        evidence=None
        if raw is not None:
            evidence='storage/catalog/operations/submission_evidence/'+sha+'.bin'
            install_bytes(inside(self.root,evidence),raw)
        record={'id':'OPINCIDENT_'+digest(relative),'kind':'submission_integrity_failure',
                'code':'SUBMISSION_INTEGRITY_FAILURE','request_id':rid,'envelope_request_id':envelope_id,
                'storage_path':relative,'evidence_path':evidence,'evidence_sha256':sha,
                'read_error':read_error,'error_type':type(exc).__name__,'diagnostic':str(exc)[:600],
                'message':'Submission evidence could not be verified. It is quarantined; no further research will run for this request.',
                'created_at':now(),'resumable':False}
        install_bytes(destination,canonical(record)+b'\n')
        return record

    def _incident_job(self,record):
        return {'request_id':record['request_id'],'status':'failed','stage':'operational integrity failure',
                'message':record['message'],'operational_failure':True,'resumable':False,
                'incident':record,'blockers':[{'code':record['code'],'message':record['message']+' Incident '+record['id']}],
                'mode':None,'progress':{'completed':0,'total':0},'horizons':[],'results':[],
                'created_at':record['created_at'],'updated_at':record['created_at']}

    def _submission_path(self,rid):return inside(self.root,'storage/catalog/submissions/'+request_id(rid)+'.json')
    def _job_path(self,rid):return inside(self.root,'storage/catalog/operations/jobs/'+request_id(rid)+'.json')
    def _submission(self,rid):
        record=read_json(self._submission_path(rid))
        if type(record) is not dict or record.get('schema_version')!='0.8.0':raise ResearchError('Invalid submission envelope')
        required={'request_id','intent','intent_fingerprint','research_spec','implementation','created_at','record_sha256'}
        if not required.issubset(record):raise ResearchError('Incomplete submission envelope')
        if type(record['intent']) is not dict or type(record['implementation']) is not dict or not isinstance(record['created_at'],str):raise ResearchError('Invalid submission envelope fields')
        normalize_submission(dict(record['intent'],request_id=rid))
        impl=record['implementation']
        if not {'profile','files','numeric_environment','fingerprint'}.issubset(impl) or type(impl['files']) is not dict or impl['fingerprint']!=digest(impl['files']):raise ResearchError('Invalid frozen implementation')
        try:datetime.fromisoformat(record['created_at'])
        except ValueError:raise ResearchError('Invalid submission creation time')
        if record['research_spec'] is not None and type(record['research_spec']) is not dict:raise ResearchError('Invalid frozen Research Spec')
        if record['request_id']!=rid or record['intent_fingerprint']!=digest(record['intent']):raise ResearchError('Submission integrity conflict')
        if record['record_sha256']!=digest({k:v for k,v in record.items() if k!='record_sha256'}):raise ResearchError('Submission checksum conflict')
        return record
    def _event_snapshot(self):
        """Read history once for a multi-job view; each chain is still verified."""
        from data.verified_inputs import probe
        groups={}
        directory=inside(self.root,'storage/catalog/attempts')
        # Witness every listing level, including an absent events directory.
        # A newly appended event/attempt invalidates execution-local reuse.
        probe(directory)
        for attempt in directory.iterdir() if directory.exists() else ():
            if attempt.is_dir():
                probe(attempt); probe(attempt/'events')
        for p in directory.glob('*/events/RESEVENT_*.json'):
            try:
                event=read_json(p)
                rid=event.get('request_id')
                request_id(rid)
            except (ValueError, TypeError, AttributeError, OSError) as exc:
                # Preserve fail-closed history verification, but let callers
                # quarantine submissions rather than crashing the worker loop.
                groups.setdefault(None,[]).append(p.name + ': ' + str(exc)[:200])
                continue
            groups.setdefault(rid,[]).append((p.stem,event))
        return groups
    def _events(self,rid,snapshot=None):
        with measure('events.replay'):
            if snapshot is None:
                from data.catalog_reads import catalog_read_active
                from data.verified_inputs import dependency_capture, record_memo
                if catalog_read_active() or dependency_capture() is not None:
                    return record_memo(self.root,'event_history',{'request_id':rid},
                                       lambda:self._events_read(rid))
                snapshot = self.event_history.snapshot(rid)
            return self._events_read(rid,snapshot)
    def _events_read(self,rid,snapshot=None):
        snapshot=self._event_snapshot() if snapshot is None else snapshot
        if snapshot.get(None):raise ResearchError('Unreadable execution event: ' + snapshot[None][0])
        entries=snapshot.get(rid,[])
        events=[]
        for name,event in entries:
            if name!='RESEVENT_'+digest(event):raise ResearchError('Execution event checksum mismatch')
            events.append(event)
        events.sort(key=lambda e:e['sequence'])
        previous=None
        for i,e in enumerate(events):
            if e['sequence']!=i or e['previous']!=previous:raise ResearchError('Execution event chain conflict')
            previous=digest(e)
        return events
    def _read_job(self,rid,snapshot=None):
        self._submission(rid)
        # Verify the projection's last event cheaply; recover/reconcile from the
        # append-only chain after a missing/partial projection or interrupted update.
        events=self._events(rid,snapshot)
        if not events:return None
        expected=dict(events[-1]['job'],sequence=events[-1]['sequence'],event_sha256=digest(events[-1]))
        return expected
    def get(self,rid, *, _snapshot=None):
        from data.fx_currency_migration import check_intake
        path=self._submission_path(rid)
        with lock(self.root,'research-writer'):
            check_intake(self.root)
            from runtime.experiment_identity import IdentityIndex
            index=IdentityIndex(self)
            journal=index.journal(rid)
            if journal:
                try:return self._received(journal,index)
                except Exception as exc:
                    canonical_path=self._submission_path(journal['canonical_request_id'])
                    return self._incident_job(self._incident(canonical_path,exc))
            incident=self._incident_path(path)
            if incident.exists():return self._incident_job(read_json(incident))
            try:job=self._read_job(rid,_snapshot)
            except Exception as exc:
                if not path.exists() and not self._job_path(rid).exists():raise
                return self._incident_job(self._incident(path,exc))
        if job is None:raise ResearchError('Submission has no recorded event')
        value=self.public(job);value['runtime']=self.health()
        return value
    @staticmethod
    def queue_key(job):
        # Continue interrupted execution before starting waiting work. Old records
        # have no queued_at; their immutable creation time remains the fallback.
        return (0 if job['status'] in ACTIVE-{'queued'} else 1,
                job.get('queued_at',job['created_at']),job['request_id'])

    def list_jobs(self):
        """Verified metadata only; never resolve prices or prepare research."""
        directory=inside(self.root,'storage/catalog/submissions')
        paths={p.name:p for p in directory.glob('*.json')}
        for p in inside(self.root,'storage/catalog/operations/jobs').glob('*.json'):
            paths.setdefault(p.name,directory/p.name)
        items=[];issues=[]
        for path in sorted(paths.values()):
            try:
                rid=request_id(path.stem);job=self.get(rid)
                intent=None
                if not job.get('operational_failure'):
                    intent=deepcopy(self._submission(rid)['intent'])
                items.append({'job':job,'intent':intent})
            except Exception:
                # Never hide an unreadable record or turn it into a success.
                issues.append({'request_id':path.stem,'message':'Queue record could not be verified.'})
        items.sort(key=lambda item:(0 if item['job']['status'] in ACTIVE else 1,
                   self.queue_key(item['job'])))
        waiting=0
        for item in items:
            if item['job']['status']=='queued':waiting+=1;item['queue_position']=waiting
            else:item['queue_position']=None
        from services.worker_status import execution_mode
        worker=self.health()
        return {'items':items,'issues':issues,'worker':worker,
                'execution':execution_mode(worker),'ordering':'queued_at_then_request_id'}

    def public(self,job):
        value={k:deepcopy(v) for k,v in job.items() if k not in ('event_sha256','cancel_requested')}
        # Compatibility is presentation metadata, never a rewrite of frozen history.
        if job['status'] in ('blocked','failed','cancelled'):
            reason=({'code':'REQUEST_SUPERSEDED','message':'This request was replaced by its linked successor.'}
                    if job.get('superseded_by') else self._resume_blocker(job['request_id']))
            value['resumable']=reason is None
            if reason:value['resume_blocker']=reason
        return value
    def _resume_blocker(self,rid):
        from runtime.execution_compatibility import authorize_execution
        try:
            authorize_execution(self.root,self._submission(rid),implementation())
        except (ResearchError, OSError, KeyError, TypeError):
            return {'code':'IMPLEMENTATION_CHANGED','message':
                'This submission uses an older code version and cannot resume. Recovery needs a compatible execution release. Reconcile the release before retrying; the original record is preserved.'}
        return None
    def _save(self,job,*,verified_tail=None):
        rid=job['request_id']
        if verified_tail is None:
            events=self._events(rid);sequence=len(events)
            previous=digest(events[-1]) if events else None
        else:
            sequence, previous = verified_tail[0] + 1, verified_tail[1]
        body={k:v for k,v in job.items() if k not in ('sequence','event_sha256')};body['updated_at']=now()
        event={'schema_version':'0.8.0','request_id':rid,'sequence':sequence,
               'previous':previous,'job':body}
        install_bytes(inside(self.root,'storage/catalog/attempts/'+body['attempt_id']+'/events/RESEVENT_'+digest(event)+'.json'),canonical(event)+b'\n')
        projection=dict(body,sequence=sequence,event_sha256=digest(event))
        install_bytes(self._job_path(rid),canonical(projection)+b'\n',mutable=True)
        return projection
    def _update(self,rid,**changes):
        with lock(self.root,'research-writer'):
            job=self._read_job(rid)
            if job is None:raise ResearchError('Unknown execution')
            job.update(changes)
            return self._append(job)

    def _append(self, job):
        # The caller has just verified this tail under the same writer lock.
        return self._save(job, verified_tail=(job['sequence'], job['event_sha256']))
    def _ensure_recorded(self, original):
        """Complete an interrupted publication without resolving new inputs."""
        rid=original['request_id']
        install_bytes(self._submission_path(rid),canonical(original)+b'\n')
        job=self._read_job(rid)
        if job is not None:return job
        horizons=original.get('frozen_plan',{}).get('horizons',HORIZONS)
        if original.get('p2_followup'):
            horizons = [h for h in horizons if str(h) in original['p2_followup']['skipped']]
        job={'request_id':rid,'attempt_id':str(uuid.uuid4()),'status':'queued','stage':'recorded',
            'message':'Request recorded. Waiting for the research worker.', 'blockers':[],
            'progress':{'completed':0,'total':len(horizons)},
            'horizons':[{'horizon':h,'p1_status':'pending','p2_status':'pending'} for h in horizons],
            'results':[],'mode':None,'created_at':original['created_at'],
            'queued_at':original['created_at'],'cancel_requested':False}
        from data.shared_inputs import configured
        if configured(self.root):
            # Publish the nonrunnable state before _received can wake the
            # executor. The coordinator makes the preparation request outside
            # research-writer; acceptance never runs a builder or reads labels.
            job.update(status='waiting_for_inputs',stage='checking_input_readiness',
                message='Accepted. Checking whether shared research inputs are ready.',
                shared_inputs_wait={'phase':'P2' if original.get('p2_followup') else 'P1',
                    'horizons':list(horizons),'receipt':None})
        job=self._save(job, verified_tail=(-1, None))
        if job['status']=='waiting_for_inputs':self._remember_input_wait(job)
        return job

    def _received(self, journal, index):
        rid=journal['canonical_request_id']
        if not self._submission_path(rid).exists():
            authority=index.journal(rid)
            if not authority or not authority.get('submission'):
                raise ResearchConflict('Canonical experiment is missing; reconciliation required')
            original=authority['submission']
        else:original=self._submission(rid)
        if original['intent']!=journal['intent']:
            raise ResearchConflict('Receipt and experiment differ; reconciliation required')
        if index.entry(original)['scientific_identity']!=journal['scientific_identity']:
            raise ResearchConflict('Receipt scientific identity differs; reconciliation required')
        incident=self._incident_path(self._submission_path(rid))
        if incident.exists():return self._incident_job(read_json(incident))
        job=self._ensure_recorded(original)
        value=self.public(job)
        value['submission_receipt']=index.receipt(journal)
        value['intake_action']=('view_results' if job['status']=='succeeded' else
            'view_existing' if job['status'] in ACTIVE else 'recover_existing')
        self.wake.set()
        return value

    def submit(self,value,*,momentum_parent=None,p2_followup=None):
        from data.fx_currency_migration import check_intake
        from runtime.experiment_identity import IdentityIndex
        check_intake(self.root)
        request=normalize_submission(value)
        rid=request.pop('request_id')
        if (self.adapter is not None or momentum_parent is not None
                or self._submission_path(rid).exists() or IdentityIndex(self).journal_path(rid).exists()):
            return self._accept_submission(value,momentum_parent=momentum_parent,p2_followup=p2_followup)
        from runtime.intake_routing import IntakeRouting
        with self.health_lock:
            if self._intake_routing is None:
                self._intake_routing=IntakeRouting(self.root)
            routing=self._intake_routing
        with routing.prepare(self,request,implementation()) as (packet,read_set,error):
            return self._accept_submission(value,momentum_parent=momentum_parent,p2_followup=p2_followup,
                prefrozen=packet,metadata_read_set=read_set,preparation_error=error)

    def _accept_submission(self,value,*,momentum_parent=None,p2_followup=None,
                           prefrozen=None,metadata_read_set=None,preparation_error=None):
        from data.fx_currency_migration import check_intake
        check_intake(self.root)
        from runtime.experiment_identity import IdentityIndex, freeze, scientific_key, save, release_reviews
        request=normalize_submission(value);rid=request.pop('request_id');intent=request
        if momentum_parent is not None and intent['expected_direction'] != DISCOVERY_DIRECTION:
            raise ResearchError('Reusing source bindings requires the P1-selected direction policy')
        if p2_followup is not None and momentum_parent is None:
            raise ResearchError('P2 follow-up requires its original request')
        index=IdentityIndex(self)
        path=self._submission_path(rid)
        with lock(self.root,'research-writer'), measure('intake.writer_held'):
            check_intake(self.root)
            journal=index.journal(rid)
            if journal:
                if journal['intent']!=intent:raise ResearchConflict('This request ID already has different inputs')
                return self._received(journal,index),False
            incident=self._incident_path(path)
            if incident.exists():return self._incident_job(read_json(incident)),False
            if path.exists():
                try:original=self._submission(rid)
                except Exception as exc:return self._incident_job(self._incident(path,exc)),False
                if original['intent']!=intent:raise ResearchConflict('This request ID already has different inputs')
                if index.entry(original)['scientific_identity'] is None:
                    raise ResearchConflict('Historical inputs were not frozen; reconciliation required')
                # Existing UUID retries retain their frozen legacy authority.
                return self.public(self._ensure_recorded(original)),False
            try:
                if preparation_error is not None:
                    raise preparation_error
                if prefrozen is not None:
                    from runtime.intake_routing import recheck
                    recheck(metadata_read_set)
                    packet=prefrozen
                elif momentum_parent is not None:
                    impl = implementation()
                    from research.direction import continuation_packet
                    packet=continuation_packet(self,rid,intent,impl,momentum_parent,p2_followup)
                else:
                    packet=freeze(self,intent,implementation())
            except ResearchBlocked:raise
            except (ValueError,KeyError,TypeError,OSError) as exc:
                raise ResearchBlocked(getattr(exc,'blockers',[{'code':'INPUT_METADATA_BLOCKED','message':str(exc)}])) from exc
            from runtime.execution_compatibility import authorize_intake
            execution_approval=authorize_intake(self.root,rid,packet)
            if execution_approval:packet['execution_compatibility']=ref(execution_approval)
            state=index.load()
            matches,ambiguous=index.matches(packet,state,request_id=rid)
            if ambiguous:raise ResearchConflict('History or release compatibility requires reconciliation: '+', '.join(ambiguous))
            canonical_id=matches[0][0] if matches else rid
            if execution_approval:
                from runtime.execution_compatibility import row_for, validate_cohort_envelope
                approved_row=row_for(execution_approval,rid)
                if canonical_id!=approved_row['canonical_request_id']:
                    raise ResearchConflict('Approved canonical program request differs')
                if matches:
                    accepted=(self._submission(canonical_id) if self._submission_path(canonical_id).exists()
                              else index.journal(canonical_id)['submission'])
                    validate_cohort_envelope(execution_approval,rid,accepted)
                elif approved_row['submission_sha256'] is not None:
                    raise ResearchConflict('Approved historical program envelope is missing')
            original=None
            if not matches:
                original=dict(packet,schema_version='0.8.0',request_id=rid,
                    intent_fingerprint=digest(intent),created_at=now())
                original['record_sha256']=digest(original)
            journal={'schema':'experiment_intake_v1','request_id':rid,'canonical_request_id':canonical_id,
                'intent':intent,'scientific_identity':scientific_key(packet),'submission':original,
                'requested_implementation':packet['implementation'],'release_reviews':release_reviews(),'created_at':now()}
            if execution_approval:journal['execution_compatibility']=ref(execution_approval)
            # Durable reservation first. A crash at any following boundary can be
            # completed using this journal, with no re-resolution or replacement.
            index.invalidate()
            journal=save(index.journal_path(rid),journal)
            value=self._received(journal,index)
            if original:state['entries'][rid]=index.entry(original)
            index.publish(state)
            if original:value['intake_action']='created'
        return value,original is not None
    def cancel(self,rid):
        from data.fx_currency_migration import check_intake
        with lock(self.root,'research-writer'):
            check_intake(self.root)
            request_id(rid)
            incident=self._incident_path(self._submission_path(rid))
            if incident.exists():raise ResearchConflict('Quarantined submissions cannot be resumed or changed')
            job=self._read_job(rid)
            if job['status'] in ACTIVE:
                job['cancel_requested']=True;job['message']='Cancellation requested; committed scientific evidence will be retained.'
                if job['status'] in ('queued','waiting_for_inputs'):job.update(status='cancelled',stage='cancelled')
                job=self._append(job)
        return self.public(job)
    def resume(self,rid):
        from data.fx_currency_migration import check_intake
        with lock(self.root,'research-writer'):
            check_intake(self.root)
            request_id(rid)
            incident=self._incident_path(self._submission_path(rid))
            if incident.exists():raise ResearchConflict('Quarantined submissions cannot be resumed or changed')
            job=self._read_job(rid)
            if job.get('superseded_by'):
                raise ResearchConflict('This request has already been replaced by ' + job['superseded_by'])
            if job['status'] not in ('blocked','failed','cancelled'):raise ResearchConflict('Only blocked, failed or cancelled work can resume')
            reason=self._resume_blocker(rid)
            if reason:raise ResearchConflict(reason['message'])
            job.update(attempt_id=str(uuid.uuid4()),status='queued',stage='recorded',queued_at=now(),cancel_requested=False,blockers=[],message='Resume recorded with the original frozen inputs and Research Spec.')
            job=self._append(job)
        self.wake.set();return self.public(job)
    def _cancelled(self,rid):
        with lock(self.root,'research-writer'):job=self._read_job(rid)
        return self.stop_event.is_set() or job['cancel_requested']
    def _check(self,rid):
        if self._cancelled(rid):raise Cancelled()
    def _pending(self):
        self._poll_shared_inputs()
        from data.shared_inputs import configured
        shared=configured(self.root)
        census=self._idle_input_inventory() if shared else None
        if (shared and census==self._shared_idle_snapshot
                and time.monotonic()-self._shared_idle_checked<SHARED_IDLE_RECHECK_SECONDS):
            return []
        from runtime.experiment_identity import IdentityIndex
        from data.fx_currency_migration import MARKER
        with lock(self.root,'research-writer'):
            if inside(self.root,MARKER).exists():return []
            index=IdentityIndex(self);state=index.load()
            if not state['issues']:
                for rid in state.get('pending',[]):
                    self._received(index.journal(rid),index)
                if state.get('pending'):
                    state['pending']=[];index.publish(state)
        directory=inside(self.root,'storage/catalog/submissions')
        paths={p.name:p for p in directory.glob('*.json')}
        # Missing accepted envelopes remain discoverable through their job projections.
        for p in inside(self.root,'storage/catalog/operations/jobs').glob('*.json'):
            paths.setdefault(p.name,directory/p.name)
        found=[]
        with lock(self.root,'research-writer'):
            snapshot=self._event_snapshot()
            for p in sorted(paths.values()):
                if self._incident_path(p).exists():continue
                try:
                    request_id(p.stem)
                    job=self._read_job(p.stem,snapshot)
                    original=self._submission(p.stem) if job is None else None
                except Exception as exc:
                    self._incident(p,exc);continue
                if job is None and not original.get('frozen_plan'):
                    self._incident(p,ResearchConflict('Historical inputs were not frozen; reconciliation required'))
                    continue
                if job is None:
                    # Recover after releasing the writer lock, through normal Submit.
                    found.append({'request_id':p.stem,'original':original})
                elif job['status'] in RUNNABLE:found.append(job)
        for i,job in enumerate(found):
            if 'original' in job:
                self.submit(dict(job['original']['intent'],request_id=job['request_id']))
                found[i]=self._read_job(job['request_id'])
        result=[job['request_id'] for job in sorted(found,key=self.queue_key)]
        if shared and not result and census==self._idle_input_inventory():
            # Cache only an empty runnable set, never a pending job or scientific
            # outcome. Atomic intake/state publication changes a directory
            # generation and forces the full reader before execution. An idle
            # full pass repeats within 30 seconds even without such a change.
            self._shared_idle_snapshot=census;self._shared_idle_checked=time.monotonic()
        else:self._shared_idle_snapshot=None
        return result

    def _idle_input_inventory(self):
        values=[]
        for relative in ('storage/catalog/submissions','storage/catalog/operations/jobs',
                         'storage/catalog/operations/experiment_intake/requests'):
            path=inside(self.root,relative)
            try:
                value=path.stat()
                values.append((value.st_dev,value.st_ino,value.st_mtime_ns,value.st_ctime_ns))
            except FileNotFoundError:values.append(None)
        return tuple(values)

    def _input_wait_path(self,rid):
        return inside(self.root,'storage/catalog/operations/shared_input_waits/'+request_id(rid)+'.json')

    def _remember_input_wait(self,job):
        marker={'request_id':job['request_id'],'attempt_id':job['attempt_id']}
        install_bytes(self._input_wait_path(job['request_id']),canonical(marker)+b'\n',mutable=True)

    def _wait_for_inputs(self,rid,receipt):
        # The scientific records and the frozen submission remain untouched.
        job=self._update(rid,status='waiting_for_inputs',stage='waiting_for_inputs',
            message='Waiting for shared inputs to be prepared. The research worker is available for other jobs.',
            blockers=[],shared_inputs_wait={'receipt':deepcopy(receipt)})
        self._remember_input_wait(job)

    def _require_shared_inputs(self,rid,plan,phase,horizons,admission=None):
        from data.shared_inputs import configured
        if not configured(self.root):return
        from runtime import input_preparation
        receipt=input_preparation.request(self.root,plan,implementation(),phase=phase,
            horizons=list(horizons),admission=admission,request_id=rid)
        state=input_preparation.status(self.root,receipt)
        if state['state']=='ready':
            with lock(self.root,'research-writer'):
                job=self._read_job(rid)
                if self._bind_input_receipt(job,receipt,state):self._append(job)
            return
        if state['state']=='pending':raise WaitingForInputs(receipt)
        raise ResearchBlocked(state.get('blockers') or [{'code':'SHARED_INPUT_PREPARATION_FAILED',
            'message':'Shared input preparation needs inspection; research has not used the unavailable inputs.'}])

    @staticmethod
    def _bind_input_receipt(job,receipt,state):
        """Operational provenance only; never changes a sample or Target ID."""
        summary={'id':receipt['id'],'phase':receipt['phase'],
            'task_keys':[task['id'] for task in receipt.get('tasks',[])]}
        if state.get('artifacts') is not None:summary['artifacts']=deepcopy(state['artifacts'])
        key=receipt['id']+':'+receipt['phase']
        previous=job.get('shared_input_receipts',{}).get(key)
        if previous is not None:
            if previous!=summary:raise ResearchConflict('Ready shared-input receipt changed')
            return False
        job.setdefault('shared_input_receipts',{})[key]=summary
        return True

    def _poll_shared_inputs(self):
        """Only the coordinator requeues the same request after external READY.

        The locator files are disposable. A restart discovers them once from job
        projections, then every state change is checked against the authoritative
        event chain before publication. Preparation never writes research jobs.
        """
        from data.shared_inputs import configured
        if not configured(self.root):return
        from runtime import input_preparation
        if not self._shared_waiting_initialized:
            for path in inside(self.root,'storage/catalog/operations/jobs').glob('*.json'):
                try:
                    job=read_json(path)
                    if job.get('status')=='waiting_for_inputs':self._remember_input_wait(job)
                except (OSError,ValueError,KeyError,TypeError):continue
            self._shared_waiting_initialized=True
        changes=[]
        for path in inside(self.root,'storage/catalog/operations/shared_input_waits').glob('*.json'):
            try:
                rid=request_id(path.stem)
                # Pending inspection verifies only this job's committed head.
                # It cannot execute or publish research. A fresh full event
                # snapshot below authorizes all actual state publications.
                original,job=input_preparation._job_evidence(self.root,rid)
                if job['status']!='waiting_for_inputs':
                    path.unlink(missing_ok=True);continue
                waiting=deepcopy(job['shared_inputs_wait'])
                attempt=job['attempt_id']
                # Dependency checks and the preparer's status read do not hold
                # the shared research publication lock.
                receipt=waiting.get('receipt')
                if receipt is None:
                    reason=self._resume_blocker(rid)
                    if reason:
                        state={'state':'invalid','blockers':[reason]}
                    else:
                        try:
                            receipt=input_preparation.request(self.root,original['frozen_plan'],
                                implementation(),phase=waiting['phase'],
                                horizons=waiting['horizons'],request_id=rid)
                            state=input_preparation.status(self.root,receipt)
                        except (ResearchError,OSError,KeyError,TypeError) as error:
                            state={'state':'invalid','blockers':getattr(error,'blockers',None) or [
                                {'code':'SHARED_INPUT_REQUEST_FAILED','message':str(error)[:600]}]}
                else:state=input_preparation.status(self.root,receipt)
                if state['state']=='pending':
                    if waiting.get('receipt') is not None:continue
                changes.append((path,rid,attempt,waiting,receipt,state,original['record_sha256']))
            except (OSError,ValueError,KeyError,TypeError) as exc:
                # The regular queue/history reader retains integrity reporting;
                # an unreadable preparation receipt cannot become READY.
                self._diagnostic('SHARED_INPUT_STATUS_UNAVAILABLE',request_id=path.stem,
                    error_type=type(exc).__name__)
        if not changes:return
        with lock(self.root,'research-writer'):
            snapshot=self._event_snapshot()
            for path,rid,attempt,waiting,receipt,state,source_sha in changes:
                try:
                    job=self._read_job(rid,snapshot)
                    if (job['status']!='waiting_for_inputs' or job['attempt_id']!=attempt
                            or job.get('shared_inputs_wait')!=waiting
                            or self._submission(rid)['record_sha256']!=source_sha):continue
                    if job['cancel_requested']:
                        job.update(status='cancelled',stage='cancelled')
                    elif state['state']=='pending':
                        job['shared_inputs_wait']=dict(waiting,receipt=receipt)
                    elif state['state']=='ready':
                        job.update(status='queued',stage='inputs_ready',queued_at=now(),blockers=[],
                            message='Shared inputs are ready. Continuing the same frozen research job.')
                        job['shared_inputs_ready']=receipt
                        self._bind_input_receipt(job,receipt,state)
                        job.pop('shared_inputs_wait',None)
                    else:
                        job.update(status='blocked',stage='blocked',
                            message='Shared input preparation needs inspection. Committed research is preserved.',
                            blockers=state.get('blockers') or [{'code':'SHARED_INPUT_PREPARATION_FAILED',
                                'message':'Required shared inputs could not be prepared.'}])
                    self._append(job)
                    if state['state']!='pending' or job['status']!='waiting_for_inputs':path.unlink(missing_ok=True)
                except (OSError,ValueError,KeyError,TypeError) as exc:
                    self._diagnostic('SHARED_INPUT_STATUS_UNAVAILABLE',request_id=rid,
                        error_type=type(exc).__name__)

    def _saved_phase_result(self,rid,relationship,phase):
        """Resolve this job's committed phase without loading the sample again."""
        if phase not in ('P1','P2'):raise ResearchError('Unknown saved research phase')
        snapshot=getattr(self._execution_snapshot,'value',None)
        if snapshot and snapshot['request_id']==rid:
            bindings=snapshot['results']
        else:
            bindings=self._read_job(rid).get('results',[])
        submission=self._submission(rid);plan=submission['frozen_plan']
        matches=[]
        for binding in bindings:
            link=self.store.resolve('link',binding)
            body=link['body']
            if body['relationship']!=ref(relationship):continue
            trials=[self.store.resolve('trial',value) for value in body['trial_results']]
            trial=next((t for t in trials if t['body']['stage']==phase),None)
            if trial is None:continue
            key=trial['scientific_key'];h=key['horizon']
            profile=submission['research_spec']
            expected_profile={'id':profile['id'],'version':profile['version'],'content_sha256':digest(profile)}
            executor=self.store.resolve('implementation',key['implementation'])
            if (key['relationship']!=ref(relationship) or key['stage']!=phase
                    or key['period']!=period_for(plan,phase,h)
                    or key['research_spec']!=expected_profile
                    or executor['body']!=submission['implementation']):
                raise ResearchConflict('Saved phase differs from this frozen request')
            for item in trials:
                for artifact in item['body']['artifact_manifests']:self.store.verify_artifact(artifact)
            admissions=[self.store.resolve('admission',r) for r in body['admission_results']]
            p1=next((t for t in trials if t['body']['stage']=='P1'),None)
            if len(admissions)!=1 or p1 is None:
                raise ResearchConflict('Saved phase lacks its exact P1 admission')
            admission=admissions[0]
            if (admission['scientific_key']!={'trial':ref(p1)} or admission['body']['trial']!=ref(p1)
                    or admission['body']['relationship']!=ref(relationship)
                    or admission['body']['decision']!=p1['body']['admission']):
                raise ResearchConflict('Saved phase admission differs')
            validations=[self.store.resolve('validation',r) for r in body.get('validation_results',[])]
            validation=next((v for v in validations if v['body'].get('evaluation_trial')==ref(trial)),None) if phase=='P2' else None
            if phase=='P2' and (validation is None or admission['body']['decision']!='admitted'
                    or validation['body']['discovery_trial']!=ref(p1)
                    or validation['body']['relationship']!=ref(relationship)
                    or validation['scientific_key']!={'discovery':ref(p1),'evaluation':ref(trial)}
                    or key['discovery_trial']!=ref(p1)
                    or key['discovery_effect']!=p1['body']['metrics']['primary_effect']):
                raise ResearchConflict('Saved P2 lacks its exact admitted discovery')
            matches.append({'trial':trial,'admission':admission,'validation':validation,'link':link})
        if len(matches)>1:
            unique={digest(m['trial']) for m in matches}
            if len(unique)!=1:raise ResearchConflict('Multiple saved phase trials disagree')
        return matches[-1] if matches else None

    def _worker_ready(self,state):
        with self.health_lock:
            recovering=self.worker_state=='starting' and self.restarts>0
            self.worker_state=state
        if recovering:self._diagnostic('WORKER_RECOVERED',attempt=self.restarts)

    def _loop(self):
        while not self.stop_event.is_set():
            # Idle is healthy; lock contention is explicit and never spawns a second executor.
            # A durable intake journal is an explicit submission even when a
            # crash prevented publication of its envelope and job projection.
            if any(inside(self.root,path).exists() for path in (
                    'storage/catalog/submissions', 'storage/catalog/operations/jobs',
                    'storage/catalog/operations/experiment_intake/requests')):
                with lock(self.root,'research-executor',nonblocking=True) as claimed:
                    if claimed:
                        pending=self._pending()
                        self._worker_ready('running' if pending else 'idle')
                        for rid in pending:
                            if self.stop_event.is_set():break
                            self._run(rid)
                        self._worker_ready('idle')
                    else:
                        with self.health_lock:self.worker_state='waiting_for_executor'
            else:self._worker_ready('idle')
            self.wake.wait(1);self.wake.clear()
    def run_pending_once(self):
        """Synchronous harness/worker entry; operates only on explicit submissions."""
        with lock(self.root,'research-executor',nonblocking=True) as claimed:
            if not claimed:return
            for rid in self._pending():self._run(rid)
    def _kernel(self,stage,rows,**kw):
        with measure(stage.lower()+'.calculation'):
            return self._calculate(stage,rows,**kw)
    def _calculate(self,stage,rows,**kw):
        if self.kernels:return getattr(self.kernels,'run_'+stage.lower())(rows,**kw)
        if stage=='P1':
            from research.p1_discovery import run_p1
            return run_p1(rows,**kw)
        from research.p2_validation import run_p2
        return run_p2(rows,**kw)
    def _horizon(self,rid,h,**changes):
        with lock(self.root,'research-writer'):
            job=self._read_job(rid)
            for row in job['horizons']:
                if row['horizon']==h:row.update(changes)
            job['progress']={'completed':sum(r['p1_status'] not in ('pending','running') and r['p2_status'] not in ('pending','running') for r in job['horizons']),'total':len(job['horizons'])}
            self._append(job)
    def _trial(self,plan,prepared,phase,horizon,relationship,inputs,profile,impl,*,discovery_effect=None,discovery_trial=None,execution_context=None, direction_binding=None):
        with measure('inputs.hashing'):
            input_digest=digest({'rows':inputs['rows'],'lineage':inputs.get('lineage',[])})
        period=period_for(plan,phase,horizon)
        key={'relationship':ref(relationship),'stage':phase,'horizon':horizon,'research_spec':{'id':profile['id'],'version':profile['version'],'content_sha256':digest(profile)},
            'period':period,'prepared':{k:prepared[k] for k in ('phase','period','members')},
            'targets':[{ 'instrument':m['instrument_id'],'binding':m['targets'][str(horizon)]} for m in plan['members']],
            'implementation':ref(impl),'input_digest':input_digest,
            'discovery_trial':discovery_trial,'discovery_effect':discovery_effect}
        if direction_binding is not None:
            key['direction_binding'] = direction_binding
        if execution_context:
            from runtime.execution_compatibility import record_trial_intent
            record_trial_intent(self.store,*execution_context,key)
        existing=self.store.find('trial',key)
        if existing:
            for artifact in existing['body']['artifact_manifests']:self.store.verify_artifact(artifact)
            return existing
        with measure('inputs.hashing'):
            sample_digest=digest(inputs)
        with measure('research.publication'):
            exp=self.store.put('exposure',{'trial_key':digest(key)}, {'stage':phase,'period':period,
                'classification':profile['exposure_classification'],'sample_digest':sample_digest,'relationship':ref(relationship)})
        kp=dict(profile['kernel'],structural_common_start=plan.get('structural_common_start'),
            window_start=period['start_inclusive'],window_end_exclusive=period['end_exclusive'])
        kwargs={'mode':plan['mode'],'horizon':horizon,'members':[m['instrument_id'] for m in plan['members']],
            'expected_direction':plan['intent']['expected_direction'],'profile':kp}
        if phase=='P2':
            kwargs['discovery_effect']=discovery_effect
            if direction_binding is not None:
                kwargs['expected_direction']=direction_binding['direction']
        calculation=self._kernel(phase,inputs['rows'],**kwargs)
        with measure('research.publication'):
            artifacts=self.store.artifact(key,dict(calculation.get('artifacts',{}),coverage=inputs.get('coverage',{}),lineage=inputs.get('lineage',[])))
        if plan.get('application_class')=='external_stored_feature_to_individual_ts':
            coverage=inputs['coverage'][0]
            calculation['sample']=dict(calculation.get('sample',{}),external_alignment={
                k:coverage[k] for k in ('aligned_weekday_rows','distinct_source_update_count','valid_distinct_source_update_count')})
        body={k:v for k,v in calculation.items() if k!='artifacts'}
        body.update(stage=phase,artifact_manifests=[ref(artifacts)],exposure=ref(exp),metrics=calculation.get('metrics',{}),sample=calculation.get('sample',{}))
        with measure('research.publication'):
            return self.store.put('trial',key,body)
    def _link(self,relationship,p1,admission,p2=None,validation=None):
        body={'relationship':ref(relationship),'trial_results':[ref(p1)]+([ref(p2)] if p2 else []),
            'admission_results':[ref(admission)],'validation_results':[ref(validation)] if validation else []}
        return self.store.put('link',body,body)
    def _record_access(self,rid,plan,phase,horizon,*,direction_binding=None):
        with lock(self.root,'research-writer'):job=self._read_job(rid)
        body = {'event':'sample_access_started','plan_id':plan['plan_id'],'period':period_for(plan,phase,horizon),
                'classification':plan['profile']['exposure_classification'],
                'description':'Access intent recorded before loading; interruption means exposure is possible, not certified untouched.'}
        if direction_binding is not None:
            body['direction_binding'] = direction_binding
        key={'request_id':rid,'attempt_id':job['attempt_id'],'phase':phase,'horizon':horizon}
        if 'paired_execution' in plan:
            key['target_family']=plan['paired_execution']['family']
            body['paired_execution']=plan['paired_execution']
        self.store.put('exposure',key,body)
    def _run(self,rid,*,phase=None):
        from data.verified_inputs import execution_inputs
        from data.shared_inputs import configured,consumer
        # Lifetime is one frozen submission attempt, never the web session.
        with profiling(join_existing=True) as performance:
            try:
                actual=implementation()
                with execution_inputs(self.root,actual,**getattr(self,'_verified_input_options',{})):
                    if not configured(self.root):
                        return self._execute(rid) if phase is None else self._execute(rid,phase=phase)
                    submission=self._submission(rid);job=self._read_job(rid)
                    self._execution_snapshot.value={'request_id':rid,'results':deepcopy(job.get('results',[]))}
                    with consumer(self.root,actual,submission.get('frozen_plan'),request_id=rid):
                        return self._execute(rid) if phase is None else self._execute(rid,phase=phase)
            finally:
                self._execution_snapshot.__dict__.pop('value',None)
                # Logging must not change a scientific outcome or recovery path.
                try:self._diagnostic('RESEARCH_ATTEMPT_PERFORMANCE',request_id=rid,performance=performance.report())
                except Exception:logging.getLogger(__name__).exception('Could not record attempt performance')

    def _execution_read_guard(self):
        """Legacy read/commit exclusion; pool clients replace this with broker snapshots."""
        return lock(self.root,'research-writer')

    def _execute(self,rid,*,phase=None):
        from data.shared_inputs import configured
        plan=None;input_phase='P1';input_admission=None;followup_read=None
        try:
            if phase not in (None,'P1','P2'):raise ResearchError('Unknown request execution phase')
            if phase is not None and not configured(self.root):
                raise ResearchError('Request-phase tasks require verified shared-input mode')
            # Internal/direct invocation must also preserve terminal requests.
            with self._execution_read_guard():
                initial=self._read_job(rid)
            if initial['status'] in TERMINAL:return
            self._check(rid);submission=self._submission(rid);profile=submission['research_spec']
            self._update(rid,status='resolving',stage='preflight',message='Verifying the frozen Research Spec and exact input bindings.')
            blockers=profile_blockers(profile)
            if blockers:raise ResearchBlocked(blockers)
            from runtime.execution_compatibility import (authorize_execution,
                record_execution, committed_trial, verify_committed_closure)
            actual=implementation()
            try:
                execution_approval=authorize_execution(self.root,submission,actual)
            except (ResearchError,OSError,KeyError,TypeError) as exc:
                raise ResearchBlocked([{'code':'IMPLEMENTATION_CHANGED','message':str(exc)}]) from exc
            adapter=self.adapter
            if adapter is None:
                from research import inputs as adapter
            with self._execution_read_guard():previous=self._read_job(rid)
            if previous.get('plan'):
                planrecord=self.store.resolve('plan',previous['plan']);plan=planrecord['body']
            else:
                plan=submission.get('frozen_plan') or adapter.resolve_plan(self.root,submission['intent'],profile)
                planrecord=self.store.put('plan',plan,plan)
            if 'feature_application' in submission and plan.get('feature_application')!=submission['feature_application']:
                raise ResearchBlocked([{'code':'APPLICATION_CHANGED','message':'Resolved application differs from the frozen submission contract.'}])
            impl=self.store.put('implementation',actual,actual)
            if execution_approval:
                verify_committed_closure(self.store,execution_approval,submission,plan)
                record_execution(self.root,execution_approval,submission,actual,previous['attempt_id'])
            followup=submission.get('p2_followup')
            self._update(rid,mode=plan['mode'],plan=ref(planrecord),status='preparing',
                stage='P2 preflight' if followup or phase=='P2' else 'P1 preparation',
                message=('Verifying original discovery evidence for validation-only continuation.'
                    if followup else 'Preparing only required discovery Feature coverage.'))
            def progress(*args,**kwargs):self._check(rid)
            horizons=plan.get('horizons',HORIZONS)
            if not followup and phase!='P2':self._require_shared_inputs(rid,plan,'P1',horizons)
            prepared_periods={}
            def prepare(phase,horizon,admission=None):
                nonlocal input_phase,input_admission
                input_phase,input_admission=phase,admission
                period=period_for(plan,phase,horizon)
                key=(phase,period['start_inclusive'],period['end_exclusive'])
                # Feature preparation may share a period across horizons, but
                # every Target horizon/family has its own readiness contract.
                self._require_shared_inputs(rid,plan,phase,[horizon],admission)
                if key not in prepared_periods:
                    options={'progress':progress,'cancelled':lambda:self._cancelled(rid)}
                    if admission is not None:options['admission']=admission
                    if period!=plan['periods'][phase]:options['horizon']=horizon
                    prepare_phase=getattr(self,'_pool_prepare',None)
                    prepared_periods[key]=(prepare_phase(plan,phase,horizon,admission) if prepare_phase
                        else adapter.prepare_phase(self.root,plan,phase,**options))
                return prepared_periods[key]
            if 'paired_returns' in plan:
                if execution_approval or submission.get('p2_followup'):
                    raise ResearchBlocked([{'code':'PAIRED_COMPATIBILITY_UNSUPPORTED','message':'Paired returns require their original exact implementation; cross-version follow-ups are not supported.'}])
                from research.paired_returns import execute as execute_paired
                return execute_paired(self,rid,plan,adapter,prepare,profile,impl,phase_limit=phase)
            from research.direction import discovery_binding, verify_followup, verify_no_prior_p2
            direction_policy = plan['intent']['expected_direction']
            if followup:
                if direction_policy != DISCOVERY_DIRECTION:
                    raise ResearchError('P2 follow-up requires its pinned discovery-selected implementation')
                # authorize_execution already requires an exact approved bridge
                # for a changed executor. The original parent, P1 artifacts and
                # unused P2 exposure are independently verified below.
                saved = verify_followup(self, submission, plan, verify_artifacts=True)
                committed_followups = verify_no_prior_p2(self, submission, plan, saved)
                horizons = tuple(saved)
                if configured(self.root):
                    from runtime.input_preparation import followup_authorization,_begin_followup_read
                    authorization=followup_authorization(submission,previous,plan,actual,saved)
                    self._update(rid,shared_followup_authorization=authorization)
                    followup_read=_begin_followup_read(self.root,rid,authorization)
            else:
                saved = {}
                committed_followups = {}
                if phase!='P2' and execution_approval is None and direction_policy != DISCOVERY_DIRECTION:
                    prepare('P1',horizons[0])
            self._check(rid);pending=[];links=[]
            if phase is not None:
                checkpoint=getattr(self._execution_snapshot,'value',{})
                if checkpoint.get('request_id')==rid:links=deepcopy(checkpoint.get('results',[]))
            def retain(link):
                if phase is None:
                    links.append(ref(link));return
                relationship=link['body']['relationship']
                related=[self.store.resolve('link',item) for item in links
                         if self.store.resolve('link',item)['body']['relationship']==relationship]
                score=lambda value:(len(value['body']['trial_results']),len(value['body'].get('validation_results',[])))
                if related and max(map(score,related))>score(link):return
                links[:]=[item for item in links if self.store.resolve('link',item)['body']['relationship']!=relationship]
                links.append(ref(link))
            for horizon in horizons:
                self._check(rid)
                if horizon in saved:
                    relationship, p1, admission, skipped = saved[horizon]
                    binding = discovery_binding(p1, admission, skipped=skipped)
                    pending.append((horizon,relationship,p1,admission,p1['body']['metrics']['primary_effect'],binding))
                    self._horizon(rid,horizon,p1_status='admitted',p2_status='pending',
                                  discovery_direction=binding['direction'])
                    continue
                if phase!='P2':
                    self._update(rid,status='p1',stage='P1',message=f'P1 {plan["mode"]}: {horizon} scheduled weekdays.')
                    self._horizon(rid,horizon,p1_status='running')
                relation={'recipe':plan['recipe'],'scope':plan['scope'],'mode':plan['mode'],'target_family':'price_return','horizon':horizon,
                    'horizon_unit':'scheduled_weekdays','members':[m['instrument_id'] for m in plan['members']],
                    'targets':[m['targets'][str(horizon)]['definition'] for m in plan['members']],
                    'expected_direction':plan['intent']['expected_direction']}
                if 'feature_application' in plan:
                    relation['feature_application']=plan['feature_application']
                relationship=self.store.put('relationship',relation,relation)
                saved_result=(self._saved_phase_result(rid,relationship,'P1')
                    if configured(self.root) and execution_approval is None else None)
                p1=(saved_result['trial'] if saved_result else
                    committed_trial(self.store,execution_approval,submission,plan,'P1',horizon,relationship))
                if phase=='P2' and p1 is None:
                    raise ResearchConflict('P2 task requires every committed P1 branch before execution')
                if p1 is None:
                    prepared=prepare('P1',horizon)
                    self._record_access(rid,plan,'P1',horizon)
                    data=adapter.load_phase(self.root,plan,prepared,'P1',horizon)
                    self._check(rid)
                    p1=self._trial(plan,prepared,'P1',horizon,relationship,data,profile,impl,
                        execution_context=(execution_approval,submission) if execution_approval else None)
                else:counter('compatibility.committed_trials_reused')
                decision=p1['body']['admission']
                admission=self.store.put('admission',{'trial':ref(p1)}, {'trial':ref(p1),'relationship':ref(relationship),'decision':decision,
                    'evidence':p1['body'].get('evidence',{}),'reason_codes':p1['body'].get('reason_codes',[])})
                link=self._link(relationship,p1,admission);retain(link)
                previous_p2='pending'
                if phase is not None:
                    previous_p2=next((row.get('p2_status','pending') for row in self._read_job(rid)['horizons']
                                      if row['horizon']==horizon),'pending')
                self._horizon(rid,horizon,p1_status=decision,p2_status=previous_p2 if decision=='admitted' else 'not_admitted')
                effect=p1['body']['metrics'].get('primary_effect')
                if decision=='admitted':
                    binding = discovery_binding(p1, admission) if direction_policy == DISCOVERY_DIRECTION else None
                    direction = 1 if direction_policy == 'POSITIVE' else -1
                    if binding:
                        self._horizon(rid,horizon,discovery_direction=binding['direction'])
                        pending.append((horizon,relationship,p1,admission,effect,binding))
                    elif direction_policy != DISCOVERY_DIRECTION and effect is not None and float(effect)*direction<=0:
                        validation=self.store.put('validation',{'discovery':ref(p1),'precheck':'direction','profile':digest(profile)},
                            {'relationship':ref(relationship),'decision':'FAILED','reason_codes':['DISCOVERY_EFFECT_CONTRADICTS_EXPECTED_DIRECTION'],
                             'discovery_trial':ref(p1),'evaluation_trial':None,'period':period_for(plan,'P2',horizon),'research_spec':ref(profile)})
                        if phase is None:links[-1]=ref(self._link(relationship,p1,admission,validation=validation))
                        else:retain(self._link(relationship,p1,admission,validation=validation))
                        self._horizon(rid,horizon,p2_status='FAILED')
                    elif effect is None or direction_policy == DISCOVERY_DIRECTION:
                        validation=self.store.put('validation',{'discovery':ref(p1),'precheck':'missing_effect','profile':digest(profile)},
                            {'relationship':ref(relationship),'decision':'UNRESOLVED','reason_codes':['DISCOVERY_EFFECT_UNAVAILABLE'],
                             'discovery_trial':ref(p1),'evaluation_trial':None,'period':period_for(plan,'P2',horizon),'research_spec':ref(profile)})
                        if phase is None:links[-1]=ref(self._link(relationship,p1,admission,validation=validation))
                        else:retain(self._link(relationship,p1,admission,validation=validation))
                        self._horizon(rid,horizon,p2_status='UNRESOLVED')
                    else:pending.append((horizon,relationship,p1,admission,effect,None))
                self._update(rid,results=links)
            if phase=='P1' and pending:
                return {'phase':'P1','pending_p2_horizons':[row[0] for row in pending]}
            if pending:
                self._check(rid)
                token={'plan_id':plan['plan_id'],'admitted_horizons':[p[0] for p in pending]}
                if direction_policy == DISCOVERY_DIRECTION:
                    token['directions_by_horizon'] = {str(p[0]): p[-1]['direction'] for p in pending}
                else:
                    token['direction'] = direction_policy
                self._update(rid,status='preparing',stage='P2 preparation',message=(
                    'Reusing the original P1; preparing only the skipped validation horizons.'
                    if followup else 'Preparing the frozen validation interval for admitted candidates only.'))
                if execution_approval is None and direction_policy != DISCOVERY_DIRECTION:
                    prepare('P2',pending[0][0],token)
                for horizon,relationship,p1,admission,effect,direction_binding in pending:
                    self._check(rid);self._update(rid,status='p2',stage='P2',message=f'P2 {plan["mode"]}: {horizon} scheduled weekdays.')
                    self._horizon(rid,horizon,p2_status='running')
                    saved_result=(self._saved_phase_result(rid,relationship,'P2')
                        if configured(self.root) and execution_approval is None else None)
                    p2 = saved_result['trial'] if saved_result else committed_followups.get(horizon)
                    if p2 is None:
                        p2=committed_trial(self.store,execution_approval,submission,plan,'P2',horizon,relationship,
                            discovery_effect=effect,discovery_trial=ref(p1))
                    if p2 is None:
                        prepared2=prepare('P2',horizon,token)
                        self._record_access(rid,plan,'P2',horizon,direction_binding=direction_binding)
                        data=adapter.load_phase(self.root,plan,prepared2,'P2',horizon,admission=token)
                        self._check(rid)
                        p2=self._trial(plan,prepared2,'P2',horizon,relationship,data,profile,impl,discovery_effect=effect,discovery_trial=ref(p1),
                            execution_context=(execution_approval,submission) if execution_approval else None,
                            direction_binding=direction_binding)
                    else:counter('compatibility.committed_trials_reused')
                    validation_body = {'relationship':ref(relationship),'decision':p2['body']['decision'],
                        'discovery_trial':ref(p1),'evaluation_trial':ref(p2),
                        'reason_codes':p2['body'].get('reason_codes',[]),'evidence':p2['body'].get('evidence',{})}
                    if direction_binding is not None:
                        validation_body['direction_binding'] = direction_binding
                    validation=self.store.put('validation',{'discovery':ref(p1),'evaluation':ref(p2)},validation_body)
                    link=self._link(relationship,p1,admission,p2,validation)
                    links=[r for r in links if self.store.resolve('link',r)['body']['relationship']!=ref(relationship)]+[ref(link)]
                    self._horizon(rid,horizon,p2_status=p2['body']['decision']);self._update(rid,results=links)
            self._check(rid);self._update(rid,status='succeeded',stage='complete',message='Research execution completed. Each horizon retains its own scientific outcome.',results=links)
        except PhaseDependencies:
            raise
        except Cancelled:
            self._update(rid,status='cancelled',stage='cancelled',message='Execution stopped at a safe checkpoint. Committed results are retained.')
        except WaitingForInputs as exc:
            self._wait_for_inputs(rid,exc.receipt)
        except Exception as exc:
            from data.shared_inputs import MissingInput,InvalidInput
            if getattr(exc,'cancelled',False) or type(exc).__name__=='InputsCancelled':
                self._update(rid,status='cancelled',stage='cancelled',message='Execution stopped at a safe checkpoint. Committed results are retained.')
            elif isinstance(exc,MissingInput) and plan is not None:
                missing=getattr(self,'_pool_missing_input',None)
                if missing is not None:
                    missing(exc,plan,input_phase,input_admission)
                from runtime import input_preparation
                try:
                    receipt=input_preparation.request_requirement(self.root,exc.requirement,implementation(),plan,
                        phase=exc.phase or input_phase,admission=getattr(exc,'admission',None) or input_admission,
                        request_id=rid)
                except (OSError,ValueError,KeyError,TypeError) as error:
                    self._update(rid,status='blocked',stage='blocked',
                        blockers=[{'code':'SHARED_INPUT_REQUEST_FAILED','message':str(error)[:600]}],
                        message='Shared input preparation could not be requested. Existing research is preserved.')
                else:self._wait_for_inputs(rid,receipt)
            elif isinstance(exc,InvalidInput):
                self._update(rid,status='blocked',stage='blocked',
                    blockers=[{'code':'SHARED_INPUT_INVALID','message':str(exc)[:600]}],
                    message='A shared input failed verification. Research requires inspection before continuing.')
            elif isinstance(exc,ResearchBlocked) or hasattr(exc,'blockers'):
                blockers=exc.blockers
                self._update(rid,status='blocked',stage='blocked',blockers=blockers,message='Execution is blocked by the listed requirements. No policy is guessed.')
            else:
                self._update(rid,status='failed',stage='failed',message='Execution failed; committed evidence is retained and can be reconciled on resume.',
                    blockers=[{'code':'EXECUTION_ERROR','message':str(exc)[:600]}])
        finally:
            if followup_read is not None:
                from runtime.input_preparation import _end_followup_read
                _end_followup_read(followup_read)
