"""Local-lab REST API. X-Client-Id is a namespace, NOT authentication."""
from fastapi import APIRouter, Depends, Header, HTTPException
from app.policy.workflows import service
from app.policy.workflows.schema import WorkflowRequest, DecisionRequest
from app.policy.workflows.health import snapshot

router = APIRouter(prefix='/api/v1/workflows', tags=['Intent Workflows'])


def client(client_id: str = Header('local-lab', alias='X-Client-Id', min_length=1, max_length=128)):
    return client_id


def call(fn, *args):
    try:
        return fn(*args)
    except service.WorkflowError as exc:
        raise HTTPException(exc.http_status, detail={'code': exc.code}) from None


@router.get('/status')
def status():
    return snapshot()


@router.post('/intents', status_code=201)
def create(request: WorkflowRequest, requester: str = Depends(client),
           key: str = Header(..., alias='Idempotency-Key', min_length=1, max_length=160)):
    return call(service.create, request, requester, key)


@router.get('/intents')
def list_intents(requester: str = Depends(client)):
    return call(service.list_workflows, requester)


@router.get('/intents/{intent_id}')
def read(intent_id: str, requester: str = Depends(client)):
    return call(service.get, intent_id, requester)


@router.post('/intents/{intent_id}/prepare')
def prepare(intent_id: str, requester: str = Depends(client)):
    return call(service.prepare, intent_id, requester)


@router.get('/intents/{intent_id}/candidate')
def candidate(intent_id: str, requester: str = Depends(client)):
    return call(service.candidate_view, intent_id, requester)


@router.get('/intents/{intent_id}/events')
def events(intent_id: str, requester: str = Depends(client)):
    return call(service.events, intent_id, requester)


@router.post('/intents/{intent_id}/approve')
def approve(intent_id: str, request: DecisionRequest, requester: str = Depends(client)):
    return call(service.decide, intent_id, requester, request.candidate_hash, True)


@router.post('/intents/{intent_id}/reject')
def reject(intent_id: str, request: DecisionRequest, requester: str = Depends(client)):
    return call(service.decide, intent_id, requester, request.candidate_hash, False)
