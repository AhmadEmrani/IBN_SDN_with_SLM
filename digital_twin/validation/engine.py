"""Persisted Stage 8A-D validation orchestration, NOT an execution gate."""
from uuid import uuid4
import re
from sqlalchemy import select
from digital_twin import models as m
from digital_twin.canonical import digest,canonical
from digital_twin.collector import now
from digital_twin.constraints import profile
from digital_twin.store import status,snapshot_body,get_topology
from digital_twin.replay import normalize,plan_result
from digital_twin.experiment_contract import ExperimentRequest
from digital_twin.validation.evaluators import Planner,Evidence,safe,unknown,passed,failed

MAX_REPORT_BYTES=8*1024*1024
MAX_ACTIVE_CONSTRAINTS=128
VALIDATOR_VERSION='8ad.2'

def view(row):
    return {'id':row.id,'network_id':row.network_id,'snapshot_id':row.snapshot_id,'status':row.status,
            'created_at':row.created_at,'completed_at':row.completed_at,'request':row.request,'context':row.context,'result':row.result}


def decision(checks,system):
    if system['status']!='PASS':return system['status']
    mandatory=[c['decision']['status'] for c in checks if c['severity']=='error']
    if not mandatory:return 'UNKNOWN'
    return 'FAIL' if 'FAIL'in mandatory else 'UNKNOWN' if 'UNKNOWN'in mandatory else 'PASS'


def missing_checks(req,p,reason):
    def entry(cid,kind,severity,meta):
        return {'id':cid,'kind':kind,'severity':severity,'metadata':meta,'baseline':unknown(reason),'hypothetical':unknown(reason),'decision':unknown(reason)}
    return [entry('policy',req.expected.type,'error',{})]+[entry(r['id'],r['definition']['spec']['type'],r['definition']['severity'],{'revision_id':r['revision_id'],'revision':r['revision'],'definition_hash':r['definition_hash']}) for r in p['constraints'][:MAX_ACTIVE_CONSTRAINTS]]


def evaluate_checks(checks,planner,result):
    a=Evidence(result.get('measurements_before'),planner.budget.workloads);b=Evidence(result.get('measurements_after'),planner.budget.workloads);rows=[]
    for c in checks:
        meta=dict(c.metadata);baseline_fn=meta.pop('baseline_fn',c.evaluate);compare_fn=meta.pop('compare_fn',None)
        before=safe(baseline_fn,planner.base,a);after=safe(c.evaluate,planner.after,b)
        # A repaired preexisting mandatory violation may pass. Baseline UNKNOWN
        # does not automatically grant approval: policy-specific comparisons may
        # require it, and structural/freshness checks are always mandatory.
        final=safe(compare_fn,before,after) if compare_fn else after
        rows.append({'id':c.id,'kind':c.kind,'severity':c.severity,'metadata':meta,'baseline':before,'hypothetical':after,'decision':final})
    return rows


def runtime_integrity(exp,body,base,final,req,context,workloads):
    r=exp.get('result') or {}
    if exp.get('status')!='completed' or r.get('status')!='completed':return unknown('replica_inconclusive',error=r.get('error'))
    if r.get('structural_fidelity') is not True or r.get('configuration_fidelity') is not True:return unknown('replica_fidelity_not_verified')
    if r.get('snapshot_hash')!=context['snapshot_hash'] or r.get('baseline_hash')!=digest(base) or r.get('hypothetical_hash')!=digest(final):return unknown('replica_hash_mismatch')
    if type(r.get('verified_steps')) is not int or r['verified_steps']!=len(req.changes) or r.get('change_count')!=len(req.changes):return unknown('incomplete_change_readback')
    ns=r.get('replica_namespace')
    if not isinstance(ns,str) or not re.fullmatch(r'net:\[\d+\]',ns) or ns==body['inventory']['namespace']:return unknown('replica_namespace_unverified')
    if exp.get('request',{}).get('workloads')!=[w.model_dump(mode='json') for w in workloads.values()]:return unknown('workload_binding_mismatch')
    return passed('exact_replica_state_and_changes_verified',verified_steps=r['verified_steps'],replica_namespace=ns)


def validate(svc,req,*,purpose=None):
    # The same reentrant lock excludes manual experiments throughout validation.
    if not svc.experiment_lock.acquire(blocking=False):raise RuntimeError('experiment_busy')
    try:return _validate(svc,req,purpose=purpose)
    finally:svc.experiment_lock.release()


