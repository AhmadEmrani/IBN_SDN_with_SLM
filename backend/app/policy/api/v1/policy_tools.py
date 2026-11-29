"""Pure validation and dry-run compilation endpoints."""
from fastapi import APIRouter
from app.policy.domain.policy_contract import PolicyDefinition, compile_definition

router = APIRouter(prefix="/policies")


@router.post("/validate")
def validate(policy: PolicyDefinition):
    return {"valid": True, "normalized_policy": policy.model_dump(mode="json")}


@router.post("/compile")
def compile_preview(policy: PolicyDefinition):
    # Placeholder cookie is never installed.
    resource, flows = compile_definition(policy, 1)
    return {"flows": flows, "resources": [resource] if resource else [], "dry_run": True,
            "identifiers": "placeholders"}
