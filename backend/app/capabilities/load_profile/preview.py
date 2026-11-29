"""Compile a weighted SELECT preview; never invoke the lab executor."""
from app.capabilities.diamond_context import require_diamond
from app.capabilities.load_profile.schema import LoadProfileSpec
from app.capabilities.load_profile.compiler import compile_load_profile
from app.capabilities.preview_artifact import LoadProfilePreview


def build(result: dict, *, context: dict, network_id: str, intent_id: str,
          allow_fixture: bool) -> dict:
    require_diamond(context, network_id, allow_fixture)
    spec = LoadProfileSpec.model_validate(result['proposal'])
    group, flows = compile_load_profile(spec, cookie=1, resource_id=1)
    return LoadProfilePreview(network_id=network_id, spec=spec, group=group,
                              compiled_flows=flows).model_dump(mode='json')
