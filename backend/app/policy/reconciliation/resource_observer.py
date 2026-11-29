"""Observe entire resource bundles; only confirmed missing-only drift is healable.

The legacy DROP-flow observer remains independent. Findings for resource-backed
policies use distinct kinds so the legacy single-flow repair cannot act on them.
"""
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from app.infrastructure.database.session import SessionLocal
from app.infrastructure.ryu.lab_adapter import LabRyu
from app.policy.domain.fingerprint import sha256_json
from app.policy.lifecycle.resource_execution import DiamondExecution, EMPTY
from app.policy.lifecycle.resource_repository import revision_bundle, diamond_neighbors
from app.policy.lifecycle.resource_conflicts import DIAMOND_DPIDS
from app.policy.persistence.models import PolicyRecord, PolicyOperation, ReconciliationFinding, FlowDeployment, ScopeReservation
from app.policy.persistence.models.resource import ResourceDeployment
from app.policy.persistence.repositories.operation_repository import stage_operation
from app.policy.reconciliation.service import BUSY_STATUSES, _open_find, _policy_signature, _stable

KINDS = ('resource_missing', 'resource_unknown', 'resource_extra')
AUTO_REQUESTER = 'system:resource:auto'


def _utc(value):
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _reserved(db):
    return db.scalar(select(ScopeReservation.dpid).where(ScopeReservation.dpid.in_(DIAMOND_DPIDS)).limit(1)) is not None


def _busy(db, pid):
    return db.scalar(select(PolicyOperation.id).where(PolicyOperation.policy_id == pid,
        PolicyOperation.status.in_(BUSY_STATUSES)).limit(1)) is not None


def _read_plan(factory):
    with factory() as db:
        if _reserved(db):
            return []
        result = []
        for p in db.scalars(select(PolicyRecord)):
            if not _stable(p) or _busy(db, p.id):
                continue
            # A desired revision is always present for resource policies.
            if not p.desired_revision_id:
                continue
            resource = db.scalar(select(ResourceDeployment).where(ResourceDeployment.revision_id == p.desired_revision_id))
            if resource is None:
                continue
            bundle = revision_bundle(db, p.desired_revision_id)
            result.append(dict(pid=p.id, sig=_policy_signature(p), resource_id=resource.id,
                               dpid=resource.dpid, revision=p.desired_revision_id, enabled=p.desired_state == 'enabled',
                               bundle=bundle, neighbors=diamond_neighbors(db, p.id)))
        return result


def _classify(adapter, plan):
    try:
        # Validate the known resource identity, current topology and all actual
        # slots. No missing result is returned for malformed/foreign readings.
        bundle = plan['bundle']
        if not plan['enabled']:
            bundle = {**bundle, 'resources': [{**r, 'epoch': None} for r in bundle['resources']]}
        runner = DiamondExecution(adapter)
        reading = runner.read(old=bundle, new=EMPTY, neighbors=plan['neighbors'], require_neighbors=False)
        if plan['enabled']:
            if bundle['resources'][0]['epoch'] is None:
                return 'resource_unknown', {'reason': 'missing committed epoch'}
            missing = [f for f in bundle['flows'] if not reading.contains_flow(f)]
            absent_resources = [r['spec'] for r in bundle['resources'] if not reading.contains_resource(r)]
            if missing or absent_resources:
                return 'resource_missing', {'missing_flows': missing, 'missing_resources': absent_resources}
            return 'healthy', {'epoch': reading.epoch}
        if not reading.absent(bundle):
            return 'resource_extra', {'reason': 'disabled/deleted revision has observed entries'}
        return 'absent', {'epoch': reading.epoch}
    except Exception as exc:
        return 'resource_unknown', {'reason': f'{type(exc).__name__}: {exc}'[:1000]}


