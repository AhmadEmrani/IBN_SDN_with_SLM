"""Stage 6G gate: explicit lab exemption, NEVER a fabricated Twin PASS.

Stage 8 must replace the unavailable decision with fresh, revision/snapshot-bound
validation at the execution boundary, including repair and all direct API paths.
"""
import os
from dataclasses import dataclass
from sqlalchemy import select
from app.policy.domain.fingerprint import sha256_json
from app.policy.persistence.models.workflow import IntentWorkflow, IntentCandidate, IntentApproval
from app.policy.persistence.models import PolicyOperation, PolicyRevision, FlowDeployment, ResourceDeployment
from app.policy.domain.policy_contract import parse_policy, compile_definition
from app.policy.safety.contracts import UnavailableTwin

TWIN = UnavailableTwin()


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    code: str


def mode():
    return os.getenv('LLNET_SAFETY_MODE', 'required')


def workflow_gate(execution_mode):
    if mode() == 'lab' and execution_mode == 'human_approval':
        return GateDecision(True, 'LAB_ONLY_TWIN_NOT_IMPLEMENTED')
    # No implementation in Stage 6G; merely configuring required mode cannot enable it.
    return GateDecision(False, 'DIGITAL_TWIN_REQUIRED' if not TWIN.available() else 'TWIN_VALIDATION_NOT_WIRED')


def execution_gate(factory, operation_id):
    # Stage 8: every operation, including direct submissions, must pass here.
    if mode() != 'lab':
        return GateDecision(False, 'DIGITAL_TWIN_REQUIRED')
    with factory() as db:
        wf = db.scalar(select(IntentWorkflow).where(IntentWorkflow.operation_id == operation_id))
        if wf is None:
            # Legacy direct Policy API in the isolated Stage 6 lab.
            return GateDecision(True, 'LAB_ONLY_TWIN_NOT_IMPLEMENTED')
        candidate = db.scalar(select(IntentCandidate).where(IntentCandidate.intent_id == wf.id))
        if candidate is None:
            return GateDecision(False, 'CANDIDATE_MISSING')
        approval = db.scalar(select(IntentApproval).where(IntentApproval.candidate_id == candidate.id))
        op = db.get(PolicyOperation, operation_id)
        rev = db.get(PolicyRevision, op.requested_revision_id) if op else None
        if (wf.execution_mode != 'human_approval' or not approval or approval.decision != 'approved'
                or approval.operator_id != wf.requester_id or approval.candidate_hash != candidate.candidate_hash
                or sha256_json(candidate.definition) != candidate.candidate_hash or not rev
                or op.policy_id != wf.policy_id or rev.policy_id != wf.policy_id
                or wf.status != 'submitted' or op.operation_type != 'create' or op.requested_state != 'enabled'):
            return GateDecision(False, 'APPROVAL_INVALID')
        definition = {**rev.definition, 'policy': {**rev.definition['policy'], 'id': None}}
        if sha256_json(definition) != candidate.candidate_hash or sha256_json(rev.definition) != rev.definition_hash:
            return GateDecision(False, 'APPROVED_REVISION_MISMATCH')
        rows = db.scalars(select(FlowDeployment).where(FlowDeployment.revision_id == rev.id)
                          .order_by(FlowDeployment.dpid, FlowDeployment.flow_index)).all()
        resource = db.scalar(select(ResourceDeployment).where(ResourceDeployment.revision_id == rev.id))
        if not rows or any(r.policy_id != wf.policy_id or r.flow_hash != sha256_json(r.flow_spec) for r in rows):
            return GateDecision(False, 'APPROVED_FLOW_MISMATCH')
        expected_resource, expected_flows = compile_definition(parse_policy(rev.definition), rows[0].cookie,
                                                               resource.resource_id if resource else 1)
        if expected_flows != [r.flow_spec for r in rows]:
            return GateDecision(False, 'APPROVED_FLOW_MISMATCH')
        if (expected_resource is None) != (resource is None):
            return GateDecision(False, 'APPROVED_RESOURCE_MISMATCH')
        if resource and (resource.policy_id != wf.policy_id or resource.kind != expected_resource['kind']
                         or resource.resource_spec != expected_resource['spec']
                         or resource.resource_hash != sha256_json(resource.resource_spec)):
            return GateDecision(False, 'APPROVED_RESOURCE_MISMATCH')
    return GateDecision(True, 'LAB_ONLY_TWIN_NOT_IMPLEMENTED')
