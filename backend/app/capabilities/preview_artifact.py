"""Typed, inert compiler output. No epoch/cookie reservation or execution plan."""
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from app.capabilities.firewall.schema import PolicyInput
from app.capabilities.rate_limit.schema import RateLimitSpec
from app.capabilities.load_profile.schema import LoadProfileSpec


class PreviewBase(BaseModel):
    model_config = ConfigDict(extra='forbid')
    network_id: str
    preview_only: Literal[True] = True
    identifiers: Literal['placeholders'] = 'placeholders'
    compiled_flows: list[dict]


class FirewallPreview(PreviewBase):
    capability: Literal['firewall'] = 'firewall'
    policy: PolicyInput


class RateLimitPreview(PreviewBase):
    capability: Literal['rate_limit'] = 'rate_limit'
    spec: RateLimitSpec
    meter: dict


class LoadProfilePreview(PreviewBase):
    capability: Literal['load_profile'] = 'load_profile'
    spec: LoadProfileSpec
    group: dict


PreviewArtifact = Annotated[FirewallPreview | RateLimitPreview | LoadProfilePreview,
                            Field(discriminator='capability')]
PREVIEW_ADAPTER = TypeAdapter(PreviewArtifact)
