"""Weighted path steering, not synthetic traffic generation."""
from pydantic import Field, model_validator
from app.capabilities.traffic_match import StrictModel, TrafficMatch
from app.capabilities.lab_topology import host


class PortWeight(StrictModel):
    port: int = Field(ge=1, le=65535)
    weight: int = Field(ge=1, le=65535)


class LoadProfileSpec(StrictModel):
    switch: str
    match: TrafficMatch
    port_weights: list[PortWeight] = Field(min_length=2, max_length=16)

    @model_validator(mode='after')
    def path(self):
        src, dst = host(self.match.source), host(self.match.destination)
        if self.match.direction != 'unidirectional':
            raise ValueError('load profile v1 requires unidirectional match')
        if self.switch != src[0] or src[0] == dst[0]:
            raise ValueError('SELECT must be at source edge with remote destination')
        ports = [p.port for p in self.port_weights]
        if len(set(ports)) != len(ports) or set(ports) != {2, 3}:
            raise ValueError('diamond has exactly two valid parallel egress ports: 2 and 3')
        return self
