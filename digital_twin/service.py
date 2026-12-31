"""Synchronization and experiment orchestration; one writer process by design."""
import os
import threading
from uuid import uuid4
import httpx
from sqlalchemy import select,update
from digital_twin import models as m
from digital_twin.collector import Source,now
from digital_twin.store import publish,mark_failed,prune,snapshot_body,status
from digital_twin.replay import normalize,plan_result
from digital_twin.validation.settings import Settings
from digital_twin.validation.forwarding_graph import ForwardingGraph
from digital_twin.validation.evidence import EvidenceIndex
from digital_twin.validation.observations import load_signature, ChangeMonitor

class Service:
    def __init__(self,factory,source=None,runtime=None):
        self.factory=factory;self.source=source or Source();self.runtime=runtime or self.call_runtime
        self.write_lock=threading.RLock();self.sync_lock=threading.Lock();self.experiment_lock=threading.RLock();self.stop=threading.Event();self.thread=None
        self.last_error=None
        self.settings=Settings.read()
        self.graph=ForwardingGraph()
        self.origins=EvidenceIndex()
        self.session_id=uuid4().hex
        self.monitor=ChangeMonitor(self)
        self.observed=None
        self.config_generation=0
        self.load_generation=0
    def sync(self,wait=False):
        acquired=self.sync_lock.acquire(timeout=35) if wait else self.sync_lock.acquire(blocking=False)
        if not acquired:return {'status':'busy'}
        try:
            body,telemetry,error,start,end=self.source.collect()
            signature=load_signature(body,telemetry,error)
            with self.write_lock,self.factory.begin() as db:
                sid,changed=publish(db,body,telemetry,error,start,end);retention=prune(db,end)
                if not self.observed or sid!=self.observed[0]:
                    self.config_generation+=1
                if (sid,signature)!=self.observed:
                    self.load_generation+=1
                self.observed=(sid,signature)
            self.last_error=None
            if changed:self.monitor.publish(body)
            return {'status':'synchronized','load_signature':signature,'load_generation':self.load_generation,'config_generation':self.config_generation,'network_id':body['inventory']['network_id'],'snapshot_id':sid,'changed':changed,'telemetry_error':error,'retention':retention}
        except Exception as exc:
            self.last_error=type(exc).__name__+': '+str(exc)[:400]
            with self.write_lock,self.factory.begin() as db:
                self.observed=None
                mark_failed(db,self.last_error);prune(db)
            return {'status':'unavailable','error':self.last_error}
        finally:self.sync_lock.release()
    def loop(self):
        while not self.stop.is_set():
            try:self.sync()
            except Exception as exc:self.last_error=type(exc).__name__+': '+str(exc)[:400]
            self.monitor.wait(max(2,float(os.getenv('TWIN_POLL_SECONDS','15'))))
    def start(self):
        with self.write_lock,self.factory.begin() as db:
            db.execute(update(m.Experiment).where(m.Experiment.status=='running').values(status='interrupted',result={'status':'interrupted','safety_decision':'not_evaluated_stage7'}))
            db.execute(update(m.ValidationRun).where(m.ValidationRun.status=='running').values(status='interrupted',completed_at=now(),result={'decision':'UNKNOWN','system_check':{'status':'UNKNOWN','reason':'interrupted'},'deployment_authorized':False,'valid_until':None}))
        if os.getenv('TWIN_AUTO_SYNC','true').lower()=='true':
            self.monitor.start()
            self.thread=threading.Thread(target=self.loop,daemon=True);self.thread.start()
    def close(self):
        self.stop.set()
        self.monitor.close()
        if self.thread:self.thread.join(timeout=2)
    def call_runtime(self,payload):
        url=os.getenv('TWIN_RUNTIME_URL','http://twin-mininet:8078')
        with httpx.Client(timeout=httpx.Timeout(float(os.getenv('TWIN_EXPERIMENT_TIMEOUT','420')),connect=5),trust_env=False) as client:
            r=client.post(url+'/experiment',json=payload)
            result=r.json()
            if r.status_code!=200:return {'status':'inconclusive','error':result.get('error',f'worker_http_{r.status_code}'),'safety_decision':'not_evaluated_stage7'}
            if result.get('status') not in ('completed','inconclusive') or result.get('structural_fidelity') is not True or result.get('configuration_fidelity') is not True:raise ValueError('invalid_runtime_result')
            return result
    def experiment(self,request):
        if not self.experiment_lock.acquire(blocking=False):raise RuntimeError('experiment_busy')
        eid=str(uuid4())
        try:
            with self.write_lock,self.factory.begin() as db:
                n=db.get(m.Network,request.network_id);snap=db.get(m.Snapshot,request.snapshot_id)
                if not n or not snap or snap.network_id!=n.id:raise KeyError('snapshot_not_found')
                if request.pin:
                    from sqlalchemy import func
                    if db.scalar(select(func.count()).select_from(m.Experiment).where(m.Experiment.network_id==n.id,m.Experiment.pinned.is_(True)))>=50:raise RuntimeError('pinned_experiment_budget_exceeded')
                body=snapshot_body(db,snap.id);h=snap.state_hash
                # Reject structurally invalid plans before the isolated worker is touched.
                if any(not l['reconstruction_supported'] for l in body['inventory']['links']):raise ValueError('unsupported_link_tc_profile')
                plan_result(normalize(body),body['inventory'],[c.model_dump(mode='json') for c in request.changes])
                hosts={h['name'] for h in body['inventory']['hosts']}
                if any(p.source not in hosts or p.destination not in hosts or p.source==p.destination for p in [*request.probes,*(s for w in request.workloads for s in w.streams)]):raise ValueError('invalid_probe_pair')
                data=request.model_dump(mode='json')
                db.add(m.Experiment(id=eid,network_id=n.id,snapshot_id=snap.id,created_at=now(),status='running',request=data,result=None,pinned=request.pin))
            try:result=self.runtime({'snapshot':body,'snapshot_hash':h,'request':data})
            except Exception as exc:result={'status':'inconclusive','error':type(exc).__name__+': '+str(exc)[:400],'safety_decision':'not_evaluated_stage7'}
            with self.write_lock,self.factory.begin() as db:
                row=db.get(m.Experiment,eid);n=db.get(m.Network,row.network_id)
                result={**result,'snapshot_hash':h,'head_matches_at_report':n.head_id==row.snapshot_id and status(n)['status']=='synchronized','safety_decision':'not_evaluated_stage7'}
                row.result=result;row.status=result['status']
                return experiment_view(row)
        finally:self.experiment_lock.release()


def experiment_view(row):
    return {'id':row.id,'network_id':row.network_id,'snapshot_id':row.snapshot_id,'status':row.status,'created_at':row.created_at,'request':row.request,'result':row.result,'pinned':row.pinned}