def _validate(svc,req,*,purpose=None):
    rid=str(uuid4());data=req.model_dump(mode='json')
    # A fresh double-read is required before planning, not merely a timestamp.
    sync=svc.sync(wait=True)
    with svc.write_lock,svc.factory.begin() as db:
        n=db.get(m.Network,req.network_id);snap=db.get(m.Snapshot,req.snapshot_id)
        if not n or not snap or snap.network_id!=n.id:raise KeyError('snapshot_not_found')
        prof=profile(db,n.id);top=get_topology(db,n.id);body=snapshot_body(db,snap.id)
        context={'schema_version':'1.0','validator_version':VALIDATOR_VERSION,'request_hash':digest(data),
                 'snapshot_hash':snap.state_hash,'network_epoch':snap.epoch,'snapshot_captured_at':snap.captured_at.isoformat(),'snapshot_last_seen':snap.last_seen.isoformat(),'constraint_profile_version':prof['version'],
                 'constraint_profile_hash':prof['hash'],'active_constraint_count':len(prof['constraints']),'constraints':prof['constraints'][:MAX_ACTIVE_CONSTRAINTS],'binding':data['binding'],
                 'policy_expectation_hash':digest(data['expected']),'binding_source':'trusted_policy_backend' if purpose else 'caller_supplied_unverified_by_policy_backend','purpose':purpose or 'experiment'}
        fresh=sync.get('status')=='synchronized' and sync.get('snapshot_id')==snap.id and n.head_id==snap.id and status(n)['status']=='synchronized' and n.epoch==snap.epoch
        db.add(m.ValidationRun(id=rid,network_id=n.id,snapshot_id=snap.id,created_at=now(),status='running',request=data,context=context,result=None,completed_at=None))
    checks=missing_checks(req,prof,'validation_not_executed');system=unknown('snapshot_not_current');evidence=None;experiment_id=None
    try:
        if fresh and len(prof['constraints'])>MAX_ACTIVE_CONSTRAINTS:
            system=unknown('active_constraint_budget_exceeded',active_count=len(prof['constraints']),limit=MAX_ACTIVE_CONSTRAINTS)
        elif fresh and req.binding.operation_type not in ('create','update','enable') and not (purpose and req.binding.operation_type in ('delete','disable','repair','reconcile')):
            system=unknown('transition_validation_deferred_to_execution_gate')
        elif fresh:
            try:base=normalize(body)
            except (ValueError,KeyError,TypeError) as exc:system=unknown('unsupported_or_invalid_baseline',error=str(exc)[:240])
            else:
                try:final,normalized=plan_result(base,body['inventory'],data['changes'])
                except (ValueError,KeyError,TypeError) as exc:system=failed('strict_change_plan_rejected',error=str(exc)[:240])
                else:
                    planner=Planner(base,final,body['inventory'],top,req)
                    if req.binding.operation_type in ('delete','disable'):
                        from digital_twin.validation.transition import removal
                        policy=removal(planner)
                    else:policy=planner.policy()
                    planned=[policy]+[planner.constraint(r) for r in prof['constraints']]
                    workloads=list(planner.budget.workloads.values())
                    context={**context,'baseline_config_hash':digest(base),'hypothetical_config_hash':digest(final),
                             'normalized_plan_hash':digest(normalized),'workload_profile_hash':digest([w.model_dump(mode='json') for w in workloads]),
                             'workloads':[w.model_dump(mode='json') for w in workloads]}
                    with svc.write_lock,svc.factory.begin() as db:db.get(m.ValidationRun,rid).context=context
                    exp=svc.experiment(ExperimentRequest(network_id=req.network_id,snapshot_id=req.snapshot_id,changes=req.changes,workloads=workloads,confirm_isolated_lab=True))
                    experiment_id=exp['id'];result=exp.get('result') or {}
                    system=runtime_integrity(exp,body,base,final,req,context,planner.budget.workloads)
                    if system['status']=='PASS':checks=evaluate_checks(planned,planner,result)
                    else:checks=missing_checks(req,prof,'replica_evidence_not_verified')
                    evidence={'experiment_id':experiment_id,'runtime_result':result}
                    # The replica is now gone. Refresh the actual primary after
                    # testing and compare both the snapshot and constraint revision.
                    sync_after=svc.sync(wait=True)
                    with svc.write_lock,svc.factory() as db:
                        n=db.get(m.Network,req.network_id);current=profile(db,n.id)
                        if (sync_after.get('status')!='synchronized' or sync_after.get('snapshot_id')!=req.snapshot_id or n.head_id!=req.snapshot_id or status(n)['status']!='synchronized' or n.epoch!=context['network_epoch'] or current['version']!=prof['version'] or current['hash']!=prof['hash']):
                            system=unknown('network_or_constraint_profile_changed_during_validation',prior_system=system)
    except Exception as exc:
        system=unknown('validation_execution_error',error=type(exc).__name__+': '+str(exc)[:240])
    # The final comparison and commit use the same local writer lock. It is not
    # an atomic global network lock: Stage 8E/F must revalidate at actuation.
    with svc.write_lock,svc.factory.begin() as db:
        n=db.get(m.Network,req.network_id);p=profile(db,n.id)
        if system['status']=='PASS' and (n.head_id!=req.snapshot_id or status(n)['status']!='synchronized' or n.epoch!=context['network_epoch'] or p['version']!=prof['version'] or p['hash']!=prof['hash']):system=unknown('validation_context_no_longer_current')
        report={'schema_version':'1.0','validator_version':VALIDATOR_VERSION,'decision':decision(checks,system),
                'system_check':system,'checks':checks,'warning_count':sum(c['severity']=='warning' and c['decision']['status']!='PASS' for c in checks),
                'experiment_id':experiment_id,'evidence':evidence,'context_hash':digest(context),
                'unassessed_constraints':max(0,len(prof['constraints'])-MAX_ACTIVE_CONSTRAINTS),
                'deployment_authorized':False,'valid_until':None,'scope':'bounded_lab_validation_only_not_execution_authority'}
        if len(canonical(report).encode())>MAX_REPORT_BYTES:
            report={**report,'decision':'UNKNOWN','system_check':unknown('report_evidence_budget_exceeded'),'checks':missing_checks(req,prof,'report_evidence_budget_exceeded'),'evidence':None}
        report['report_hash']=digest(report)
        row=db.get(m.ValidationRun,rid);row.context=context;row.result=report;row.status='completed';row.completed_at=now()
        return view(row)
