"""Mandatory Stage 8 safety boundary. There is no lab-mode exemption."""
from dataclasses import dataclass
from contextlib import contextmanager
from threading import Lock
from sqlalchemy import select,text
from app.policy.domain.fingerprint import sha256_json
from app.policy.persistence.models.workflow import IntentWorkflow, IntentCandidate, IntentApproval
from app.policy.persistence.models import PolicyOperation, PolicyRecord, PolicyRevision, FlowDeployment, ResourceDeployment, ScopeReservation
from app.policy.domain.policy_contract import parse_policy, compile_definition
from app.policy.safety.transport import TwinClient, SafetyRefused, GuardedAdapter, bundle_changes, EMPTY, report_summary


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    code: str


def mode():
    # Retain this query for older clients; configuration cannot disable safety.
    return 'required'


def workflow_gate(execution_mode):
    # Readiness is NOT deployment authorization. Actual validation occurs below.
    return GateDecision(execution_mode in ('human_approval','full_automation'), 'VALIDATION_REQUIRED')


def checked_revision(db,revision_id,policy_id):
    rev=db.get(PolicyRevision,revision_id)
    if rev is None or rev.policy_id!=policy_id or sha256_json(rev.definition)!=rev.definition_hash:
        raise SafetyRefused('REVISION_INTEGRITY_MISMATCH')
    rows=db.scalars(select(FlowDeployment).where(FlowDeployment.revision_id==rev.id).order_by(FlowDeployment.dpid,FlowDeployment.flow_index)).all()
    resource=db.scalar(select(ResourceDeployment).where(ResourceDeployment.revision_id==rev.id))
    if not rows or any(r.policy_id!=policy_id or r.flow_hash!=sha256_json(r.flow_spec) or r.cookie!=r.flow_spec['cookie'] or r.dpid!=r.flow_spec['dpid'] for r in rows):
        raise SafetyRefused('APPROVED_FLOW_MISMATCH')
    expected,flows=compile_definition(parse_policy(rev.definition),rows[0].cookie,resource.resource_id if resource else 1)
    if flows!=[r.flow_spec for r in rows]:raise SafetyRefused('APPROVED_FLOW_MISMATCH')
    if (expected is None)!=(resource is None):raise SafetyRefused('APPROVED_RESOURCE_MISMATCH')
    if resource and (resource.policy_id!=policy_id or resource.kind!=expected['kind'] or resource.resource_spec!=expected['spec'] or resource.resource_hash!=sha256_json(resource.resource_spec) or resource.resource_id!=resource.resource_spec[resource.kind+'_id'] or resource.dpid!=resource.resource_spec['dpid']):raise SafetyRefused('APPROVED_RESOURCE_MISMATCH')
    return rev,{'flows':flows,'resources':[expected] if expected else []}


def authorization(db,op,rev):
    wf=db.scalar(select(IntentWorkflow).where(IntentWorkflow.operation_id==op.id))
    if wf is None:return None # direct API still requires the exact Twin report
    candidate=db.scalar(select(IntentCandidate).where(IntentCandidate.intent_id==wf.id))
    if candidate is None:raise SafetyRefused('CANDIDATE_MISSING')
    approval=db.scalar(select(IntentApproval).where(IntentApproval.candidate_id==candidate.id))
    if (not approval or approval.decision!='approved' or approval.candidate_hash!=candidate.candidate_hash
        or approval.operator_id!=(wf.requester_id if wf.execution_mode=='human_approval' else 'system:automation')
        or wf.execution_mode not in ('human_approval','full_automation') or wf.policy_id!=op.policy_id
        or wf.status!='submitted' or op.operation_type!='create' or op.requested_state!='enabled'
        or sha256_json(candidate.definition)!=candidate.candidate_hash):raise SafetyRefused('APPROVAL_INVALID')
    definition={**rev.definition,'policy':{**rev.definition['policy'],'id':None}}
    if sha256_json(definition)!=candidate.candidate_hash:raise SafetyRefused('APPROVED_REVISION_MISMATCH')
    evidence=candidate.preview.get('validation') or {}
    if evidence.get('decision')!='PASS' or evidence.get('purpose')!='preview' or evidence.get('candidate_hash')!=candidate.candidate_hash or evidence.get('definition_hash')!=candidate.candidate_hash:raise SafetyRefused('CANDIDATE_VALIDATION_MISSING')
    return candidate.candidate_hash


def execution_gate(factory,operation_id):
    """Local integrity preflight for old callers; never by itself authorizes IO."""
    try:
        with factory() as db:
            op=db.get(PolicyOperation,operation_id)
            if op is None:raise SafetyRefused('OPERATION_MISSING')
            rev,_=checked_revision(db,op.requested_revision_id,op.policy_id)
            authorization(db,op,rev)
        return GateDecision(False,'EXACT_TWIN_VALIDATION_REQUIRED')
    except (SafetyRefused,ValueError,TypeError,KeyError) as exc:
        return GateDecision(False,getattr(exc,'code','INVALID_EXECUTION_PLAN'))


