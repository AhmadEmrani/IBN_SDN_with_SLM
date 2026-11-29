"""Capability-dispatched read-only candidate artifacts."""
from app.capabilities.firewall.preview import _firewall_preview
from app.capabilities.rate_limit.preview import build as rate_preview
from app.capabilities.load_profile.preview import build as load_preview
from app.capabilities.preview_artifact import FirewallPreview, PREVIEW_ADAPTER
from app.capabilities.registry import require_enabled, CapabilityUnavailable
from app.intents.contracts import validate_result


class PreviewNotSupported(ValueError):
    pass


def firewall_preview(result, *, context, network_id, intent_id, allow_fixture):
    if network_id != 'lab':
        raise PreviewNotSupported('firewall_preview_network_mismatch')
    legacy = _firewall_preview(result, context=context, network_id=network_id,
                               intent_id=intent_id, allow_fixture=allow_fixture)
    return FirewallPreview(network_id=network_id, **legacy).model_dump(mode='json')


PREVIEW_HANDLERS = {'firewall': firewall_preview, 'rate_limit': rate_preview,
                    'load_profile': load_preview}


def build_preview(result: dict, *, context: dict, network_id: str,
                  intent_id: str, allow_fixture: bool = False) -> dict:
    if not isinstance(result, dict) or result.get('status') != 'ready':
        raise PreviewNotSupported('model_result_not_ready')
    capability = result.get('capability')
    try:
        require_enabled(capability)
        validate_result(result, capability)
    except (CapabilityUnavailable, ValueError) as exc:
        raise PreviewNotSupported(str(exc)) from exc
    artifact = PREVIEW_HANDLERS[capability](result, context=context, network_id=network_id,
                                         intent_id=intent_id, allow_fixture=allow_fixture)
    return PREVIEW_ADAPTER.validate_python(artifact).model_dump(mode='json')
