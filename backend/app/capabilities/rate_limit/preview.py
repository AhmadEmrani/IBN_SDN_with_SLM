"""Compile a rate-limit proposal without creating a deployable lab plan."""
from app.capabilities.diamond_context import require_diamond
from app.capabilities.rate_limit.schema import RateLimitSpec
from app.capabilities.rate_limit.compiler import compile_rate_limit
from app.capabilities.preview_artifact import RateLimitPreview


def build(result: dict, *, context: dict, network_id: str, intent_id: str,
          allow_fixture: bool) -> dict:
    require_diamond(context, network_id, allow_fixture)
    spec = RateLimitSpec.model_validate(result['proposal'])
    meter, flows = compile_rate_limit(spec, cookie=1, resource_id=1)
    return RateLimitPreview(network_id=network_id, spec=spec, meter=meter,
                            compiled_flows=flows).model_dump(mode='json')
