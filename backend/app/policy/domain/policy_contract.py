"""Durable operator contract. Preserve the original firewall API wire format."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator
from app.capabilities.firewall.schema import PolicyInput, Scope, Metadata, Constraints
from app.capabilities.lab_topology import DPIDS, host
from app.capabilities.rate_limit.schema import RateLimitSpec
from app.capabilities.load_profile.schema import LoadProfileSpec
from app.capabilities.rate_limit.compiler import compile_rate_limit
from app.capabilities.load_profile.compiler import compile_load_profile


class ResourceIdentity(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    id: str | None = Field(default=None, pattern=r'^[a-zA-Z0-9_-]{1,64}$')
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    type: Literal['rate_limit', 'load_profile']
    enabled: Literal[True] = True


class ResourcePolicyInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    schema_version: Literal['1.0']
    policy: ResourceIdentity
    scope: Scope
    proposal: RateLimitSpec | LoadProfileSpec
    metadata: Metadata = Field(default_factory=Metadata)
    constraints: Constraints = Field(default_factory=Constraints)

    @model_validator(mode='after')
    def validate_scope(self):
        p = self.proposal
        if (self.policy.type == 'rate_limit') != isinstance(p, RateLimitSpec):
            raise ValueError('policy type and proposal disagree')
        switch = p.switch or host(p.match.source)[0]
        if self.scope.network_id != 'diamond' or self.scope.switches != [str(DPIDS[switch])]:
            raise ValueError('resource policy scope must be the Diamond compiler target')
        match = p.match
        if match and len(match.source_ports or [None]) * len(match.destination_ports or [None]) > 16:
            raise ValueError('durable resource policy expands to more than 16 flows')
        return self


PolicyDefinition = PolicyInput | ResourcePolicyInput
_ADAPTER = TypeAdapter(PolicyDefinition)


def parse_policy(value):
    return _ADAPTER.validate_python(value)


def is_resource(policy):
    return isinstance(policy, ResourcePolicyInput)


def compile_definition(policy, cookie, resource_id=1):
    if not is_resource(policy):
        from app.capabilities.firewall.compiler import compile_policy
        return None, compile_policy(policy, cookie)
    compiler, kind = ((compile_rate_limit, 'meter') if policy.policy.type == 'rate_limit'
                      else (compile_load_profile, 'group'))
    resource, flows = compiler(policy.proposal, cookie=cookie, resource_id=resource_id)
    return {'kind': kind, 'spec': resource}, flows
