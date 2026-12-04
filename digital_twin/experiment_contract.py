"""External lab change plans, separate from intent/policy compiler contracts."""
from typing import Literal
from pydantic import Field, model_validator
from digital_twin.validation.workload import Workload, Strict
class Change(Strict):
    operation:Literal['add','delete']
    resource:Literal['flow','meter','group']
    dpid:int=Field(gt=0,le=2**64-1)
    spec:dict
class Probe(Strict):
    source:str=Field(min_length=1,max_length=64)
    destination:str=Field(min_length=1,max_length=64)
    kind:Literal['ping','tcp','udp']='ping'
    port:int=Field(default=5241,ge=1024,le=65535)
    offered_mbps:float=Field(default=20,gt=0,le=100)
    duration_seconds:int=Field(default=5,ge=1,le=30)
class ExperimentRequest(Strict):
    network_id:str=Field(min_length=1,max_length=64)
    snapshot_id:str=Field(min_length=1,max_length=64)
    changes:list[Change]=Field(default_factory=list,max_length=256)
    probes:list[Probe]=Field(default_factory=list,max_length=8)
    confirm_isolated_lab:Literal[True]
    pin:bool=False
    workloads:list[Workload]=Field(default_factory=list,max_length=12)
    @model_validator(mode='after')
    def workload_budget(self):
        if len({w.key for w in self.workloads})!=len(self.workloads) or sum(w.cost for w in self.workloads)>110:
            raise ValueError('workload_budget_exceeded')
        if self.workloads and self.probes:raise ValueError('mixed_probe_modes_not_supported')
        return self
