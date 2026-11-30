"""Transactional submission for all supported policy types; never accesses SDN."""
from __future__ import annotations
from dataclasses import dataclass
import logging
from uuid import uuid4, uuid5, NAMESPACE_URL
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from app.infrastructure.database.session import SessionLocal
from app.policy.domain.fingerprint import sha256_json
from app.policy.domain.policy_contract import PolicyDefinition, parse_policy
from app.policy.persistence.models import PolicyRecord, PolicyOperation, PolicyRevision, FlowDeployment, ScopeReservation
from app.policy.persistence.repositories.operation_repository import stage_operation, IdempotencyPayloadMismatch
from app.policy.lifecycle.resource_conflicts import conflicts, physical_scope, DIAMOND_DPIDS
from app.policy.lifecycle.resource_repository import allocate, store_resource
from app.policy.domain.cookies import new_cookie

logger = logging.getLogger(__name__)
BUSY = ('pending', 'queued', 'running', 'verifying', 'unresolved')
PREFIXES = {'firewall': 'FW', 'rate_limit': 'RL', 'load_profile': 'LP'}


class SubmissionError(ValueError):
    def __init__(self, message: str, http_status: int = 409):
        self.http_status = http_status
        super().__init__(message)


@dataclass(frozen=True)
class Submitted:
    policy_id: str
    operation_id: str
    status: str
    created: bool

    def as_dict(self):
        return {'policy_id': self.policy_id, 'operation_id': self.operation_id,
                'status': self.status, 'status_url': f'/api/v1/operations/{self.operation_id}',
                'created': self.created}


def _fingerprint(kind, target, payload, expected_revision):
    return sha256_json({'operation_type': kind, 'route_target': target, 'payload': payload,
                        'expected_revision': expected_revision})


def _replay(db, *, requester, key, fingerprint):
    op = db.scalar(select(PolicyOperation).where(PolicyOperation.requester_id == requester,
                                                  PolicyOperation.idempotency_key == key))
    if op is None:
        return None
    if op.request_hash != fingerprint:
        raise SubmissionError('Idempotency-Key reused with a different request payload', 409)
    return Submitted(op.policy_id, op.id, op.status, False)


def _reserve(db, *, operation_id, scope_pairs):
    if not scope_pairs:
        raise SubmissionError('Missing switch scope', 422)
    # Collapse aliases in an old/new scope union. The DB unique physical DPID
    # index also serializes independent submissions with different network IDs.
    by_dpid = {}
    for net, dpid in sorted(scope_pairs):
        by_dpid.setdefault(dpid, net)
    for dpid, net in sorted(by_dpid.items()):
        db.add(ScopeReservation(network_id=net, dpid=dpid, operation_id=operation_id))
    db.flush()


def _scope_from_policy(policy):
    dpids = set(map(int, policy.scope.switches))
    if dpids & DIAMOND_DPIDS and not dpids <= DIAMOND_DPIDS:
        raise SubmissionError('Mixed Diamond and non-Diamond scope unsupported', 422)
    if dpids & DIAMOND_DPIDS and policy.scope.network_id != 'diamond':
        raise SubmissionError('Diamond datapaths require network_id=diamond', 422)
    return physical_scope(policy)


def _check_conflict(db, candidate, *, exclude_id=None):
    rows = db.scalars(select(PolicyRecord).where(PolicyRecord.desired_state == 'enabled',
                                               PolicyRecord.id != (exclude_id or ''))).all()
    for existing in rows:
        if existing.status == 'deleted':
            continue
        try:
            other = parse_policy(existing.definition)
            overlap = conflicts(candidate, other)
        except ValueError as exc:
            raise SubmissionError(f'Existing policy {existing.id} invalid; inspect before continuing') from exc
        if overlap:
            raise SubmissionError(f'Overlapping enabled policy: {existing.id}')


def _store_flows(db, *, record, revision, flows):
    indices = {}
    for flow in flows:
        dpid = int(flow['dpid'])
        index = indices.get(dpid, 0)
        indices[dpid] = index + 1
        db.add(FlowDeployment(id=str(uuid4()), policy_id=record.id, revision_id=revision.id,
                              dpid=dpid, flow_index=index, cookie=int(flow['cookie']),
                              flow_spec=flow, flow_hash=sha256_json(flow), deployment_status='unknown'))


