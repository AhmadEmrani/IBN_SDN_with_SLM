"""External lab change plans, separate from intent/policy compiler contracts."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field

class Strict(BaseModel):model_config=ConfigDict(extra='forbid',strict=True)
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
