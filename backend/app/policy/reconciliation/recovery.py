"""Expired-worker quarantine and explicitly operator-confirmed readback recovery.

No automatic replay. Recovery never issues FlowMod/MeterMod/GroupMod.
"""
from datetime import datetime, timezone
from uuid import uuid4
from sqlalchemy import select
from app.infrastructure.database.session import SessionLocal
from app.infrastructure.ryu.lab_adapter import LabRyu
from app.policy.persistence.models import PolicyOperation, PolicyRecord, ScopeReservation
from app.policy.lifecycle.execution_service import _event, _plan, _finalize, _as_utc, OperationBusy
from app.policy.lifecycle.resource_execution import DiamondExecution
from app.policy.lifecycle.resource_conflicts import DIAMOND_DPIDS
from app.policy.lifecycle.deployment_service import DeploymentResult


def quarantine_expired(*, session_factory=None, now=None):
    factory = session_factory or SessionLocal
    now = now or datetime.now(timezone.utc)
    with factory.begin() as db:
        rows = db.scalars(select(PolicyOperation).where(PolicyOperation.status.in_(['running','verifying']),
            PolicyOperation.lease_until < now).with_for_update(skip_locked=True)).all()
        for op in rows:
            op.status = 'unresolved'
            op.error_code = 'EXPIRED_WORKER_LEASE'
            op.error_message = 'Worker expired; do not replay; inspect with worker stopped'
            op.runner_token = None
            p = db.get(PolicyRecord, op.policy_id)
            if p is not None:
                p.applied_state = 'unknown'
            _event(db, op, 'operation.unresolved', 'lease_monitor', {'reason': 'expired_worker_lease'})
        return len(rows)


def recover(operation_id, *, confirm_worker_stopped=False, session_factory=None, adapter=None, sleep=None):
    if not confirm_worker_stopped:
        raise OperationBusy('Stop policy API, dispatcher and reconciler before explicit recovery')
    factory = session_factory or SessionLocal
    token = str(uuid4())
    # Reserve recovery ownership for a bounded observation; still unresolved.
    with factory.begin() as db:
        op = db.scalar(select(PolicyOperation).where(PolicyOperation.id == operation_id).with_for_update())
        if op is None or op.status != 'unresolved':
            raise OperationBusy('Only unresolved operations can be recovered')
        if op.runner_token and op.lease_until and _as_utc(op.lease_until) > datetime.now(timezone.utc):
            raise OperationBusy('Another recovery or worker lease is active')
        reserved = set(db.scalars(select(ScopeReservation.dpid).where(ScopeReservation.operation_id == op.id)))
        if not DIAMOND_DPIDS <= reserved:
            raise OperationBusy('Only Diamond resource operations with intact reservations are supported')
        from datetime import timedelta
        op.runner_token = token
        op.lease_until = datetime.now(timezone.utc) + timedelta(minutes=5)
    own = adapter is None
    adapter = LabRyu() if own else adapter
    try:
        plan = _plan(factory, operation_id, token)['resource_plan']
        if plan is None:
            raise OperationBusy('No resource transition to inspect')
        old, new, neighbors = plan['old'], plan['new'], plan['neighbors']
        # Any resource present must belong to a revision previously bound to this epoch.
        runner = DiamondExecution(adapter, **({'pause': sleep} if sleep else {}))
        args = dict(old=old, new=new, neighbors=neighbors)
        reading = runner.wait(lambda _: True, **args)
        new_bound = all(r['epoch'] == reading.epoch for r in new['resources'])
        old_bound = all(r['epoch'] == reading.epoch for r in old['resources'])
        if new_bound and reading.complete(new) and (plan['repair'] or reading.absent(old)):
            runner.wait(lambda r: r.complete(new) and (plan['repair'] or r.absent(old)), **args)
            result = DeploymentResult('succeeded', detail='operator verified requested state')
        elif not plan['repair'] and old_bound and reading.complete(old) and reading.absent(new):
            runner.wait(lambda r: r.complete(old) and r.absent(new), **args)
            result = DeploymentResult('failed', 'RECOVERED_PRIOR_STATE', 'operator verified prior state', True)
        else:
            raise OperationBusy('Partial or ambiguous state; reservations retained, no automatic replay')
        return _finalize(factory, operation_id, token, result)
    finally:
        if own:
            adapter.close()
        with factory.begin() as db:
            op = db.get(PolicyOperation, operation_id)
            if op and op.status == 'unresolved' and op.runner_token == token:
                op.runner_token = None
                op.lease_until = None
