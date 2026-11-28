"""Pure firewall candidate preview; no network or persistence."""
from __future__ import annotations
from typing import Any
from app.capabilities.firewall.adapter import adapt_model_result, IntentContractError
from app.capabilities.firewall.schema import PolicyInput
from app.capabilities.firewall.compiler import compile_policy


def _firewall_preview(result: dict, *, context: dict, network_id: str,
                      intent_id: str, allow_fixture: bool) -> dict[str, Any]:
    converted = adapt_model_result(result, context=context, network_id=network_id,
                                   intent_id=intent_id, allow_fixture=allow_fixture)
    if converted["status"] != "ready" or converted["policy"] is None:
        raise IntentContractError("unexpected_converter_status")
    policy = PolicyInput.model_validate(converted["policy"])
    return {"policy": policy.model_dump(mode="json"),
            "compiled_flows": compile_policy(policy, cookie=1)}

