"""Bind authorization to the claimed operation and the actual adapter writes."""
from app.policy.safety.gate import bound_plan
from app.policy.safety.transport import TwinClient,GuardedAdapter,SafetyRefused,report_summary
from app.policy.lifecycle.deployment_service import DeploymentResult
from app.infrastructure.ryu.lab_adapter import LabRyu
from app.infrastructure.ryu import ryu_adapter


def guarded_execute(factory,operation_id,token,plan,*,adapter,sleep,verify,audit):
    """Only called by the durable runner under its exclusive writer lock."""
    from app.policy.lifecycle.resource_runner import execute_resource
    from app.policy.lifecycle.deployment_service import apply_change
    guard=None;own=None;report=None
    try:
        binding=bound_plan(factory,operation_id,token,plan)
        if not binding['changes']:
            audit('safety.no_network_change',{'reason':'empty_verified_transition'})
            return DeploymentResult('succeeded')
        client=TwinClient()
        audit('safety.validation_started',{'operation_id':operation_id})
        report=client.validate(**binding)
        audit('safety.validation_result',report_summary(report))
        if report['result']['decision']!='PASS':raise SafetyRefused('TWIN_VALIDATION_'+report['result']['decision'])
        # Re-read DB and compare exactly after the potentially long validation.
        if bound_plan(factory,operation_id,token,plan)!=binding:raise SafetyRefused('PLAN_CHANGED_DURING_VALIDATION')
        verify()
        fence=client.acquire(report)
        actual=adapter
        if actual is None:
            if plan['resource_plan'] is not None:own=actual=LabRyu()
            else:actual=ryu_adapter
        guard=GuardedAdapter(actual,client,fence,verify)
        audit('safety.execution_fence_acquired',{'validation_id':report['id'],'plan_hash':report['request']['binding']['plan_hash']})
        if plan['resource_plan'] is not None:
            result=execute_resource(factory,operation_id,token,plan['resource_plan'],adapter=guard,sleep=sleep,on_verifying=verify)
        else:
            kw={'sleep':sleep} if sleep is not None else {}
            result=apply_change(old_flows=plan['old'],new_flows=plan['new'],is_active_before=plan['active_before'],adapter=guard,on_verifying=verify,**kw)
        if result.status=='succeeded':
            guard.finish()
            audit('safety.post_deployment_verified',{'validation_id':report['id']})
        elif result.compensated:
            guard.finish(rolled_back=True)
            audit('safety.rollback_verified',{'validation_id':report['id']})
        return result
    except SafetyRefused as exc:
        audit('safety.execution_refused',{'reason':exc.code,'detail':exc.detail[:500]})
        return DeploymentResult('unresolved' if guard and guard.attempted else 'failed',exc.code,exc.detail[:1000],False,bool(guard and guard.attempted))
    except Exception as exc:
        audit('safety.execution_error',{'reason':type(exc).__name__})
        return DeploymentResult('unresolved' if guard and guard.attempted else 'failed','SAFETY_EXECUTION_ERROR',str(exc)[:1000],False,bool(guard and guard.attempted))
    finally:
        if guard:guard.release()
        if own:own.close()


def guarded_legacy_repair(factory,operation_id,token,flow,adapter,verify):
    """The Stage 4B one-flow path is also a real managed writer."""
    from sqlalchemy import select
    from uuid import uuid4
    from app.policy.persistence.models import PolicyOperation,PolicyRecord,ScopeReservation,OperationEvent
    from app.policy.safety.gate import checked_revision
    from app.policy.safety.transport import bundle_changes,EMPTY
    with factory() as db:
        op=db.get(PolicyOperation,operation_id);policy=db.get(PolicyRecord,op.policy_id) if op else None
        if not op or not policy or op.runner_token!=token or op.operation_type!='reconcile' or policy.applied_revision_id!=op.requested_revision_id or policy.desired_revision_id!=op.requested_revision_id:raise SafetyRefused('REPAIR_BINDING_MISMATCH')
        rev,bundle=checked_revision(db,op.requested_revision_id,op.policy_id)
        if flow not in bundle['flows'] or bundle['resources']:raise SafetyRefused('REPAIR_FLOW_MISMATCH')
        if db.scalar(select(ScopeReservation.operation_id).where(ScopeReservation.dpid==flow['dpid']))!=op.id:raise SafetyRefused('REPAIR_RESERVATION_MISSING')
        definition=rev.definition;revision_id=rev.id
    client=TwinClient();changes=bundle_changes(EMPTY,{'flows':[flow],'resources':[]})
    report=client.validate(definition,changes,operation_id,revision_id,'repair')
    with factory.begin() as db:
        op=db.get(PolicyOperation,operation_id)
        if not op or op.runner_token!=token:raise SafetyRefused('REPAIR_OWNERSHIP_LOST')
        db.add(OperationEvent(id=str(uuid4()),operation_id=op.id,event_type='safety.validation_result',step_name='safety',attempt_no=op.attempt_count or 1,details=report_summary(report)))
    if report['result']['decision']!='PASS':raise SafetyRefused('TWIN_VALIDATION_'+report['result']['decision'])
    verify();return GuardedAdapter(adapter,client,client.acquire(report),verify)
