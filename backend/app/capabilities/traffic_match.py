"""Strict, capability-independent IPv4 host-pair matching for Stage 6 lab."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator
from app.capabilities.lab_topology import host


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)


class TrafficMatch(StrictModel):
    source: str
    destination: str
    direction: Literal['unidirectional', 'bidirectional'] = 'unidirectional'
    protocol: Literal['any', 'tcp', 'udp', 'icmp'] = 'any'
    source_ports: list[StrictInt] | None = Field(default=None, min_length=1, max_length=16)
    destination_ports: list[StrictInt] | None = Field(default=None, min_length=1, max_length=16)

    @field_validator('source_ports', 'destination_ports')
    @classmethod
    def ports(cls, value):
        if value is not None and (len(set(value)) != len(value) or any(not 1 <= p <= 65535 for p in value)):
            raise ValueError('ports must be unique integers in 1..65535')
        return value

    @model_validator(mode='after')
    def check(self):
        host(self.source); host(self.destination)
        if self.source == self.destination:
            raise ValueError('source and destination must differ')
        if self.source_ports or self.destination_ports:
            if self.protocol not in ('tcp', 'udp') or self.direction == 'bidirectional':
                raise ValueError('port matches require TCP/UDP and unidirectional traffic')
        return self


def compile_matches(match: TrafficMatch):
    pairs = [(match.source, match.destination)]
    if match.direction == 'bidirectional':
        pairs.append((match.destination, match.source))
    proto = {'any': None, 'icmp': 1, 'tcp': 6, 'udp': 17}[match.protocol]
    for src, dst in pairs:
        for sport in match.source_ports or [None]:
            for dport in match.destination_ports or [None]:
                row = {'eth_type': 2048, 'ipv4_src': host(src)[2] + '/32',
                       'ipv4_dst': host(dst)[2] + '/32'}
                if proto is not None:
                    row['ip_proto'] = proto
                if sport is not None:
                    row[f'{match.protocol}_src'] = sport
                if dport is not None:
                    row[f'{match.protocol}_dst'] = dport
                yield row
