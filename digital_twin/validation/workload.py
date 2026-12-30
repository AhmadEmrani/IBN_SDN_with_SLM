"""Runtime wire workload schema; independent of constraints and SQL."""
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from digital_twin.canonical import digest
class Strict(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
Name=Annotated[str,Field(min_length=1,max_length=64)]
Port=Annotated[int,Field(ge=1,le=65535)]

class Stream(Strict):
    source: Name
    destination: Name
    kind: Literal['ping','tcp_echo','udp_echo','tcp_rate','udp_rate','udp_fanout']
    port: Port = 5241
    source_port: Port | None = None
    offered_mbps: float = Field(default=20, gt=0, le=100, allow_inf_nan=False)
    duration_seconds: int = Field(default=5, ge=1, le=15)
    fanout: int = Field(default=1, ge=1, le=32)
    @model_validator(mode='after')
    def valid(self):
        if self.source == self.destination: raise ValueError('distinct_hosts_required')
        if self.kind == 'ping' and self.source_port is not None: raise ValueError('icmp_no_transport_port')
        if self.kind == 'udp_fanout':
            if self.source_port is None or self.fanout < 16 or self.source_port + self.fanout - 1 > 65535:
                raise ValueError('fanout_requires_16_to_32_distinct_source_ports')
        elif self.fanout != 1: raise ValueError('fanout_only_for_udp_fanout')
        return self

class Workload(Strict):
    streams: list[Stream] = Field(min_length=1, max_length=4)
    @model_validator(mode='after')
    def valid(self):
        # Avoid conflicting listeners, shared source binds and unbounded load.
        listeners = [(s.destination,s.port) for s in self.streams if s.kind != 'ping']
        binds = [(s.source,p) for s in self.streams if s.source_port is not None for p in range(s.source_port,s.source_port+s.fanout)]
        if len(set(listeners)) != len(listeners) or len(set(binds)) != len(binds) or set(listeners)&set(binds):
            raise ValueError('workload_socket_conflict')
        if sum(s.offered_mbps for s in self.streams if s.kind.endswith(('_rate','_fanout'))) > 100:
            raise ValueError('workload_rate_budget')
        return self
    @property
    def key(self): return digest(self.model_dump(mode='json'))
    @property
    def cost(self): return max(s.duration_seconds + 20 if s.kind.endswith('_rate') else s.duration_seconds+8 if s.kind=='udp_fanout' else 10 for s in self.streams)
