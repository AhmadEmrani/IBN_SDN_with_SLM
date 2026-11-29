"""Read-only BGE routing, few-shot retrieval and Phi result validation."""
from __future__ import annotations
import json
import os
import httpx
from fastapi import HTTPException
from app.intents.orchestrator.requests import TranslateRequest
from app.capabilities.registry import require_enabled, CapabilityUnavailable, CapabilityConfigurationError
from app.capabilities.rate_limit.schema import RateLimitSpec
from app.capabilities.load_profile.schema import LoadProfileSpec
from app.intents.contracts import validate_result, SCHEMA
from app.intents.guards import abstention
from app.intents.parameter_guard import missing_parameter
from app.paths import REPOSITORY_ROOT

PROJECT_ROOT = REPOSITORY_ROOT
REGISTRY = PROJECT_ROOT / 'contracts/intent-v1/capabilities.json'
RETRIEVER_URL = os.getenv('LLNET_RETRIEVER_URL', 'http://intent-retriever:8092').rstrip('/')
PHI_URL = os.getenv('LLNET_PHI_URL', 'http://phi-inference:8093').rstrip('/')
TIMEOUT_SECONDS = float(os.getenv('LLNET_PHI_TIMEOUT_SECONDS', '180'))


def _check_capability(capability: str) -> None:
    try:
        require_enabled(capability)
    except CapabilityUnavailable as exc:
        raise HTTPException(422, detail={'code': str(exc)}) from exc
    except CapabilityConfigurationError as exc:
        raise HTTPException(503, detail={'code': str(exc)}) from exc


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError(f'invalid JSON constant {value}')


