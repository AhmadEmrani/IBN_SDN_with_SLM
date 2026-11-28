"""Versioned, pure deployment plan. Recompile from the typed spec on every use."""
from typing import Literal
from secrets import randbits
from pydantic import Field, model_validator
from app.capabilities.traffic_match import StrictModel
from app.capabilities.lab_topology import BASE_PREFIX, PLAN_PREFIX
from app.capabilities.rate_limit.schema import RateLimitSpec
from app.capabilities.rate_limit.compiler import compile_rate_limit
from app.capabilities.load_profile.schema import LoadProfileSpec
from app.capabilities.load_profile.compiler import compile_load_profile


class LabRequest(StrictModel):
    schema_version: Literal['1.0'] = '1.0'
    capability: Literal['rate_limit', 'load_profile']
    proposal: RateLimitSpec | LoadProfileSpec

    @model_validator(mode='after')
    def kind(self):
        if (self.capability == 'rate_limit') != isinstance(self.proposal, RateLimitSpec):
            raise ValueError('proposal must match capability')
        return self


class LabPlan(StrictModel):
    request: LabRequest
    epoch: int = Field(ge=1, le=(1 << 63) - 1)
    cookie: int = Field(ge=1, le=(1 << 63) - 1)

    @model_validator(mode='after')
    def prefixes(self):
        if self.epoch >> 48 != BASE_PREFIX or self.cookie >> 48 != PLAN_PREFIX:
            raise ValueError('invalid lab epoch or plan cookie prefix')
        return self

    @property
    def resource_id(self):
        return 100 + (self.cookie % 900)

    @property
    def kind(self):
        return 'meter' if self.request.capability == 'rate_limit' else 'group'

    def compile(self):
        compiler = compile_rate_limit if self.kind == 'meter' else compile_load_profile
        return compiler(self.request.proposal, cookie=self.cookie, resource_id=self.resource_id)


def new_plan(request, epoch):
    return LabPlan(request=request, epoch=epoch, cookie=(PLAN_PREFIX << 48) | randbits(48))
