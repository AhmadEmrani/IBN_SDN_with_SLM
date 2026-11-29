"""Integration hooks for the single durable operation runner."""
from sqlalchemy import select
from app.infrastructure.ryu.lab_adapter import LabRyu
from app.policy.persistence.models.resource import ResourceDeployment
from app.policy.persistence.models import PolicyOperation, ScopeReservation
from app.policy.lifecycle.resource_repository import revision_bundle, diamond_neighbors
from app.policy.lifecycle.resource_conflicts import DIAMOND_DPIDS
from app.policy.lifecycle.resource_execution import DiamondExecution, EMPTY


def resource_plan(db, op, policy, revision, old_flows, new_flows):
    dpids = {int(f['dpid']) for f in old_flows + new_flows}
    if not (dpids & DIAMOND_DPIDS):
        return None
    old = revision_bundle(db, policy.applied_revision_id) if old_flows else EMPTY
    new = revision_bundle(db, revision.id) if new_flows else EMPTY
    if old['flows'] != old_flows or new['flows'] != new_flows:
        raise ValueError('committed or requested flow snapshot mismatch')
    if not dpids <= DIAMOND_DPIDS:
        raise ValueError('mixed Diamond and non-Diamond scope unsupported')
    reserved = set(db.scalars(select(ScopeReservation.dpid).where(ScopeReservation.operation_id == op.id)))
    if not DIAMOND_DPIDS <= reserved:
        raise ValueError('operation does not own all physical Diamond reservations')
    # Explicit enable of a previously disabled revision can bind to a new
    # clean epoch, only after positive absence verification. Never auto-rebind
    # a committed active resource or an interrupted operation.
    rebind = op.operation_type == 'enable' and not old_flows and op.status != 'unresolved'
    if rebind:
        new = {**new, 'resources': [{**r, 'epoch': None} for r in new['resources']]}
    return {'old': old, 'new': new, 'neighbors': diamond_neighbors(db, policy.id),
            'repair': op.operation_type == 'reconcile', 'rebind': rebind}


def execute_resource(factory, operation_id, token, plan, *, adapter=None, sleep=None, on_verifying):
    def bind_epoch(epoch):
        with factory.begin() as db:
            op = db.scalar(select(PolicyOperation).where(PolicyOperation.id == operation_id).with_for_update())
            if op is None or op.runner_token != token:
                raise RuntimeError('worker ownership lost')
            for resource in plan['new']['resources']:
                row = db.get(ResourceDeployment, resource['id'])
                if row is None or (row.epoch not in (None, epoch) and not plan['rebind']):
                    raise RuntimeError('resource epoch mismatch')
                row.epoch = epoch
                resource['epoch'] = epoch
    own = adapter is None
    adapter = LabRyu() if own else adapter
    try:
        kw = {'pause': sleep} if sleep is not None else {}
        return DiamondExecution(adapter, **kw).change(**{k: v for k, v in plan.items() if k != 'rebind'}, bind_epoch=bind_epoch, on_verifying=on_verifying)
    finally:
        if own:
            adapter.close()