def _store_bundle(db, record, revision, policy, cookie):
    try:
        resource, flows = allocate(db, policy, cookie)
    except ValueError as exc:
        raise SubmissionError(str(exc), 422) from exc
    _store_flows(db, record=record, revision=revision, flows=flows)
    store_resource(db, record, revision, resource)


def _revision(db, record, policy, revision_no):
    normalized = policy.model_dump(mode='json')
    row = PolicyRevision(id=str(uuid4()), policy_id=record.id, revision_no=revision_no,
                         definition=normalized, definition_hash=sha256_json(normalized),
                         source=policy.metadata.source, intent_id=policy.metadata.intent_id)
    db.add(row)
    db.flush()
    return row


def _create_inner(db, policy, *, requester, key, fp):
    replay = _replay(db, requester=requester, key=key, fingerprint=fp)
    if replay:
        return replay
    pid = policy.policy.id or f'{PREFIXES[policy.policy.type]}-{uuid5(NAMESPACE_URL, requester + "|" + key).hex[:12]}'
    if db.get(PolicyRecord, pid):
        raise SubmissionError(f'Policy already exists: {pid}')
    canonical = policy.model_copy(deep=True)
    canonical.policy.id = pid
    scope = _scope_from_policy(canonical)
    cookie = new_cookie()
    record = PolicyRecord(id=pid, revision=1, cookie=cookie, definition=canonical.model_dump(mode='json'),
                          compiled_flows=[], status='pending', desired_state='disabled', applied_state='unknown')
    db.add(record)
    db.flush()
    rev = _revision(db, record, canonical, 1)
    record.desired_revision_id = rev.id
    staged = stage_operation(db, policy_id=pid, operation_type='create', requester_id=requester,
                             idempotency_key=key, request_payload=policy.model_dump(mode='json'),
                             requested_revision_id=rev.id, request_hash=fp)
    staged.operation.requested_state = 'enabled'
    staged.operation.base_desired_state = None
    _reserve(db, operation_id=staged.operation.id, scope_pairs=scope)
    _check_conflict(db, canonical, exclude_id=pid)
    _store_bundle(db, record, rev, canonical, cookie)
    return Submitted(pid, staged.operation.id, staged.operation.status, True)


def _change_inner(db, *, kind, policy_id, policy, expected_revision, requester, key, fp):
    replay = _replay(db, requester=requester, key=key, fingerprint=fp)
    if replay:
        return replay
    record = db.scalar(select(PolicyRecord).where(PolicyRecord.id == policy_id).with_for_update())
    if record is None:
        raise SubmissionError('Policy not found', 404)
    if record.desired_state == 'deleted' or record.status == 'deleted':
        raise SubmissionError('Policy has been deleted')
    if db.scalar(select(PolicyOperation.id).where(PolicyOperation.policy_id == policy_id,
                                                PolicyOperation.status.in_(BUSY)).limit(1)):
        raise SubmissionError('Policy has a pending or unresolved operation')
    if kind == 'update':
        if expected_revision is None:
            raise SubmissionError('If-Match revision header required', 428)
        if record.revision != expected_revision:
            raise SubmissionError('Revision mismatch (If-Match)', 412)
        if policy is None:
            raise SubmissionError('Update body required', 422)
        if policy.policy.id not in (None, policy_id):
            raise SubmissionError('Body policy.id must match route policy_id', 422)
    if kind == 'enable' and record.desired_state == 'enabled':
        raise SubmissionError('Policy already enabled')
    if kind == 'disable' and record.desired_state == 'disabled':
        raise SubmissionError('Policy already disabled')
    try:
        old_def = parse_policy(record.definition)
    except ValueError as exc:
        raise SubmissionError('Committed policy definition invalid; inspect before continuing') from exc
    candidate = policy.model_copy(deep=True) if policy is not None else old_def.model_copy(deep=True)
    candidate.policy.id = policy_id
    if candidate.policy.type != old_def.policy.type:
        raise SubmissionError('Policy capability cannot change; delete and create instead', 422)
    target_scope = _scope_from_policy(candidate) | _scope_from_policy(old_def)
    all_dpids = {dpid for _, dpid in target_scope}
    if all_dpids & DIAMOND_DPIDS and not all_dpids <= DIAMOND_DPIDS:
        raise SubmissionError('Cannot move a revision across topology families', 422)
    new_rev = None
    if kind == 'update':
        if sha256_json(candidate.model_dump(mode='json')) == sha256_json(old_def.model_dump(mode='json')):
            raise SubmissionError('New definition is identical to current definition')
        latest = db.scalar(select(func.max(PolicyRevision.revision_no)).where(PolicyRevision.policy_id == policy_id)) or 0
        new_rev = _revision(db, record, candidate, latest + 1)
    requested_revision = new_rev.id if new_rev else record.desired_revision_id
    if not requested_revision:
        raise SubmissionError('Policy has no revision; repair foundation records before changing')
    staged = stage_operation(db, policy_id=policy_id, operation_type=kind, requester_id=requester,
                             idempotency_key=key, request_payload=policy.model_dump(mode='json') if policy is not None else {},
                             requested_revision_id=requested_revision, base_revision_id=record.applied_revision_id,
                             request_hash=fp)
    op = staged.operation
    op.base_desired_state = record.desired_state
    op.requested_state = {'enable': 'enabled', 'disable': 'disabled', 'delete': 'deleted'}.get(kind, record.desired_state)
    _reserve(db, operation_id=op.id, scope_pairs=target_scope)
    # Check AFTER reservation, closing the original update/enable conflict race.
    if kind in {'update', 'enable'} and op.requested_state == 'enabled':
        _check_conflict(db, candidate, exclude_id=policy_id)
    if new_rev:
        _store_bundle(db, record, new_rev, candidate, new_cookie())
    return Submitted(policy_id, op.id, op.status, True)


