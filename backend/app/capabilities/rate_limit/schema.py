"""Typed rate limit contract for the isolated Diamond lab."""
from typing import Literal
from pydantic import Field, model_validator
from app.capabilities.traffic_match import StrictModel, TrafficMatch
from app.capabilities.lab_topology import DPIDS, LINK_RATE_KBPS, host


class RateLimitSpec(StrictModel):
    target_type: Literal['switch', 'flow']
    switch: str | None = None
    direction: Literal['ingress'] = 'ingress'
    rate_kbps: int = Field(ge=1, le=LINK_RATE_KBPS)
    match: TrafficMatch | None = None

    @model_validator(mode='after')
    def target(self):
        if self.switch is not None and self.switch not in DPIDS:
            raise ValueError('unknown lab switch')
        if self.target_type == 'switch':
            if self.switch is None or self.match is not None:
                raise ValueError('switch mode requires switch and no match')
        else:
            if self.match is None:
                raise ValueError('flow mode requires match')
            if self.match.direction == "bidirectional" and host(self.match.source)[0] != host(self.match.destination)[0]:
                raise ValueError("cross-edge bidirectional rate limit is not supported")
            if self.switch is not None and self.switch != host(self.match.source)[0]:
                raise ValueError('flow meter must be on source edge (all candidate paths)')
        return self
