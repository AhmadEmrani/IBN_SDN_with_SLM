"""Explicit lab-only trusted fixtures; live discovery is not implemented."""
import json
import os
from app.paths import REPOSITORY_ROOT

PROJECT_ROOT = REPOSITORY_ROOT
LAB_FIXTURE = PROJECT_ROOT / 'data/intents/stage5a/network-context.json'
DIAMOND_FIXTURE = PROJECT_ROOT / 'data/intents/contexts/diamond.json'


class ContextUnavailable(ValueError):
    pass


def get_trusted_context(network_id: str) -> tuple[dict, str, bool]:
    if not isinstance(network_id, str) or not network_id:
        raise ContextUnavailable('network_id_required')
    if os.getenv('LLNET_DRY_RUN_CONTEXT_MODE', 'disabled') != 'fixture':
        raise ContextUnavailable('trusted_runtime_context_unavailable')
    path = {'lab': LAB_FIXTURE, 'diamond': DIAMOND_FIXTURE}.get(network_id)
    if path is None:
        raise ContextUnavailable('lab_fixture_network_mismatch')
    try:
        context = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ContextUnavailable('lab_fixture_unavailable') from exc
    if not isinstance(context, dict) or context.get('fixture_only') is not True or context.get('network_id') != network_id:
        raise ContextUnavailable('lab_fixture_network_mismatch')
    return context, 'lab_fixture', True
