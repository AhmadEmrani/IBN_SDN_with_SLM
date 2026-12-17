"""Durable workflow orchestration; network IO never spans an ORM transaction."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import os
import httpx
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from app.infrastructure.database.session import SessionLocal
from app.policy.domain.fingerprint import sha256_json
from app.policy.domain.policy_contract import parse_policy
from app.policy.lifecycle.submission_service import SubmissionError, stage_create_in_transaction
from app.policy.persistence.models import PolicyOperation, OperationEvent
from app.policy.persistence.models.workflow import IntentWorkflow, IntentCandidate, IntentApproval, IntentEvent
from app.policy.safety.gate import candidate_validation, mode
from app.policy.safety.transport import SafetyRefused
from app.policy.workflows.converter import convert


class WorkflowError(ValueError):
    def __init__(self, code, http_status=409):
        self.code, self.http_status = code, http_status
        super().__init__(code)


def _now():
    return datetime.now(timezone.utc)


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _row(db, intent_id, requester, lock=False):
    stmt = select(IntentWorkflow).where(IntentWorkflow.id == intent_id, IntentWorkflow.requester_id == requester)
    row = db.scalar(stmt.with_for_update() if lock else stmt)
    if row is None:
        raise WorkflowError('WORKFLOW_NOT_FOUND', 404)
    return row


def _candidate(db, row):
    return db.scalar(select(IntentCandidate).where(IntentCandidate.intent_id == row.id))


def _event(db, row, level, code, **details):
    # All event appends hold the workflow row lock (or create it atomically).
    seq = db.scalar(select(func.max(IntentEvent.sequence)).where(IntentEvent.intent_id == row.id)) or 0
    db.add(IntentEvent(id=str(uuid4()), intent_id=row.id, sequence=seq + 1, level=level, code=code, details=details))
    db.flush()


def _view(db, row):
    candidate = _candidate(db, row)
    approval = db.scalar(select(IntentApproval).where(IntentApproval.candidate_id == candidate.id)) if candidate else None
    op = db.get(PolicyOperation, row.operation_id) if row.operation_id else None
    result = row.result or {}
    status = op.status if op else row.status
    return {'intent_id': row.id, 'text': row.original_text, 'network_id': row.network_id,
            'execution_mode': row.execution_mode, 'status': status, 'workflow_status': row.status,
            'capability': result.get('capability'), 'reason_code': result.get('reason_code'),
            'clarification': result.get('clarification'), 'routing': result.get('routing'),
            'retrieved_example_ids': result.get('retrieved_example_ids', []),
            'result_source': result.get('result_source'), 'error_code': op.error_code if op else row.error_code,
            'error_message': op.error_message if op else None,
            'candidate_id': candidate.id if candidate else None,
            'candidate_hash': candidate.candidate_hash if candidate else None,
            'approval': {'decision': approval.decision, 'operator_id': approval.operator_id,
                         'candidate_hash': approval.candidate_hash, 'decided_at': approval.decided_at} if approval else None,
            'policy_id': row.policy_id, 'operation_id': row.operation_id,
            'revision_id': op.requested_revision_id if op else None,
            'airflow_run_id': op.airflow_run_id if op else None,
            'created_at': row.created_at, 'updated_at': row.updated_at,
            'generation_retry_at': row.generation_until if row.status in ('generating','validating') else None,
            'validation': (candidate.preview.get('validation') if candidate else None),
            'safety_mode': mode(), 'digital_twin': 'mandatory'}


def get(intent_id, requester, *, session_factory=None):
    with (session_factory or SessionLocal)() as db:
        return _view(db, _row(db, intent_id, requester))


def list_workflows(requester, *, session_factory=None):
    with (session_factory or SessionLocal)() as db:
        rows = db.scalars(select(IntentWorkflow).where(IntentWorkflow.requester_id == requester)
                          .order_by(IntentWorkflow.created_at.desc()).limit(100)).all()
        return [_view(db, row) for row in rows]


def candidate_view(intent_id, requester, *, session_factory=None):
    with (session_factory or SessionLocal)() as db:
        row = _row(db, intent_id, requester)
        c = _candidate(db, row)
        if c is None:
            raise WorkflowError('CANDIDATE_NOT_READY', 404)
        return {'candidate_id': c.id, 'candidate_hash': c.candidate_hash,
                'definition': c.definition, 'preview': c.preview, 'intent_id': row.id}


def events(intent_id, requester, *, session_factory=None):
    with (session_factory or SessionLocal)() as db:
        row = _row(db, intent_id, requester)
        history = db.scalars(select(IntentEvent).where(IntentEvent.intent_id == row.id).order_by(IntentEvent.sequence)).all()
        ops = db.scalars(select(OperationEvent).where(OperationEvent.operation_id == row.operation_id)
                         .order_by(OperationEvent.created_at, OperationEvent.id)).all() if row.operation_id else []
        return [{'id': e.id, 'level': e.level, 'code': e.code, 'details': e.details, 'created_at': e.created_at} for e in history] + [
            {'id': e.id, 'level': 'ERROR' if e.event_type in ('operation.failed', 'operation.unresolved', 'operation.rejected') else
             'OK' if e.event_type == 'operation.succeeded' else 'INFO', 'code': e.event_type,
             'details': e.details, 'created_at': e.created_at} for e in ops]


def create(request, requester, key, *, session_factory=None):
    factory = session_factory or SessionLocal
    if not request.text.strip():
        raise WorkflowError('EMPTY_INTENT', 422)
    fp = sha256_json(request.model_dump(mode='json'))
    def replay(db):
        row = db.scalar(select(IntentWorkflow).where(IntentWorkflow.requester_id == requester, IntentWorkflow.request_key == key))
        if row and row.request_hash != fp:
            raise WorkflowError('IDEMPOTENCY_PAYLOAD_MISMATCH')
        return row
    try:
        with factory.begin() as db:
            row = replay(db)
            if row is None:
                row = IntentWorkflow(id=str(uuid4()), requester_id=requester, request_key=key, request_hash=fp,
                    original_text=request.text, network_id=request.network_id, execution_mode=request.execution_mode, status='received')
                db.add(row)
                db.flush()
                _event(db, row, 'OK', 'intent.registered', execution_mode=row.execution_mode, network_id=row.network_id)
            return _view(db, row)
    except IntegrityError:
        with factory() as db:
            row = replay(db)
            if row is None:
                raise WorkflowError('WORKFLOW_CONSTRAINT_CONFLICT') from None
            return _view(db, row)


def _preview_request(text, network_id):
    url = os.getenv('LLNET_INTENT_API_URL', 'http://intent-orchestrator:8094').rstrip('/')
    with httpx.Client(timeout=httpx.Timeout(300, connect=5), trust_env=False) as client:
        resp = client.post(url + '/v1/intents/dry-run', json={'text': text, 'network_id': network_id, 'top_k': 3})
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError:
            try:
                code = resp.json()['detail']['code']
            except (ValueError, KeyError, TypeError):
                code = 'INTENT_API_REJECTED'
            raise WorkflowError(str(code)[:80], 502) from None
        return resp.json()


def prepare(intent_id, requester, *, session_factory=None, preview_fn=None):
    factory=session_factory or SessionLocal
    token=str(uuid4());resume=False
    with factory.begin() as db:
        row=_row(db,intent_id,requester,lock=True)
        if row.status in ('generating','validating') and row.generation_until and _utc(row.generation_until)>_now():
            return _view(db,row)
        if row.status not in ('received','generating','validating'):return _view(db,row)
        resume=row.status=='validating'
        row.status='validating' if resume else 'generating'
        row.generation_token=token
        row.generation_until=_now()+timedelta(minutes=20)
        text,network=row.original_text,row.network_id
        _event(db,row,'INFO','safety.preview_resumed' if resume else 'intent.generation_started',service='digital-twin' if resume else 'intent-orchestrator')
    if resume:return _validate_candidate(factory,intent_id,requester,token)
    response, definition, error = None, None, None
    try:
        response = (preview_fn or _preview_request)(text, network)
        if not isinstance(response, dict) or response.get('deployment') != 'not_requested':
            raise ValueError('invalid_preview_response')
        if response.get('status') == 'ready':
            definition = convert(response, network, intent_id)
        elif (response.get('status') not in ('needs_clarification', 'unsupported') or
              response.get('preview') is not None or response.get('policy') is not None or response.get('compiled_flows') != []):
            raise ValueError('invalid_nonready_response')
    except WorkflowError as exc:
        error = exc.code
    except (httpx.HTTPError, OSError):
        error = 'INTENT_API_UNAVAILABLE'
    except (ValueError, KeyError, TypeError, AttributeError):
        error = 'INVALID_INTENT_PREVIEW'
    with factory.begin() as db:
        row = _row(db, intent_id, requester, lock=True)
        if row.status != 'generating' or row.generation_token != token:
            return _view(db, row)  # late result cannot replace a newer generation
        row.generation_token = row.generation_until = None
        if error:
            row.status, row.error_code = 'failed', error
            _event(db, row, 'ERROR', 'intent.generation_failed', error_code=error)
        else:
            row.result = response
            _event(db, row, 'INFO', 'intent.routing_result', routing=response.get('routing'), capability=response.get('capability'))
            if response.get('retrieved_example_ids'):
                _event(db, row, 'OK', 'intent.examples_retrieved', ids=response['retrieved_example_ids'])
            _event(db, row, 'OK' if response.get('model_validated') else 'INFO', 'intent.translation_result',
                   status=response['status'], source=response.get('result_source'), validated=response.get('model_validated'))
            if definition is None:
                row.status = response['status']
                _event(db, row, 'WARN', 'intent.' + row.status, reason=response.get('reason_code'), clarification=response.get('clarification'))
            else:
                digest = sha256_json(definition)
                db.add(IntentCandidate(id=str(uuid4()), intent_id=row.id, definition=definition,
                                       candidate_hash=digest, preview=response['preview']))
                db.flush()
                _event(db, row, 'OK', 'intent.candidate_validated', candidate_hash=digest)
                row.status='validating'
                row.generation_token=token
                row.generation_until=_now()+timedelta(minutes=20)
                _event(db,row,'INFO','safety.preview_started',candidate_hash=digest)
        if row.status!='validating':return _view(db,row)
    return _validate_candidate(factory,intent_id,requester,token)


def _validate_candidate(factory,intent_id,requester,token):
    with factory() as db:
        row=_row(db,intent_id,requester);candidate=_candidate(db,row)
        if row.status!='validating' or row.generation_token!=token:return _view(db,row)
        definition,digest=candidate.definition,candidate.candidate_hash
    report=None;error=None
    try:
        if sha256_json(definition)!=digest:raise SafetyRefused('CANDIDATE_HASH_MISMATCH')
        report=candidate_validation(definition,intent_id,digest)
        if report['decision']!='PASS':error='TWIN_VALIDATION_'+report['decision']
        elif report.get('candidate_hash')!=digest or report.get('definition_hash')!=digest:error='CANDIDATE_VALIDATION_BINDING_MISMATCH'
    except SafetyRefused as exc:error=exc.code
    except Exception:error='TWIN_VALIDATION_ERROR'
    with factory.begin() as db:
        row=_row(db,intent_id,requester,lock=True);candidate=_candidate(db,row)
        if row.status!='validating' or row.generation_token!=token:return _view(db,row)
        row.generation_token=row.generation_until=None
        if candidate.candidate_hash!=digest or sha256_json(candidate.definition)!=digest:error='CANDIDATE_HASH_MISMATCH'
        candidate.preview={**candidate.preview,'validation':report or {'decision':'UNKNOWN','reason':error,'purpose':'preview','deployment_authorized':False}}
        _event(db,row,'ERROR' if error else 'OK','safety.preview_result',decision=(report or {}).get('decision','UNKNOWN'),validation_id=(report or {}).get('validation_id'),error_code=error)
        if error:
            row.status,row.error_code='blocked',error
        elif row.execution_mode=='human_approval':row.status='awaiting_approval'
        elif row.execution_mode=='full_automation':
            db.add(IntentApproval(id=str(uuid4()),candidate_id=candidate.id,candidate_hash=digest,operator_id='system:automation',decision='approved'))
            db.flush()
            _event(db,row,'OK','intent.automatically_authorized',candidate_hash=digest)
            _submit_candidate(db,row,candidate)
        else:row.status,row.error_code='blocked','INVALID_EXECUTION_MODE'
        return _view(db,row)


def decide(intent_id, requester, digest, approve, *, session_factory=None):
    factory = session_factory or SessionLocal
    decision = 'approved' if approve else 'rejected'
    with factory.begin() as db:
        row = _row(db, intent_id, requester, lock=True)
        candidate = _candidate(db, row)
        if candidate is None or candidate.candidate_hash != digest or sha256_json(candidate.definition) != digest:
            raise WorkflowError('CANDIDATE_HASH_MISMATCH')
        if row.execution_mode!='human_approval':raise WorkflowError('WORKFLOW_NOT_HUMAN_APPROVAL')
        prior = db.scalar(select(IntentApproval).where(IntentApproval.candidate_id == candidate.id))
        if prior:
            if prior.decision != decision or prior.candidate_hash != digest:
                raise WorkflowError('DECISION_ALREADY_RECORDED')
            return _view(db, row)
        if row.execution_mode != 'human_approval' or row.status != 'awaiting_approval':
            raise WorkflowError('WORKFLOW_NOT_AWAITING_APPROVAL')
        db.add(IntentApproval(id=str(uuid4()), candidate_id=candidate.id, candidate_hash=digest,
                             operator_id=requester, decision=decision))
        db.flush()
        _event(db, row, 'OK' if approve else 'WARN', 'intent.' + decision, candidate_hash=digest)
        if not approve:
            row.status = 'cancelled'
            return _view(db, row)
        validation=candidate.preview.get('validation') or {}
        if validation.get('decision')!='PASS' or validation.get('purpose')!='preview' or validation.get('candidate_hash')!=digest or validation.get('definition_hash')!=digest:
            row.status,row.error_code='blocked','CANDIDATE_VALIDATION_MISSING'
            return _view(db,row)
        _submit_candidate(db,row,candidate)
        return _view(db,row)


def _submit_candidate(db,row,candidate):
    try:
        # SAVEPOINT: preserve the approval + rejection evidence, but never leave
        # partial policy/operation/reservation/outbox rows on conflict.
        with db.begin_nested():
            accepted = stage_create_in_transaction(db, parse_policy(candidate.definition),
                requester='workflow:' + row.id, key=row.id)
    except SubmissionError as exc:
        row.status, row.error_code = 'blocked', 'POLICY_SUBMISSION_REJECTED'
        _event(db, row, 'ERROR', 'policy.submission_rejected', reason=str(exc)[:500], http_status=exc.http_status)
    except IntegrityError:
        row.status, row.error_code = 'blocked', 'POLICY_RESERVATION_CONFLICT'
        _event(db, row, 'ERROR', 'policy.submission_rejected', reason='database constraint or reservation conflict')
    else:
        row.policy_id, row.operation_id, row.status = accepted.policy_id, accepted.operation_id, 'submitted'
        _event(db, row, 'OK', 'policy.submitted', policy_id=row.policy_id, operation_id=row.operation_id)
