"""Read-side resource and bundle verification for existing policy query routes."""
from sqlalchemy import select
from app.infrastructure.ryu.lab_adapter import LabRyu
from app.policy.lifecycle.resource_execution import DiamondExecution, EMPTY
from app.policy.lifecycle.resource_repository import revision_bundle, diamond_neighbors
from app.policy.persistence.models.resource import ResourceDeployment


def resource_rows(db, pid):
    return db.scalars(select(ResourceDeployment).where(ResourceDeployment.policy_id == pid)
                      .order_by(ResourceDeployment.resource_id)).all()


def present_resource(row):
    return {'id': row.id, 'revision_id': row.revision_id, 'dpid': row.dpid, 'kind': row.kind,
            'resource_id': row.resource_id, 'resource_spec': row.resource_spec, 'epoch': row.epoch,
            'deployment_status': row.deployment_status, 'last_observed_at': row.last_observed_at,
            'observed_snapshot': row.observed_snapshot}


def resource_status(db, row):
    adapter = LabRyu()
    basic = {'id': row.id, 'desired_state': row.desired_state, 'applied_state': row.applied_state}
    try:
        bundle = revision_bundle(db, row.desired_revision_id)
        if row.desired_state != 'enabled':
            bundle = {**bundle, 'resources': [{**r, 'epoch': None} for r in bundle['resources']]}
        reading = DiamondExecution(adapter).read(old=bundle, new=EMPTY, neighbors=diamond_neighbors(db, row.id),
                                                 require_neighbors=False)
        active = row.desired_state == 'enabled'
        return {**basic, 'in_sync': reading.complete(bundle) if active else reading.absent(bundle),
                'expected': len(bundle['flows']) if active else 0,
                'observed': sum(reading.contains_flow(f) for f in bundle['flows']),
                'resources_expected': len(bundle['resources']) if active else 0,
                'resources_observed': sum(reading.contains_resource(r) for r in bundle['resources']),
                'epoch': reading.epoch}
    except Exception as exc:
        return {**basic, 'in_sync': None, 'reason': f'{type(exc).__name__}: {exc}'[:500]}
    finally:
        adapter.close()