def stage_create_in_transaction(db, policy, *, requester: str, key: str) -> Submitted:
    """Stage a validated create in a caller-owned transaction; no network IO."""
    if not (requester and key) or len(requester) > 128 or len(key) > 160:
        raise SubmissionError('Valid requester and key required', 422)
    policy = parse_policy(policy.model_dump(mode='json'))
    return _create_inner(db, policy, requester=requester, key=key,
                         fp=_fingerprint('create', None, policy.model_dump(mode='json'), None))


def submit(kind: str, *, requester: str, key: str, policy_id: str | None = None,
           policy: PolicyDefinition | None = None, expected_revision: int | None = None,
           session_factory=None) -> Submitted:
    if kind not in {'create', 'update', 'enable', 'disable', 'delete'}:
        raise SubmissionError('Unsupported operation type', 422)
    if not (requester and key) or len(requester) > 128 or len(key) > 160:
        raise SubmissionError('Valid requester and Idempotency-Key required', 422)
    if kind in {'create', 'update'} and policy is None:
        raise SubmissionError('Policy body required', 422)
    if kind != 'create' and not policy_id:
        raise SubmissionError('Target policy id required', 422)
    if policy is not None:
        try:
            # Revalidate internal callers too; never accept a mutable invalid model.
            policy = parse_policy(policy.model_dump(mode='json'))
        except (AttributeError, ValueError) as exc:
            raise SubmissionError('Invalid policy definition', 422) from exc
    payload = policy.model_dump(mode='json') if policy is not None else {}
    fp = _fingerprint(kind, policy_id, payload, expected_revision)
    factory = session_factory or SessionLocal
    try:
        with factory.begin() as db:
            if kind == 'create':
                return _create_inner(db, policy, requester=requester, key=key, fp=fp)
            return _change_inner(db, kind=kind, policy_id=policy_id, policy=policy,
                                 expected_revision=expected_revision, requester=requester, key=key, fp=fp)
    except IdempotencyPayloadMismatch as exc:
        raise SubmissionError(str(exc)) from exc
    except IntegrityError as exc:
        logger.warning('Policy submission constraint violation: %s', getattr(getattr(exc.orig, 'diag', None), 'constraint_name', None))
        with factory() as db:
            replay = _replay(db, requester=requester, key=key, fingerprint=fp)
            if replay:
                return replay
        raise SubmissionError('Policy submission violated a database constraint') from exc
