"""Offline workflow integration: real ORM/compilers/runner, mocked Phi + fake SDN."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import sessionmaker
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from app.infrastructure.database.session import Base
from app.policy.domain.policy_contract import parse_policy, compile_definition
from app.policy.lifecycle.submission_service import submit
from app.policy.lifecycle.execution_service import run_operation
from app.policy.persistence.models import (PolicyRecord, PolicyOperation, OutboxEvent, FlowDeployment,
    ScopeReservation, PolicyRevision, IntentWorkflow, IntentCandidate, IntentApproval)
from app.policy.workflows import service
from app.policy.workflows.schema import WorkflowRequest
from app.policy.workflows.converter import convert
from app.policy.safety.gate import execution_gate


@compiles(JSONB, 'sqlite')
def _sqlite_jsonb(_type, _compiler, **_kwargs):
    return 'JSON'


def rate_preview(switch=False):
    proposal = {'target_type': 'switch' if switch else 'flow', 'switch': 's1' if switch else None,
                'direction': 'ingress', 'rate_kbps': 10000 if switch else 5000,
                'match': None if switch else {'source': 'h1', 'destination': 'h4', 'direction': 'unidirectional',
                'protocol': 'udp', 'source_ports': None, 'destination_ports': None}}
    return artifact('rate_limit', proposal)


def group_preview():
    return artifact('load_profile', {'switch': 's1', 'match': {'source': 'h1', 'destination': 'h4',
        'direction': 'unidirectional', 'protocol': 'udp', 'source_ports': None, 'destination_ports': None},
        'port_weights': [{'port': 2, 'weight': 70}, {'port': 3, 'weight': 30}]})


def artifact(cap, proposal):
    body = {'schema_version':'1.0','policy':{'name':'test','type':cap},
            'scope':{'network_id':'diamond','switches':['101']},'proposal':proposal}
    r, flows = compile_definition(parse_policy(body), 1)
    return {'status':'ready','capability':cap,'model_result':{'status':'ready','capability':cap,'proposal':proposal},
        'model_validated':True,'preview_validated':True,'result_source':'phi','context_source':'lab_fixture',
        'deployment':'not_requested','retrieved_example_ids':['test-001'],'compiled_flows':flows,
        'policy':None,'preview':{'network_id':'diamond','capability':cap,'preview_only':True,'identifiers':'placeholders',
            'spec':proposal,'compiled_flows':flows,r['kind']:r['spec']}}


def firewall_preview(network='diamond'):
    diamond = network == 'diamond'
    ip = '10.6.0.' if diamond else '10.0.0.'
    proposal = {'source':'h1','destination':'h2','direction':'unidirectional','protocol':'tcp','source_ports':None,
                'destination_ports':[443],'action':'deny'}
    body = {'schema_version':'1.0','policy':{'name':'test','type':'firewall'},
            'scope':{'network_id':network,'switches':['101','102','103','104'] if diamond else ['1']},
            'match':{**{k:proposal[k] for k in ('direction','protocol','source_ports','destination_ports')},
                     'source':{'value':ip+'1'},'destination':{'value':ip+'2'}},'action':{'type':'deny'}}
    policy = parse_policy(body)
    normalized = policy.model_dump(mode='json'); _, flows = compile_definition(policy, 1)
    return {'status':'ready','capability':'firewall','model_result':{'status':'ready','capability':'firewall','proposal':proposal},
        'model_validated':True,'preview_validated':True,'result_source':'phi','context_source':'lab_fixture',
        'deployment':'not_requested','compiled_flows':flows,'policy':normalized,'retrieved_example_ids':['fw-004'],
        'preview':{'network_id':network,'capability':'firewall','preview_only':True,'identifiers':'placeholders',
                   'policy':normalized,'compiled_flows':flows}}


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict('os.environ', {'LLNET_SAFETY_MODE':'lab'}); self.env.start()
        self.engine = create_engine('sqlite+pysqlite:///:memory:', connect_args={'check_same_thread':False},poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.factory = sessionmaker(bind=self.engine,expire_on_commit=False)
        self.key = 0

    def tearDown(self):
        self.engine.dispose(); self.env.stop()

    def count(self, model):
        with self.factory() as db:
            return db.scalar(select(func.count()).select_from(model))

    def create(self, mode='human_approval', network='diamond', key=None, text='Limit UDP traffic from h1 to h4 to 5 Mbps.'):
        self.key += 1
        return service.create(WorkflowRequest(text=text,network_id=network,execution_mode=mode),'operator',key or str(self.key),session_factory=self.factory)

    def prepare(self, row=None, preview=None):
        row = row or self.create()
        preview = rate_preview() if preview is None else preview
        return service.prepare(row['intent_id'],'operator',session_factory=self.factory,preview_fn=lambda *_:deepcopy(preview))

    def decide(self,row,approve=True,hash_=None):
        return service.decide(row['intent_id'],'operator',hash_ or row['candidate_hash'],approve,session_factory=self.factory)

    def get(self,row):
        return service.get(row['intent_id'],'operator',session_factory=self.factory)

    def no_policy(self):
        for model in (PolicyRecord, PolicyOperation, OutboxEvent, ScopeReservation, FlowDeployment):
            self.assertEqual(0,self.count(model), model.__name__)

    def test_create_idempotency_and_changed_payload(self):
        a=self.create(key='same'); b=self.create(key='same')
        self.assertEqual(a['intent_id'],b['intent_id'])
        with self.assertRaises(service.WorkflowError): self.create(key='same',text='different')
        self.no_policy()

    def test_candidate_is_persisted_and_repeat_prepare_does_not_call_phi(self):
        a=self.prepare(); self.assertEqual('awaiting_approval',a['status']); self.no_policy()
        b=service.prepare(a['intent_id'],'operator',session_factory=self.factory,preview_fn=lambda *_: self.fail('unexpected inference'))
        self.assertEqual(a['candidate_hash'],b['candidate_hash']); self.assertEqual(1,self.count(IntentCandidate))

    def test_approval_atomic_and_replay(self):
        a=self.prepare(); b=self.decide(a); self.assertEqual('pending',b['status'])
        self.assertEqual(b['operation_id'],self.decide(a)['operation_id'])
        self.assertEqual(1,self.count(PolicyRecord)); self.assertEqual(1,self.count(PolicyOperation)); self.assertEqual(1,self.count(OutboxEvent)); self.assertEqual(4,self.count(ScopeReservation))
        self.assertEqual('approved',b['approval']['decision'])
        self.assertTrue(execution_gate(self.factory,b['operation_id']).allowed)

    def test_reject_is_terminal(self):
        a=self.prepare(); b=self.decide(a,False); self.assertEqual('cancelled',b['status'])
        self.assertEqual('cancelled',self.decide(a,False)['status'])
        with self.assertRaises(service.WorkflowError): self.decide(a)
        self.no_policy()

    def test_wrong_hash_and_other_owner(self):
        a=self.prepare()
        with self.assertRaises(service.WorkflowError): self.decide(a,hash_='0'*64)
        with self.assertRaises(service.WorkflowError): service.decide(a['intent_id'],'other',a['candidate_hash'],True,session_factory=self.factory)
        self.no_policy(); self.assertEqual(0,self.count(IntentApproval))

    def test_full_automation_blocked(self):
        a=self.prepare(self.create('full_automation')); self.assertEqual('blocked',a['status']); self.assertEqual('DIGITAL_TWIN_REQUIRED',a['error_code'])
        self.assertIsNotNone(a['candidate_id']); self.no_policy()
        with self.assertRaises(service.WorkflowError): self.decide(a)

    def test_required_mode_blocks_human_approval_even_after_review(self):
        a=self.prepare()
        with patch.dict('os.environ', {'LLNET_SAFETY_MODE':'required'}):
            b=self.decide(a); self.assertEqual('blocked',b['status']); self.assertEqual('approved',b['approval']['decision'])
        self.no_policy()

    def test_required_mode_blocks_direct_operation_runner(self):
        accepted=submit('create',requester='manual',key='direct',policy=parse_policy(convert(rate_preview(),'diamond','manual')),session_factory=self.factory)
        with patch.dict('os.environ',{'LLNET_SAFETY_MODE':'required'}):
            self.assertEqual('failed',run_operation(accepted.operation_id,session_factory=self.factory,adapter=object()))
        with self.factory() as db:
            self.assertEqual('DIGITAL_TWIN_REQUIRED',db.get(PolicyOperation,accepted.operation_id).error_code)
        self.assertEqual(0,self.count(ScopeReservation))

    def test_worker_detects_approval_tampering(self):
        a=self.prepare(); b=self.decide(a)
        with self.factory.begin() as db:
            c=db.scalar(select(IntentCandidate)); c.definition={**c.definition,'proposal':{**c.definition['proposal'],'rate_kbps':50000}}
        self.assertFalse(execution_gate(self.factory,b['operation_id']).allowed)
        self.assertEqual('failed',run_operation(b['operation_id'],session_factory=self.factory,adapter=object()))

    def test_worker_detects_flow_tampering(self):
        a=self.prepare(); b=self.decide(a)
        with self.factory.begin() as db:
            f=db.scalar(select(FlowDeployment)); f.flow_spec={**f.flow_spec,'priority':999}
        self.assertEqual('APPROVED_FLOW_MISMATCH',execution_gate(self.factory,b['operation_id']).code)

    def test_candidate_mutation_before_approval(self):
        a=self.prepare()
        with self.factory.begin() as db:
            c=db.scalar(select(IntentCandidate)); c.definition={**c.definition,'proposal':{**c.definition['proposal'],'rate_kbps':50000}}
        with self.assertRaises(service.WorkflowError): self.decide(a)
        self.no_policy()

    def test_nonready_no_candidate(self):
        for status in ('needs_clarification','unsupported'):
            row=self.prepare(preview={'status':status,'deployment':'not_requested','preview':None,'policy':None,'compiled_flows':[]})
            self.assertEqual(status,row['status']); self.assertIsNone(row['candidate_id'])
        self.no_policy()

    def test_invalid_preview_rejected(self):
        p=rate_preview(); p['preview']['meter']['bands'][0]['rate']=9999
        a=self.prepare(preview=p); self.assertEqual('failed',a['status']); self.no_policy()

    def test_transport_failure_persisted(self):
        a=self.create()
        def fail(*_): raise service.WorkflowError('invalid_model_json',502)
        b=service.prepare(a['intent_id'],'operator',session_factory=self.factory,preview_fn=fail)
        self.assertEqual('failed',b['status']); self.assertEqual('invalid_model_json',b['error_code']); self.no_policy()

    def test_expired_generation_can_be_resumed(self):
        a=self.create()
        with self.factory.begin() as db:
            row=db.get(IntentWorkflow,a['intent_id']); row.status='generating'; row.generation_token='old'; row.generation_until=datetime.now(timezone.utc)-timedelta(seconds=1)
        self.assertEqual('awaiting_approval',self.prepare(a)['status'])

    def test_active_generation_not_replayed(self):
        a=self.create()
        with self.factory.begin() as db:
            row=db.get(IntentWorkflow,a['intent_id']); row.status='generating'; row.generation_token='old'; row.generation_until=datetime.now(timezone.utc)+timedelta(minutes=1)
        b=service.prepare(a['intent_id'],'operator',session_factory=self.factory,preview_fn=lambda *_:self.fail('duplicate inference'))
        self.assertEqual('generating',b['status']); self.no_policy()

    def test_all_candidate_types(self):
        for p in (rate_preview(),rate_preview(True),group_preview(),firewall_preview(),firewall_preview('lab')):
            body=convert(p,p['preview']['network_id'],'workflow-id')
            self.assertEqual(p['capability'],body['policy']['type']); self.assertIsNone(body['policy']['id']); self.assertEqual('workflow-id',body['metadata']['intent_id'])

    def test_firewall_mismatch_rejected(self):
        p=firewall_preview(); p['model_result']['proposal']['source']='h3'
        with self.assertRaises(ValueError): convert(p,'diamond','workflow-id')

    def test_scope_reservation_failure_rolls_back_only_submission(self):
        a=self.decide(self.prepare()); self.assertEqual('pending',a['status'])
        b=self.decide(self.prepare()); self.assertEqual('blocked',b['status'])
        self.assertEqual(1,self.count(PolicyRecord)); self.assertEqual(1,self.count(PolicyOperation)); self.assertEqual(2,self.count(IntentApproval))
        self.assertIsNone(b['operation_id'])

    def test_events_persist_and_read_owner(self):
        a=self.prepare(); self.decide(a,False)
        codes=[e['code'] for e in service.events(a['intent_id'],'operator',session_factory=self.factory)]
        self.assertIn('intent.registered',codes); self.assertIn('intent.candidate_validated',codes); self.assertIn('intent.rejected',codes)
        with self.assertRaises(service.WorkflowError): service.events(a['intent_id'],'other',session_factory=self.factory)

    def test_http_workflow_approval_roundtrip(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.policy.workflows.router import router
        app=FastAPI(); app.include_router(router)
        headers={'X-Client-Id':'operator','Idempotency-Key':'http-1'}
        with patch.object(service,'SessionLocal',self.factory), patch.object(service,'_preview_request',return_value=rate_preview()):
            client=TestClient(app)
            r=client.post('/api/v1/workflows/intents',headers=headers,json={'text':'Limit UDP traffic','network_id':'diamond'})
            self.assertEqual(201,r.status_code); base='/api/v1/workflows/intents/'+r.json()['intent_id']
            self.assertEqual(200,client.post(base+'/prepare',headers=headers).status_code)
            c=client.get(base+'/candidate',headers=headers).json()
            self.assertEqual(409,client.post(base+'/approve',headers=headers,json={'candidate_hash':'0'*64}).status_code)
            self.no_policy()
            result=client.post(base+'/approve',headers=headers,json={'candidate_hash':c['candidate_hash']})
            self.assertEqual(200,result.status_code); self.assertEqual('pending',result.json()['status'])
            self.assertEqual(200,client.get(base+'/events',headers=headers).status_code)
            self.assertEqual(404,client.get(base,headers={'X-Client-Id':'other'}).status_code)
            self.assertEqual(1,self.count(PolicyOperation))

    def test_actual_runner_with_fake_diamond_and_cleanup(self):
        from tests.policy.test_resource_lifecycle import FakeDiamond
        fake=FakeDiamond()
        for p in (rate_preview(),rate_preview(True),group_preview(),firewall_preview()):
            a=self.decide(self.prepare(preview=p))
            self.assertEqual('succeeded',run_operation(a['operation_id'],session_factory=self.factory,adapter=fake,sleep=lambda _:None))
            self.assertEqual('succeeded',self.get(a)['status'])
            delete=submit('delete',requester='operator',key='delete:'+a['policy_id'],policy_id=a['policy_id'],session_factory=self.factory)
            self.assertEqual('succeeded',run_operation(delete.operation_id,session_factory=self.factory,adapter=fake,sleep=lambda _:None))
        self.assertEqual(0,self.count(ScopeReservation))

    def test_actual_active_overlap(self):
        from tests.policy.test_resource_lifecycle import FakeDiamond
        a=self.decide(self.prepare()); fake=FakeDiamond()
        self.assertEqual('succeeded',run_operation(a['operation_id'],session_factory=self.factory,adapter=fake,sleep=lambda _:None))
        b=self.decide(self.prepare()); self.assertEqual('blocked',b['status']); self.assertEqual('POLICY_SUBMISSION_REJECTED',b['error_code'])
        self.assertEqual(1,self.count(PolicyOperation)); self.assertEqual(1,self.count(PolicyRecord))

    def test_verified_compensation_and_unresolved(self):
        from tests.policy.test_resource_lifecycle import FakeDiamond
        a=self.decide(self.prepare()); fake=FakeDiamond(); fake.fail_once=('add_flow','after')
        self.assertEqual('failed',run_operation(a['operation_id'],session_factory=self.factory,adapter=fake,sleep=lambda _:None))
        self.assertEqual(0,self.count(ScopeReservation))
        b=self.decide(self.prepare()); fake.fail_once=('add_flow','after'); fake.fail_always={('delete_flow','before')}
        self.assertEqual('unresolved',run_operation(b['operation_id'],session_factory=self.factory,adapter=fake,sleep=lambda _:None))
        self.assertEqual(4,self.count(ScopeReservation))


if __name__ == '__main__': unittest.main()
