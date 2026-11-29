"""Resource deployment persistence, using the same revision and transaction."""
from datetime import datetime, timezone
from uuid import uuid4
from sqlalchemy import select, func
from app.policy.domain.fingerprint import sha256_json
from app.policy.domain.policy_contract import compile_definition, is_resource, parse_policy
from app.policy.persistence.models.resource import ResourceDeployment
from app.policy.persistence.models import FlowDeployment, PolicyRecord, PolicyRevision
from app.policy.lifecycle.resource_conflicts import DIAMOND_DPIDS


def allocate(db, policy, cookie):
    if not is_resource(policy):
        return compile_definition(policy, cookie)
    # All four Diamond DPIDs must be reserved by the caller before allocation.
    kind = 'meter' if policy.policy.type == 'rate_limit' else 'group'
    dpid = int(policy.scope.switches[0])
    greatest = db.scalar(select(func.max(ResourceDeployment.resource_id)).where(
        ResourceDeployment.dpid == dpid, ResourceDeployment.kind == kind)) or 99
    if greatest >= 999:
        raise ValueError('durable resource ID pool exhausted; no automatic ID reuse')
    return compile_definition(policy, cookie, greatest + 1)


def store_resource(db, record, revision, resource):
    if resource is None:
        return
    kind, spec = resource['kind'], resource['spec']
    db.add(ResourceDeployment(id=str(uuid4()), policy_id=record.id, revision_id=revision.id,
                              dpid=spec['dpid'], kind=kind, resource_id=spec[f'{kind}_id'],
                              resource_spec=spec, resource_hash=sha256_json(spec)))


def revision_bundle(db, revision_id):
    if not revision_id:
        return {'flows': [], 'resources': []}
    rev = db.get(PolicyRevision, revision_id)
    if rev is None:
        raise ValueError('revision missing')
    rows = db.scalars(select(FlowDeployment).where(FlowDeployment.revision_id == revision_id)
                      .order_by(FlowDeployment.dpid, FlowDeployment.flow_index)).all()
    res = db.scalar(select(ResourceDeployment).where(ResourceDeployment.revision_id == revision_id))
    flows = [r.flow_spec for r in rows]
    policy = parse_policy(rev.definition)
    if not is_resource(policy):
        if res is not None:
            raise ValueError('firewall revision has resource')
        return {'flows': flows, 'resources': []}
    if not rows or res is None or res.policy_id != rev.policy_id:
        raise ValueError('resource revision incomplete')
    if any(r.policy_id != rev.policy_id or sha256_json(r.flow_spec) != r.flow_hash
           or r.cookie != r.flow_spec['cookie'] or r.dpid != r.flow_spec['dpid'] for r in rows):
        raise ValueError('flow ownership or hash mismatch')
    expected, compiled = compile_definition(policy, rows[0].cookie, res.resource_id)
    if (expected['kind'] != res.kind or expected['spec'] != res.resource_spec or compiled != flows
            or res.dpid != res.resource_spec['dpid'] or sha256_json(res.resource_spec) != res.resource_hash
            or res.resource_id != res.resource_spec[f'{res.kind}_id'] or sha256_json(rev.definition) != rev.definition_hash):
        raise ValueError('stored resource plan differs from typed revision')
    return {'flows': flows, 'resources': [{'id': res.id, 'kind': res.kind, 'spec': res.resource_spec, 'epoch': res.epoch}]}


def diamond_neighbors(db, policy_id):
    result = {'flows': [], 'resources': []}
    for p in db.scalars(select(PolicyRecord).where(PolicyRecord.id != policy_id, PolicyRecord.desired_state == 'enabled')):
        definition = parse_policy(p.definition)
        if not (set(map(int, definition.scope.switches)) & DIAMOND_DPIDS):
            continue
        if p.applied_state != 'installed' or p.applied_revision_id != p.desired_revision_id:
            raise ValueError('another Diamond policy has uncertain state')
        bundle = revision_bundle(db, p.applied_revision_id)
        result['flows'].extend(f for f in bundle['flows'] if f['dpid'] in DIAMOND_DPIDS)
        result['resources'].extend(bundle['resources'])
    return result


def finalize_resources(db, op, result):
    now = datetime.now(timezone.utc)
    rows = db.scalars(select(ResourceDeployment).where(ResourceDeployment.revision_id.in_(
        {r for r in (op.requested_revision_id, op.base_revision_id) if r}))).all()
    for row in rows:
        if result.status == 'succeeded':
            row.deployment_status = ('installed' if op.requested_state == 'enabled' and row.revision_id == op.requested_revision_id else 'absent')
        elif result.status == 'unresolved':
            row.deployment_status = 'unknown'
        elif result.compensated:
            row.deployment_status = ('installed' if op.base_desired_state == 'enabled' and row.revision_id == op.base_revision_id else 'absent')
        else:
            continue
        row.last_observed_at = now
        row.observed_snapshot = {'classification': row.deployment_status, 'operation_id': op.id}
