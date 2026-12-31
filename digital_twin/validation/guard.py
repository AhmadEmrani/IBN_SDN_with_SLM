"""Single-writer, fail-closed execution fence for the instrumented lab.

A report alone is never authorization. Only an authenticated backend can
acquire an ephemeral fence from a fresh trusted execution report. Every step
checks the actual primary state and frozen constraint version. Losing the
process, token, deadline or evidence refuses subsequent writes.
"""
from dataclasses import dataclass
from time import monotonic
from datetime import datetime, timedelta
from uuid import uuid4
from copy import deepcopy
from digital_twin import models as m
from digital_twin.canonical import digest
from digital_twin.collector import now
from digital_twin.store import snapshot_body,status,utc
from digital_twin.constraints import profile
from digital_twin.replay import normalize,plan_result
from digital_twin.validation.engine import VALIDATOR_VERSION

LEASE_SECONDS=600
REPORT_SECONDS=90


def inverse(changes):
    return [{**c,'operation':'delete' if c['operation']=='add' else 'add'} for c in reversed(changes)]


def state_identity(body):
    return digest({'inventory':body['inventory'],'portdesc':body['portdesc']})


def report_ok(row,request_hash):
    r=row.result or {};c=row.context or {};req=row.request
    if (row.status!='completed' or not row.completed_at or now()-utc(row.completed_at)>timedelta(seconds=REPORT_SECONDS)
        or utc(row.completed_at)>now() or c.get('purpose')!='execution' or c.get('binding_source')!='trusted_policy_backend'
        or c.get('validator_version')!=VALIDATOR_VERSION or r.get('validator_version')!=VALIDATOR_VERSION
        or r.get('decision')!='PASS' or r.get('system_check',{}).get('status')!='PASS'
        or r.get('deployment_authorized') is not False or r.get('unassessed_constraints')!=0
        or c.get('request_hash')!=request_hash or digest(req)!=request_hash
        or c.get('binding')!=req['binding'] or digest(req['changes'])!=req['binding']['plan_hash']
        or digest(c)!=r.get('context_hash') or digest({k:v for k,v in r.items() if k!='report_hash'})!=r.get('report_hash')):
        raise RuntimeError('invalid_or_expired_validation_report')
    checks=r.get('checks',[])
    expected={'policy':'error', **{x['id']:x['definition']['severity'] for x in c.get('constraints',[])}}
    if (len(checks)!=len(expected) or {x['id']:x['severity'] for x in checks}!=expected
        or c.get('active_constraint_count')!=len(expected)-1
        or any(x['severity']=='error' and x['decision']['status']!='PASS' for x in checks)) :
        raise RuntimeError('mandatory_evidence_incomplete')
    selection=r.get('selection') or {}
    reused=selection.get('reused',{})
    measured=set(selection.get('measured',[]))
    if selection.get('route') not in ('emulation','evidence_reuse','partial_reuse'):
        raise RuntimeError('missing_execution_evidence')
    if measured & reused.keys() or (measured and not r.get('experiment_id')):
        raise RuntimeError('invalid_evidence_provenance')
    for check in checks:
        if check['severity']!='error':
            continue
        meta=check.get('metadata',{})
        if check['id']!='policy' and check['kind'] in ('resource_integrity','required_path','forbidden_path'):
            if meta.get('method')!='graph':
                raise RuntimeError('missing_graph_evidence')
            continue
        keys=set(meta.get('workload_keys',[]))
        if not keys or meta.get('method') not in ('emulation','reuse'):
            raise RuntimeError('missing_measurement')
        if meta['method']=='reuse':
            if not meta.get('source_report') or any(reused.get(k,{}).get('report_id')!=meta['source_report'] for k in keys):
                raise RuntimeError('unbound_measurement')
        elif not keys<=measured:
            raise RuntimeError('unbound_measurement')
    return r,c


@dataclass
class Lease:
    token:str
    network:str
    epoch:str
    topology_hash:str
    profile_hash:str
    profile_version:int
    changes:list
    states:list
    expires:float
    report_id:str
    rollback_allowed:bool
    observed_load:int|None=None
    index:int=0
    rolling_back:bool=False
    attempted:bool=False