def bound_plan(factory,operation_id,token,plan):
    """Recompute both revisions and compare the actual runner plan, not placeholders."""
    with factory() as db:
        op=db.get(PolicyOperation,operation_id)
        if not op or op.runner_token!=token or op.status not in ('running','verifying'):raise SafetyRefused('WORKER_OWNERSHIP_LOST')
        policy=db.get(PolicyRecord,op.policy_id)
        if not policy or policy.applied_state=='unknown' and op.operation_type!='create':raise SafetyRefused('PRIOR_POLICY_STATE_UNKNOWN')
        if op.operation_type not in ('create','update','enable','disable','delete','reconcile') or op.requested_state not in ('enabled','disabled','deleted') or plan['revision_id']!=op.requested_revision_id or plan['operation_type']!=op.operation_type:raise SafetyRefused('OPERATION_BINDING_MISMATCH')
        if op.operation_type!='create' and (op.base_desired_state!=policy.desired_state or op.base_revision_id!=policy.applied_revision_id):raise SafetyRefused('BASE_REVISION_CHANGED')
        rev,requested=checked_revision(db,op.requested_revision_id,op.policy_id)
        candidate_hash=authorization(db,op,rev)
        old=EMPTY;new=requested if op.requested_state=='enabled' else EMPTY
        if policy.desired_state=='enabled':
            oldrev,old=checked_revision(db,policy.applied_revision_id,policy.id)
            if oldrev.id!=policy.desired_revision_id or policy.compiled_flows!=old['flows']:raise SafetyRefused('COMMITTED_REVISION_MISMATCH')
            if oldrev.definition['scope']['network_id']!=rev.definition['scope']['network_id']:raise SafetyRefused('CROSS_NETWORK_TRANSITION')
        if op.operation_type=='update' and policy.desired_state=='disabled':new=EMPTY
        if old['flows']!=plan['old'] or new['flows']!=plan['new']:raise SafetyRefused('RUNNER_FLOW_PLAN_MISMATCH')
        if plan['resource_plan'] is not None:
            def plain(b):return {'flows':b['flows'],'resources':[{'kind':r['kind'],'spec':r['spec']} for r in b['resources']]}
            if plain(plan['resource_plan']['old'])!=old or plain(plan['resource_plan']['new'])!=new:raise SafetyRefused('RUNNER_RESOURCE_PLAN_MISMATCH')
        elif old['resources'] or new['resources']:raise SafetyRefused('RESOURCE_EXECUTOR_MISSING')
        unresolved=db.scalar(select(ScopeReservation.operation_id).join(PolicyOperation,PolicyOperation.id==ScopeReservation.operation_id).where(ScopeReservation.network_id==rev.definition['scope']['network_id'],PolicyOperation.status=='unresolved',PolicyOperation.id!=op.id).limit(1))
        if unresolved:raise SafetyRefused('UNRESOLVED_NETWORK_OPERATION')
        reserved=set(db.scalars(select(ScopeReservation.dpid).where(ScopeReservation.operation_id==op.id)))
        if not {int(f['dpid']) for f in old['flows']+new['flows']}<=reserved:raise SafetyRefused('MISSING_SCOPE_RESERVATION')
        changes=bundle_changes(EMPTY if op.operation_type=='reconcile' else old,new)
        return {'definition':rev.definition,'changes':changes,'operation_id':op.id,'revision_id':rev.id,'operation_type':op.operation_type,'candidate_hash':candidate_hash}


# A global managed-writer lock is intentionally conservative: changes on
# disjoint DPIDs can still interact via paths or global constraints.
_LOCAL_LOCK=Lock()
@contextmanager
def execution_lock(factory):
    with factory() as db:engine=db.get_bind()
    if engine.dialect.name=='postgresql':
        with engine.connect() as conn:
            acquired=conn.execute(text('SELECT pg_try_advisory_lock(811078247)')).scalar_one();conn.commit()
            if not acquired:raise SafetyRefused('MANAGED_WRITER_BUSY')
            try:yield
            finally:
                try:conn.execute(text('SELECT pg_advisory_unlock(811078247)'));conn.commit()
                except Exception:conn.invalidate()
    else:
        if not _LOCAL_LOCK.acquire(blocking=False):raise SafetyRefused('MANAGED_WRITER_BUSY')
        try:yield
        finally:_LOCAL_LOCK.release()


def candidate_validation(definition,intent_id,candidate_hash):
    # These are reserved *only in the replica*. The durable runner compiles
    # again from its actual persisted IDs and obtains a different report.
    policy=parse_policy(definition)
    resource,flows=compile_definition(policy,0x7ffe000000000001,0x70000001)
    changes=bundle_changes(EMPTY,{'flows':flows,'resources':[resource] if resource else []})
    return report_summary(TwinClient().validate(definition,changes,intent_id,intent_id,'create',candidate_hash=candidate_hash,purpose='preview'))
