"""Read-only typed previews; legacy firewall response fields are preserved."""
from __future__ import annotations
from uuid import uuid4
import httpx
from fastapi import HTTPException
from app.intents.orchestrator.requests import DryRunRequest, TranslateRequest
from app.intents.preview import build_preview
from app.intents.context import ContextUnavailable


async def execute_dry_run(request: DryRunRequest, client: httpx.AsyncClient, *,
                          translate_fn, context_fn) -> dict:
    translation = await translate_fn(TranslateRequest(text=request.text,
        capability=request.capability, top_k=request.top_k), client)
    result = translation['model_result']
    basic = {'status': translation['status'], 'capability': translation['capability'],
             'model_result': result, 'retrieved_example_ids': translation['retrieved_example_ids'],
             'model_validated': translation['validated'], 'policy_validated': False,
             'preview_validated': False, 'preview': None, 'policy': None,
             'compiled_flows': [], 'context_source': None, 'deployment': 'not_requested',
             **({k: translation[k] for k in ('routing', 'reason_code', 'clarification', 'result_source', 'model_rejection_code') if k in translation})}
    if result is not None:
        basic.update(reason_code=result['reason_code'], clarification=result['clarification'])
    if translation['status'] != 'ready':
        return basic
    try:
        context, source, allow_fixture = context_fn(request.network_id)
    except ContextUnavailable as exc:
        raise HTTPException(503, detail={'code': str(exc)}) from exc
    try:
        preview = build_preview(result, context=context, network_id=request.network_id,
                                intent_id='dryrun-' + uuid4().hex[:16], allow_fixture=allow_fixture)
    except ValueError as exc:
        raise HTTPException(422, detail={'code': 'policy_dry_run_rejected'}) from exc
    is_firewall = preview['capability'] == 'firewall'
    return {**basic, 'preview_validated': True, 'preview': preview,
            'policy_validated': is_firewall, 'policy': preview.get('policy'),
            'compiled_flows': preview['compiled_flows'], 'context_source': source}