class ExecutionFence:
    def __init__(self,svc):
        self.svc=svc;self.lease=None;self.started=now();self.used={}
    def _active(self):
        if self.lease and monotonic()>=self.lease.expires:self.lease=None
        return self.lease
    def assert_mutable(self):
        # Called while svc.write_lock is held, same lock as lease acquisition.
        if self._active():raise RuntimeError('constraint_profile_frozen_for_execution')
    def _get(self,token):
        l=self._active()
        if not l or l.token!=token:raise RuntimeError('execution_fence_missing_or_expired')
        return l
    def _fresh(self):
        sync=self.svc.sync(wait=True)
        if sync.get('status')!='synchronized':raise RuntimeError('fresh_primary_observation_required')
        return sync
    def _state(self,db,sync,l):
        n=db.get(m.Network,l.network);p=profile(db,l.network)
        if (sync.get('network_id')!=l.network or not n or n.head_id!=sync.get('snapshot_id') or status(n)['status']!='synchronized'
            or n.epoch!=l.epoch or p['version']!=l.profile_version or p['hash']!=l.profile_hash):raise RuntimeError('execution_context_changed')
        body=snapshot_body(db,n.head_id)
        if state_identity(body)!=l.topology_hash:raise RuntimeError('execution_topology_changed')
        return digest(normalize(body))
    def acquire(self,report_id,request_hash):
        sync=self._fresh()
        with self.svc.write_lock,self.svc.factory() as db:
            if self._active():raise RuntimeError('execution_fence_busy')
            row=db.get(m.ValidationRun,report_id)
            if not row:raise KeyError('validation_not_found')
            self.used={k:v for k,v in self.used.items() if v>monotonic()}
            if row.id in self.used or utc(row.created_at)<self.started:raise RuntimeError('validation_report_already_used_or_pre_restart')
            r,c=report_ok(row,request_hash);n=db.get(m.Network,row.network_id);p=profile(db,row.network_id)
            if (not n or sync.get('snapshot_id')!=row.snapshot_id or n.head_id!=row.snapshot_id or status(n)['status']!='synchronized'
                or n.epoch!=c['network_epoch'] or p['version']!=c['constraint_profile_version'] or p['hash']!=c['constraint_profile_hash']):raise RuntimeError('validation_context_stale')
            selection=r['selection']
            if c.get('service_session')!=self.svc.session_id or c.get('config_generation')!=self.svc.config_generation:
                raise RuntimeError('validation_session_changed')
            observed=None
            if selection['reused']:
                observed=self.svc.load_generation
                if not observed or observed!=c.get('load_generation') or not sync.get('load_signature'):
                    raise RuntimeError('measurement_context_changed')
            deadlines=[v['valid_until'] for v in selection['reused'].values()]
            if selection['measured']:
                deadlines.append(selection['measured_until'])
            expires=monotonic()+min([LEASE_SECONDS]+[(utc(datetime.fromisoformat(d))-now()).total_seconds() for d in deadlines])
            if expires-monotonic()<10:
                raise RuntimeError('measurement_expiring')
            body=snapshot_body(db,row.snapshot_id);base=normalize(body);changes=row.request['changes'];states=[digest(base)]
            if states[0]!=c['baseline_config_hash']:raise RuntimeError('baseline_hash_mismatch')
            for change in changes:
                base,_=plan_result(base,body['inventory'],[change]);states.append(digest(base))
            if states[-1]!=c['hypothetical_config_hash']:raise RuntimeError('final_hash_mismatch')
            # Automatic rollback is restoration of an already checked baseline,
            # not a new discretionary operation. Never restore a known violation.
            rollback=all(x['baseline']['status']=='PASS' for x in r['checks'] if x['id']!='policy' and x['severity']=='error')
            self.lease=Lease(uuid4().hex,row.network_id,n.epoch,state_identity(body),p['hash'],p['version'],deepcopy(changes),states,expires,row.id,rollback,observed)
            self.used[row.id]=monotonic()+REPORT_SECONDS
            return {'token':self.lease.token,'report_id':row.id,'steps':len(changes),'rollback_allowed':rollback}
    def step(self,token,change):
        sync=self._fresh()
        with self.svc.write_lock,self.svc.factory() as db:
            l=self._get(token);i=l.index
            if not l.attempted and l.observed_load and l.observed_load!=self.svc.load_generation:
                raise RuntimeError('measurement_context_changed')
            if l.expires-monotonic()<10:raise RuntimeError('execution_fence_deadline_too_close')
            if self._state(db,sync,l)!=l.states[i]:raise RuntimeError('unexpected_primary_state_before_step')
            if l.rolling_back:
                if i<=0 or change!=inverse([l.changes[i-1]])[0]:raise RuntimeError('unexpected_rollback_step')
                l.index-=1
            else:
                if i>=len(l.changes) or change!=l.changes[i]:raise RuntimeError('unexpected_forward_step')
                l.index+=1
            l.attempted=True
            return {'allowed':True,'index':l.index,'rolling_back':l.rolling_back}
    def rollback(self,token):
        sync=self._fresh()
        with self.svc.write_lock,self.svc.factory() as db:
            l=self._get(token)
            if l.rolling_back or not l.rollback_allowed:raise RuntimeError('rollback_not_authorized')
            state=self._state(db,sync,l)
            # Last write may have failed before or after being applied. Only
            # those two exact states are admissible, never a partial guess.
            if state!=l.states[l.index]:
                if l.index==0 or state!=l.states[l.index-1]:raise RuntimeError('rollback_state_ambiguous')
                l.index-=1
            l.rolling_back=True
            return {'changes':inverse(l.changes[:l.index])}
    def finish(self,token):
        sync=self._fresh()
        with self.svc.write_lock,self.svc.factory() as db:
            l=self._get(token);expected=0 if l.rolling_back else len(l.changes)
            if l.index!=expected or self._state(db,sync,l)!=l.states[expected]:raise RuntimeError('final_execution_state_not_verified')
            return {'verified':True,'rolled_back':l.rolling_back}
    def release(self,token):
        with self.svc.write_lock:
            l=self._active()
            if l and l.token==token:
                self.lease=None
                if l.attempted:
                    self.svc.monitor.signal('managed_updates')
                return {'released':True}
            return {'released':False}
