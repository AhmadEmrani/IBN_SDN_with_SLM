"""Bounded validation protocol; none of these records authorizes deployment."""
from typing import Annotated, Literal
from pydantic import Field, model_validator
from digital_twin.constraints import Traffic
from digital_twin.experiment_contract import Strict, Change
from digital_twin.canonical import digest, canonical
from digital_twin.validation.workload import Stream, Workload

Hash = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
Name = Annotated[str, Field(min_length=1, max_length=64)]
Port = Annotated[int, Field(ge=1, le=65535)]

class Binding(Strict):
    operation_id: Name
    revision_id: Name
    definition_hash: Hash
    candidate_hash: Hash | None = None
    plan_hash: Hash
    operation_type: Literal['create','update','enable','disable','delete','repair','reconcile','rollback']

class Firewall(Strict):
    type: Literal['firewall']
    traffic: Traffic  # logical host names, resolved by the backend, never Phi raw output
    expected: Literal['reachable','blocked']
    controls: list[Traffic] = Field(min_length=1,max_length=4)

class Rate(Strict):
    type: Literal['rate_limit']
    target_type: Literal['flow','switch']
    dpid: int = Field(gt=0,le=2**64-1)
    rate_kbps: int = Field(ge=1,le=50000)
    workload: Workload
    controls: list[Workload] = Field(min_length=1,max_length=4)
    @model_validator(mode='after')
    def valid(self):
        if any(s.kind not in ('tcp_rate','udp_rate') for w in [self.workload,*self.controls] for s in w.streams):
            raise ValueError('rate_requires_throughput_streams')
        if self.target_type=='switch' and len(self.workload.streams)<2: raise ValueError('switch_rate_requires_concurrent_streams')
        if self.target_type=='flow' and len(self.workload.streams)>2: raise ValueError('flow_rate_requires_one_or_two_directional_streams')
        if len({s.duration_seconds for s in self.workload.streams})!=1: raise ValueError('rate_stream_duration_mismatch')
        return self

class WeightedPort(Strict):
    port: Port
    weight: int = Field(ge=1,le=65535)

class LoadProfile(Strict):
    type: Literal['load_profile']
    dpid: int = Field(gt=0,le=2**64-1)
    ports: list[WeightedPort] = Field(min_length=2,max_length=16)
    workload: Workload
    controls: list[Workload] = Field(min_length=1,max_length=4)
    @model_validator(mode='after')
    def valid(self):
        if any(s.kind not in ('tcp_rate','udp_rate') for w in self.controls for s in w.streams): raise ValueError('group_controls_require_throughput')
        if len({p.port for p in self.ports})!=len(self.ports): raise ValueError('duplicate_ports')
        if len(self.workload.streams)!=1 or self.workload.streams[0].kind!='udp_fanout': raise ValueError('distribution_requires_udp_fanout')
        return self

Expectation=Annotated[Firewall|Rate|LoadProfile,Field(discriminator='type')]

class ValidationRequest(Strict):
    network_id: Name
    snapshot_id: Name
    binding: Binding
    definition: dict  # canonical normalized policy; Twin does not import the compiler
    changes: list[Change] = Field(min_length=1,max_length=256)
    expected: Expectation
    workloads: list[Workload] = Field(default_factory=list,max_length=4) # explicitly supplied link-utilization scenarios
    confirm_isolated_lab: Literal[True]
    @model_validator(mode='after')
    def valid(self):
        if len(canonical(self.definition).encode())>65536:raise ValueError('definition_budget_exceeded')
        if self.binding.definition_hash!=digest(self.definition):raise ValueError('definition_hash_mismatch')
        if self.binding.plan_hash != digest([c.model_dump(mode='json') for c in self.changes]): raise ValueError('plan_hash_mismatch')
        if not isinstance(self.definition.get('policy'),dict) or self.definition['policy'].get('type')!=self.expected.type:raise ValueError('definition_expectation_type_mismatch')
        return self

MAX_WORKLOADS=12
MAX_COST=110  # estimated per phase incl. process startup; runtime still has hard HTTP timeout
RATE_TOLERANCE=0.15
CONTROL_TOLERANCE=0.20
DISTRIBUTION_TOLERANCE_PP=15.0