def _parse_model_json(raw: str) -> dict:
    try:
        value = json.loads(raw.strip(), object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (ValueError, TypeError) as exc:
        raise HTTPException(502, detail={'code': 'invalid_model_json'}) from exc
    if not isinstance(value, dict):
        raise HTTPException(502, detail={'code': 'model_result_not_object'})
    return value


def _validate_result(result: dict, capability: str) -> None:
    try:
        validate_result(result, capability, SCHEMA)
    except (OSError, KeyError, TypeError) as exc:
        raise HTTPException(503, detail={'code': 'model_contract_unavailable'}) from exc
    except ValueError as exc:
        code = str(exc) if str(exc) in ('model_contract_violation', 'capability_mismatch') else 'model_contract_unavailable'
        raise HTTPException(502, detail={'code': code}) from exc
    # The new backend contracts are stricter than structural JSON Schema. A ready
    # translation may not bypass the same semantic validators used by manual CLI.
    validators = {'rate_limit': RateLimitSpec, 'load_profile': LoadProfileSpec}
    if result['status'] == 'ready' and capability in validators:
        try:
            validators[capability].model_validate(result['proposal'])
        except ValueError as exc:
            raise HTTPException(502, detail={'code': 'model_proposal_invalid'}) from exc


def _compact_phi_messages(messages: list[dict]) -> list[dict]:
    if not messages or messages[0]['role'] != 'system':
        raise ValueError('retriever must provide a trusted system message')
    marker = '\n\nOutput schema (JSON):\n'
    rules, separator, inline_schema = messages[0]['content'].partition(marker)
    if not separator:
        raise ValueError('retriever schema marker missing')
    schema = json.loads(inline_schema)
    if not isinstance(schema, dict) or 'oneOf' not in schema:
        raise ValueError('unexpected inline schema')
    # Capability-specific rules contain the actual proposal keys. No firewall-only
    # field list here; retaining a compact prompt avoids the previous Phi schema echo.
    instruction = ('\n\nOutput ONLY one minified JSON object; no prose, no fences, no schema echo, '
                   'no second object. Stop after its closing brace. Keys: contract_version, status, '
                   'capability, proposal, clarification, reason_code. For ready use the selected '
                   'capability rules above; for non-ready proposal=null. Follow the few-shot structure.')
    return [{'role': 'system', 'content': rules + instruction}] + messages[1:]


async def route_capability(text: str, client: httpx.AsyncClient) -> dict:
    try:
        response = await client.post(RETRIEVER_URL + '/v1/route-candidates', json={'text': text}, timeout=45.0)
        response.raise_for_status()
        route = response.json()
        status = route['routing_status']
        capability = route.get('capability')
        if status not in ('selected', 'unsupported', 'ambiguous', 'unknown', 'multiple'):
            raise ValueError('invalid routing status')
        if type(route.get('supported')) is not bool or route['supported'] != (status == 'selected'):
            raise ValueError('invalid routing supported flag')
        if status == 'selected':
            require_enabled(capability)
        elif status in ('ambiguous', 'unknown', 'multiple') and capability is not None:
            raise ValueError('invalid abstention capability')
        elif status == 'unsupported' and capability is not None and capability not in ('firewall', 'rate_limit', 'load_profile'):
            raise ValueError('invalid routing capability')
        return route
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise HTTPException(502, detail={'code': 'router_unavailable_or_invalid'}) from exc


def _abstained_translation(route: dict) -> dict:
    public_status = 'needs_clarification' if route['routing_status'] == 'ambiguous' else 'unsupported'
    return {'status': public_status, 'capability': route.get('capability'), 'model_result': None,
            'retrieved_example_ids': [], 'validated': False, 'routing': route,
            'result_source': 'router', 'reason_code': route.get('reason_code'), 'clarification': (
                'Specify whether to block traffic, limit its rate, or distribute it across weighted paths.'
                if public_status == 'needs_clarification' else None), 'deployment': 'not_requested'}


async def _prepare(request: TranslateRequest, capability: str, client: httpx.AsyncClient):
    try:
        response = await client.post(RETRIEVER_URL + '/v1/prepare',
            json={'text': request.text, 'capability': capability, 'top_k': request.top_k}, timeout=45.0)
        response.raise_for_status()
        prepared = response.json()
        messages = prepared['messages']
        if prepared.get('capability') != capability or not isinstance(messages, list) or not messages or not all(
            isinstance(m, dict) and m.get('role') in ('system', 'user', 'assistant') and isinstance(m.get('content'), str)
            for m in messages):
            raise ValueError('retriever returned inconsistent prompt')
        # Validate demonstrations independently; only the first message can be system.
        if len(messages) < 2 or len(messages) % 2 != 0 or messages[-1]['role'] != 'user' or any(
            m['role'] != ('user' if i % 2 == 1 else 'assistant') for i,m in enumerate(messages[1:-1],1)):
            raise ValueError('invalid few-shot message sequence')
        for message in messages[2:-1:2]:
            example = _parse_model_json(message['content'])
            _validate_result(example, capability)
        ids = prepared.get('retrieved_example_ids', [])
        if (not isinstance(ids, list) or not all(isinstance(x, str) and x for x in ids)
                or len(set(ids)) != len(ids) or not 1 <= len(ids) <= request.top_k
                or len(ids) != (len(messages) - 2) // 2):
            raise ValueError('invalid example IDs or message count')
        if messages[-1]['content'] != request.text:
            raise ValueError('retriever changed the user request')
        if capability in ('rate_limit', 'load_profile'):
            # Retrieval is ranked best-first. Put the most relevant pair nearest
            # the final user turn, preserving complete pairs and ID alignment.
            pairs = list(zip(messages[1:-1:2], messages[2:-1:2]))
            messages = [messages[0], *(m for pair in reversed(pairs) for m in pair), messages[-1]]
            ids = list(reversed(ids))
        return _compact_phi_messages(messages), ids
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, HTTPException) as exc:
        raise HTTPException(502, detail={'code': 'retriever_unavailable_or_invalid'}) from exc


async def _generate(messages: list[dict], client: httpx.AsyncClient) -> str:
    try:
        response = await client.post(PHI_URL + '/v1/chat/completions', json={
            'messages': messages, 'temperature': 0, 'max_tokens': 1024, 'stream': False,
            # This llama.cpp build cannot initialize the JSON grammar sampler.
            # Stop at the observed line-delimited explanatory heading instead.
            # Never stop at an opening brace or extract JSON from a longer reply.
            'stop': ['\nNote:']}, timeout=TIMEOUT_SECONDS)
        response.raise_for_status()
        choice = response.json()['choices'][0]
        raw = choice['message']['content']
        if not isinstance(raw, str):
            raise ValueError('Phi returned non-string')
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise HTTPException(502, detail={'code': 'phi_unavailable_or_invalid'}) from exc
    if choice.get('finish_reason') == 'length':
        raise HTTPException(502, detail={'code': 'phi_output_truncated'})
    return raw


async def translate(request: TranslateRequest, client: httpx.AsyncClient) -> dict:
    routing = None
    capability = request.capability
    if capability is None:
        routing = await route_capability(request.text, client)
        if routing['routing_status'] != 'selected':
            return _abstained_translation(routing)
        capability = routing['capability']
    _check_capability(capability)
    guard = abstention(request.text, capability)
    if guard is not None:
        return _abstained_translation(guard)
    messages, ids = await _prepare(request, capability, client)
    result = _parse_model_json(await _generate(messages, client))
    # An independently recognizable missing required value can justify a server
    # clarification, never a repair of the model JSON or a compiled policy.
    # Do not mask wrong-capability, transport, parsing or non-ready contract errors.
    missing = (missing_parameter(request.text, capability)
               if result.get('status') == 'ready' and result.get('capability') == capability else None)
    try:
        _validate_result(result, capability)
    except HTTPException as exc:
        if (missing is None or exc.status_code != 502 or
                exc.detail.get('code') not in ('model_contract_violation', 'model_proposal_invalid')):
            raise
        rejection = exc.detail['code']
    else:
        rejection = 'missing_parameter_evidence' if missing is not None else None
    shared = {'capability': capability, 'retrieved_example_ids': ids, 'deployment': 'not_requested',
              **({'routing': routing} if routing is not None else {})}
    if missing is not None:
        return {**shared, 'status': 'needs_clarification', 'model_result': None,
                'validated': False, 'result_source': 'parameter_guard',
                'model_rejection_code': rejection, 'reason_code': missing.reason_code,
                'clarification': missing.question}
    return {**shared, 'status': result['status'], 'model_result': result,
            'validated': True, 'result_source': 'phi'}
