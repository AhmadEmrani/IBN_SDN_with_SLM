"""Single durable runner for firewall and typed Diamond flow/resource bundles."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from sqlalchemy import delete, select
from app.infrastructure.database.session import SessionLocal
from app.policy.persistence.models import PolicyOperation, PolicyRecord, PolicyRevision, FlowDeployment, OperationEvent, OutboxEvent, ScopeReservation
from app.policy.lifecycle.deployment_service import apply_change, DeploymentResult
from app.policy.lifecycle.resource_repository import finalize_resources
from app.policy.lifecycle.resource_runner import resource_plan, execute_resource


def _now():
    return datetime.now(timezone.utc)


def _as_utc(value):
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _event(db, op, typ, step, detail=None):
    db.add(OperationEvent(id=str(uuid4()), operation_id=op.id, event_type=typ,
                          step_name=step, attempt_no=op.attempt_count or 1, details=detail or {}))


class OperationBusy(RuntimeError):
    pass


class OperationNotFound(LookupError):
    pass


def _claim(factory, operation_id):
    token = str(uuid4())
    with factory.begin() as db:
        op = db.scalar(select(PolicyOperation).where(PolicyOperation.id == operation_id).with_for_update())
        if op is None:
            raise OperationNotFound(operation_id)
        if op.status in ('succeeded', 'rejected', 'failed'):
            return None, op.status
        if op.status == 'unresolved':
            raise OperationBusy('Unresolved operation requires reconciliation before replay')
        if op.lease_until and _as_utc(op.lease_until) > _now():
            raise OperationBusy('Operation is currently leased to another worker')
        if op.status in ('running', 'verifying'):
            op.status = 'unresolved'
            op.error_code = 'EXPIRED_WORKER_LEASE'
            op.error_message = 'Worker lease expired; inspect network before retry'
            op.runner_token = None
            p = db.get(PolicyRecord, op.policy_id)
            if p:
                p.applied_state = 'unknown'
            _event(db, op, 'operation.unresolved', 'claim', {'reason': 'expired_worker_lease'})
            return None, op.status
        if op.status not in ('pending', 'queued'):
            raise OperationBusy(f'Unexpected operation state {op.status}')
        op.status = 'running'
        op.runner_token = token
        op.lease_until = _now() + timedelta(minutes=5)
        op.attempt_count = (op.attempt_count or 0) + 1
        op.started_at = op.started_at or _now()
        _event(db, op, 'operation.started', 'runner')
    return token, 'running'


def _plan(factory, operation_id, token):
    with factory() as db:
        op = db.get(PolicyOperation, operation_id)
        if op is None or op.runner_token != token:
            raise OperationBusy('Runner token mismatch')
        policy = db.get(PolicyRecord, op.policy_id)
        revision = db.get(PolicyRevision, op.requested_revision_id)
        if policy is None or revision is None or revision.policy_id != policy.id:
            raise RuntimeError('Policy or requested revision missing')
        new_rows = db.scalars(select(FlowDeployment).where(FlowDeployment.revision_id == revision.id)
                              .order_by(FlowDeployment.dpid, FlowDeployment.flow_index)).all()
        old_flows = list(policy.compiled_flows or []) if policy.desired_state == 'enabled' else []
        new_flows = [r.flow_spec for r in new_rows] if op.requested_state == 'enabled' else []
        if op.requested_state == 'enabled' and not new_flows:
            raise RuntimeError('Enabled candidate has no persisted flows')
        if op.operation_type == 'update' and policy.desired_state == 'disabled':
            old_flows, new_flows = [], []
        return {'old': old_flows, 'new': new_flows, 'active_before': policy.desired_state == 'enabled',
                'revision_id': revision.id, 'operation_type': op.operation_type,
                'resource_plan': resource_plan(db, op, policy, revision, old_flows, new_flows)}


def _set_verifying(factory, operation_id, token):
    with factory.begin() as db:
        op = db.scalar(select(PolicyOperation).where(PolicyOperation.id == operation_id).with_for_update())
        if (op is None or op.runner_token != token or op.status not in ('running', 'verifying')
                or not op.lease_until or _as_utc(op.lease_until) <= _now()):
            raise OperationBusy('Worker lease ownership changed or expired')
        first = op.status != 'verifying'
        op.status = 'verifying'
        op.lease_until = _now() + timedelta(minutes=5)
        if first:
            _event(db, op, 'operation.verifying', 'verify')


def _finalize(factory, operation_id, token, result: DeploymentResult):
    with factory.begin() as db:
        op = db.scalar(select(PolicyOperation).where(PolicyOperation.id == operation_id).with_for_update())
        if op is None or op.runner_token != token:
            raise OperationBusy('Cannot finalize without lease ownership')
        policy = db.get(PolicyRecord, op.policy_id)
        revision = db.get(PolicyRevision, op.requested_revision_id)
        if policy is None or revision is None:
            raise RuntimeError('Cannot finalize missing policy or revision')
        op.status = result.status
        op.error_code = result.error_code
        op.error_message = result.detail
        op.runner_token = None
        op.lease_until = None
        if result.status != 'unresolved':
            op.finished_at = _now()
        if result.status == 'succeeded':
            policy.desired_state = op.requested_state
            policy.desired_revision_id = revision.id
            policy.definition = revision.definition
            policy.revision = revision.revision_no
            if op.requested_state == 'enabled':
                new_rows = db.scalars(select(FlowDeployment).where(FlowDeployment.revision_id == revision.id)).all()
                new_flows = [row.flow_spec for row in sorted(new_rows, key=lambda r: (r.dpid, r.flow_index))]
                if not new_flows:
                    raise RuntimeError('Enabled policy has no compiled flows')
                policy.compiled_flows = new_flows
                policy.cookie = int(new_flows[0]['cookie'])
                policy.applied_revision_id = revision.id
                policy.applied_state = 'installed'
                policy.status = 'active'
                for row in new_rows:
                    row.deployment_status = 'installed'
                    row.last_observed_at = _now()
                    row.operation_id = op.id
            else:
                if op.operation_type == 'update':
                    new_rows = db.scalars(select(FlowDeployment).where(FlowDeployment.revision_id == revision.id)
                                          .order_by(FlowDeployment.dpid, FlowDeployment.flow_index)).all()
                    policy.compiled_flows = [r.flow_spec for r in new_rows]
                    if new_rows:
                        policy.cookie = new_rows[0].cookie
                    for row in new_rows:
                        row.deployment_status = 'absent'
                policy.applied_revision_id = None
                policy.applied_state = 'absent'
                policy.status = policy.desired_state
            if op.operation_type in ('update', 'disable', 'delete') and op.base_revision_id:
                if op.operation_type == 'update' or op.requested_state != 'enabled':
                    for row in db.scalars(select(FlowDeployment).where(FlowDeployment.revision_id == op.base_revision_id)):
                        row.deployment_status = 'absent'
                        row.last_observed_at = _now()
            policy.last_error = None
        else:
            policy.last_error = (result.detail or result.error_code or 'Operation failed')[:2000]
            candidate_rows = db.scalars(select(FlowDeployment).where(FlowDeployment.revision_id == revision.id)).all()
            previous_rows = db.scalars(select(FlowDeployment).where(FlowDeployment.revision_id == op.base_revision_id)).all() if op.base_revision_id else []
            if result.status == 'unresolved':
                policy.applied_state = 'unknown'
                for row in {r.id: r for r in candidate_rows + previous_rows}.values():
                    row.deployment_status = 'unknown'
            elif result.compensated is True:
                for row in candidate_rows:
                    if op.base_revision_id != revision.id:
                        row.deployment_status = 'absent'
                        row.last_observed_at = _now()
                for row in previous_rows:
                    if policy.desired_state == 'enabled':
                        row.deployment_status = 'installed'
                        row.last_observed_at = _now()
                # A verified operator recovery may follow expired-worker quarantine.
                policy.applied_state = 'installed' if policy.desired_state == 'enabled' else 'absent'
            if result.status == 'failed' and op.operation_type == 'create':
                policy.status = 'failed'
        finalize_resources(db, op, result)
        _event(db, op, 'operation.' + result.status, 'finalize',
               {'error_code': result.error_code, 'compensated': result.compensated,
                'attempted_network_change': result.attempted_network_change})
        if result.status != 'unresolved':
            db.execute(delete(ScopeReservation).where(ScopeReservation.operation_id == op.id))
            envelope = db.scalar(select(OutboxEvent).where(OutboxEvent.operation_id == op.id))
            if envelope and envelope.dispatch_status == 'pending':
                envelope.dispatch_status = 'delivered'
                envelope.delivered_at = _now()
    return result.status


def run_operation(operation_id: str, *, session_factory=None, adapter=None, sleep=None):
    factory = session_factory or SessionLocal
    token, status = _claim(factory, operation_id)
    if token is None:
        return status
    try:
        from app.policy.safety.gate import execution_gate
        gate = execution_gate(factory, operation_id)
        if not gate.allowed:
            return _finalize(factory, operation_id, token,
                DeploymentResult('failed', gate.code, 'Mandatory safety gate refused network execution', False, False))
        plan = _plan(factory, operation_id, token)
        verify = lambda: _set_verifying(factory, operation_id, token)
        if plan['resource_plan'] is not None:
            outcome = execute_resource(factory, operation_id, token, plan['resource_plan'],
                                       adapter=adapter, sleep=sleep, on_verifying=verify)
        else:
            kw = {}
            if adapter is not None:
                kw['adapter'] = adapter
            if sleep is not None:
                kw['sleep'] = sleep
            outcome = apply_change(old_flows=plan['old'], new_flows=plan['new'],
                                   is_active_before=plan['active_before'], on_verifying=verify, **kw)
    except Exception as exc:
        outcome = DeploymentResult('unresolved', 'WORKER_EXCEPTION', str(exc)[:1000])
    return _finalize(factory, operation_id, token, outcome)