def _save(factory, plan, kind, evidence, now):
    with factory.begin() as db:
        p = db.scalar(select(PolicyRecord).where(PolicyRecord.id == plan['pid']).with_for_update())
        if (p is None or _policy_signature(p) != plan['sig'] or _reserved(db) or _busy(db, p.id)):
            return 'skipped'
        if diamond_neighbors(db, p.id) != plan['neighbors']:
            return 'skipped'
        resource = db.get(ResourceDeployment, plan['resource_id'])
        if resource is None or resource.revision_id != plan['revision']:
            return 'skipped'
        findings = db.scalars(select(ReconciliationFinding).where(
            ReconciliationFinding.policy_id == p.id, ReconciliationFinding.kind.in_(KINDS),
            ReconciliationFinding.resolved_at.is_(None)).with_for_update()).all()
        key = f'{kind}:{resource.id}'
        for f in findings:
            if f.finding_key == key:
                continue
            if kind == 'resource_unknown' and f.kind != 'resource_unknown':
                # Uncertain observations break the consecutive missing streak.
                f.consecutive_count = 0
            else:
                f.resolved_at = now
        confirmed = kind in ('healthy', 'absent', 'resource_unknown')
        if kind in KINDS:
            f = _open_find(db, key=key, kind=kind, dpid=resource.dpid, now=now, policy_id=p.id,
                           evidence={**evidence, 'resource_deployment_id': resource.id, 'revision_id': plan['revision']})
            confirmed = f.consecutive_count >= 2 or kind == 'resource_unknown'
        resource.last_observed_at = now
        resource.observed_snapshot = {'classification': kind, 'confirmed': confirmed, **evidence}
        if confirmed:
            resource.deployment_status = {'healthy': 'installed', 'absent': 'absent', 'resource_unknown': 'unknown',
                                          'resource_missing': 'missing', 'resource_extra': 'extra'}[kind]
        # An aggregate missing observation must never leave the bundle advertised
        # as fully installed. Individual detailed flow states follow evidence.
        for row in db.scalars(select(FlowDeployment).where(FlowDeployment.revision_id == plan['revision'])):
            row.last_observed_at = now
            if kind in ('healthy', 'absent'):
                row.deployment_status = 'installed' if kind == 'healthy' else 'absent'
            elif kind == 'resource_missing' and confirmed:
                row.deployment_status = 'missing' if row.flow_spec in evidence['missing_flows'] else 'installed'
            else:
                row.deployment_status = 'unknown'
        return kind


def observe_resources(*, session_factory=None, adapter=None, now=None):
    factory = session_factory or SessionLocal
    plans = _read_plan(factory)
    if not plans:
        return []
    own = adapter is None
    adapter = LabRyu() if own else adapter
    now = now or datetime.now(timezone.utc)
    try:
        result = []
        for plan in plans:
            kind, evidence = _classify(adapter, plan)
            result.append({'policy_id': plan['pid'], 'state': _save(factory, plan, kind, evidence, now)})
        return result
    finally:
        if own:
            adapter.close()


def stage_resource_repair(*, session_factory=None, now=None, max_age_seconds=45, finding_id=None):
    """Stage at most one repair per fresh confirmed episode through existing Outbox.

    No network mutation here. Worker rechecks the complete bundle and only adds
    missing, known entries. Unknown/modified/extra state is never auto-healed.
    """
    factory = session_factory or SessionLocal
    now = now or datetime.now(timezone.utc)
    try:
        with factory.begin() as db:
            if _reserved(db):
                return None
            query = select(ReconciliationFinding).where(ReconciliationFinding.kind == 'resource_missing',
                ReconciliationFinding.resolved_at.is_(None), ReconciliationFinding.consecutive_count >= 2,
                ReconciliationFinding.confirmed_at.is_not(None)).order_by(ReconciliationFinding.first_seen_at)
            if finding_id:
                query = query.where(ReconciliationFinding.id == finding_id)
            for f in db.scalars(query).all():
                if not timedelta(0) <= _utc(now) - _utc(f.last_seen_at) <= timedelta(seconds=max_age_seconds):
                    continue
                p = db.scalar(select(PolicyRecord).where(PolicyRecord.id == f.policy_id).with_for_update())
                if p is None or not _stable(p) or p.desired_state != 'enabled' or _busy(db, p.id):
                    continue
                f = db.scalar(select(ReconciliationFinding).where(ReconciliationFinding.id == f.id).with_for_update())
                if f.resolved_at or f.consecutive_count < 2:
                    continue
                r = db.get(ResourceDeployment, f.evidence.get('resource_deployment_id'))
                if (r is None or r.policy_id != p.id or r.revision_id != p.applied_revision_id or r.epoch is None
                        or (r.observed_snapshot or {}).get('classification') != 'resource_missing'
                        or not (r.observed_snapshot or {}).get('confirmed')):
                    continue
                key = f'auto:{f.id}'
                if db.scalar(select(PolicyOperation.id).where(PolicyOperation.requester_id == AUTO_REQUESTER,
                        PolicyOperation.idempotency_key == key)):
                    continue
                staged = stage_operation(db, policy_id=p.id, operation_type='reconcile', requester_id=AUTO_REQUESTER,
                    idempotency_key=key, request_payload={'finding_id': f.id}, requested_revision_id=p.applied_revision_id,
                    base_revision_id=p.applied_revision_id, request_hash=sha256_json({'finding_id': f.id, 'revision': r.revision_id}))
                op = staged.operation
                op.requested_state = op.base_desired_state = 'enabled'
                for dpid in sorted(DIAMOND_DPIDS):
                    db.add(ScopeReservation(network_id='diamond', dpid=dpid, operation_id=op.id))
                db.flush()
                return {'policy_id': p.id, 'operation_id': op.id, 'status': op.status}
    except IntegrityError:
        return None  # concurrent reservation / idempotency collision, no actuation
    return None
