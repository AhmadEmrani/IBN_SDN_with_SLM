"""Offline cross-service integration: actual ORM, compilers, API, validation and runner.

Only primary switch IO, replica traffic measurements and Phi preview are doubles.
Run from repo root: DATABASE_URL=sqlite:// PYTHONPATH=backend:. python -m unittest discover -s scripts -p test_gate_integration.py -v
"""
import unittest
from copy import deepcopy
from uuid import uuid4
from unittest.mock import patch
from sqlalchemy import create_engine, select, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi.testclient import TestClient
from app.infrastructure.database.session import Base
from app.capabilities.lab_topology import DPIDS, BRIDGES, HOSTS, PORTS, LINKS, baseline, BASE_PREFIX
from app.policy.persistence.models import PolicyRecord, PolicyOperation, FlowDeployment, ScopeReservation, OperationEvent
from app.policy.domain.policy_contract import parse_policy, compile_definition
from app.policy.lifecycle.submission_service import submit
from app.policy.lifecycle.execution_service import run_operation, OperationBusy
from app.policy.safety.gate import execution_lock
from app.policy.safety.transport import TwinClient, SafetyRefused
from app.policy.workflows import service
from app.policy.workflows.schema import WorkflowRequest
from digital_twin import models as twin_models
from digital_twin.api import create_app
from digital_twin.collector import validate_inventory
from digital_twin.tests.fixtures import FakeSource
from digital_twin.replay import normalize, plan_result, norm_flow
from digital_twin.canonical import digest
from digital_twin.validation.forwarding import Forwarding
from digital_twin.validation.evaluators import traffic_for_stream
from digital_twin.validation.workload import Stream


@compiles(JSONB, 'sqlite')
def _jsonb(*args, **kwargs):return 'JSON'

EPOCH=(BASE_PREFIX << 48) | 17
SECRET='offline-integration-only'


def diamond_fixture():
    switches=[{'dpid':d,'name':s,'bridge':BRIDGES[s],'fail_mode':'secure','protocols':['OpenFlow13']} for s,d in DPIDS.items()]
    ports=[{'dpid':DPIDS[s],'number':p,'name':f'{BRIDGES[s]}-eth{p}','up':True,'mac':f'02:00:00:{DPIDS[s]:02x}:00:{p:02x}'} for s in DPIDS for p in PORTS[s]]
    hosts=[{'name':h,'ip':ip+'/24','mac':mac,'interface':h+'-eth0','up':True,'neighbors':{}} for h,(s,p,ip,mac) in HOSTS.items()]
    def port(s,p):return {'kind':'port','dpid':DPIDS[s],'port':p}
    def link(a,b):return {'a':a,'b':b,'bandwidth_mbps':50.0,'tc_a':{'qdiscs':[],'classes':[]},'tc_b':{'qdiscs':[],'classes':[]},'reconstruction_supported':True}
    links=[link(port(s,p),port(t,q)) for s,p,t,q in LINKS]+[link(port(s,p),{'kind':'host','host':h}) for h,(s,p,_,_) in HOSTS.items()]
    inv=validate_inventory({'network_id':'diamond','epoch':'diamond-test-epoch','namespace':'net:[123456]','switches':switches,'ports':ports,'hosts':hosts,'links':links})
    flows={str(d):[{k:v for k,v in f.items() if k!='dpid'} for f in baseline(EPOCH) if f['dpid']==d] for d in DPIDS.values()}
    return {'inventory':inv,'flow':flows,'meterconfig':{str(d):[] for d in DPIDS.values()},'groupdesc':{str(d):[] for d in DPIDS.values()},'portdesc':{str(d):[{'port_no':p['number'],'name':p['name'],'hw_addr':p['mac'],'config':0,'state':4} for p in ports if p['dpid']==d] for d in DPIDS.values()}}


class Primary:
    def __init__(self,source):self.source=source;self.calls=[];self.fail_after=False
    def switches(self):return set(DPIDS.values())
    def flows(self,d):return deepcopy(self.source.body['flow'][str(d)])
    def observed_flows(self,d):return self.flows(d)
    def flow_present(self,f):return norm_flow(f) in [norm_flow(x) for x in self.flows(f['dpid'])]
    def resources(self,k,d):return deepcopy(self.source.body[{'meter':'meterconfig','group':'groupdesc'}[k]][str(d)])
    def rows(self,k,d):return deepcopy(self.source.body[k][str(d)])
    def change(self,op,k,row):
        c={'operation':op,'resource':k,'dpid':row['dpid'],'spec':{a:b for a,b in row.items() if a!='dpid'}}
        self.calls.append(c);state,_=plan_result(normalize(self.source.body),self.source.body['inventory'],[c]);self.source.body.update(state)
        if self.fail_after:raise RuntimeError('simulated lost OpenFlow response')
    def add_flow(self,r):self.change('add','flow',r)
    def delete_flow(self,r):self.change('delete','flow',r)
    def add_resource(self,k,r):self.change('add',k,r)
    def delete_resource(self,k,r):self.change('delete',k,r)


class ReplicaDouble:
    """Deterministic measurements based on actual normalized forwarding state."""
    def __init__(self):self.calls=[];self.hook=None
    def __call__(self,payload):
        self.calls.append(payload);body=payload['snapshot'];req=payload['request'];base=normalize(body);after,_=plan_result(base,body['inventory'],req['changes'])
        def measure(state):
            f=Forwarding(state,body['inventory']);out=[]
            for w in req['workloads']:
                rows=[];delta={'port':{},'meter':{},'group':{}};traces=[f.analyze(traffic_for_stream(Stream.model_validate(s))) for s in w['streams']]
                meters=[]
                for ts in traces:meters.append({(node[1],node[2]) for r in ts for node in r['path'] if node[0]=='meter'})
                for s,ts,ms in zip(w['streams'],traces,meters):
                    reachable=bool(ts) and all(t['status']=='delivered' for t in ts)
                    if s['kind'] in ('tcp_echo','udp_echo','ping'):r={'reachable':reachable}
                    else:
                        rate=s['offered_mbps']*.99 if reachable else 0.0
                        for d,mid in ms:
                            band=next(m for m in state['meterconfig'][str(d)] if m['meter_id']==mid)['bands'][0];rate=min(rate,band['rate']/1000*1.03/sum((d,mid) in x for x in meters));delta['meter'][f'{d}:{mid}']={'drops':100,'sample_seconds':s['duration_seconds']}
                        r={'receiver_mbps':rate,'sender_mbps':s['offered_mbps']}
                        if s['kind']=='udp_fanout':r.update(sent_streams=32,received_streams=32)
                    for d,gid in {tuple(g) for t in ts for g in t['groups']}:
                        g=next(g for g in state['groupdesc'][str(d)] if g['group_id']==gid);delta['group'][f'{d}:{gid}']={'buckets':[b['weight']*10 for b in g['buckets']],'sample_seconds':s['duration_seconds']}
                    rows.append({'stream':s,'result':r})
                dur=min(s['duration_seconds'] for s in w['streams']);out.append({'workload_hash':digest(w),'streams':rows,'counter_delta':delta,'counter_error':None,'window_seconds':dur,'overlap_seconds':dur})
            return out
        result={'status':'completed','structural_fidelity':True,'configuration_fidelity':True,'baseline_hash':digest(base),'hypothetical_hash':digest(after),'verified_steps':len(req['changes']),'change_count':len(req['changes']),'replica_namespace':'net:[654321]','measurements_before':measure(base),'measurements_after':measure(after)}
        if self.hook:self.hook()
        return result


def policy(kind='firewall',kbps=5000,port=443):
    d={'schema_version':'1.0','policy':{'name':'safety test','type':kind},'scope':{'network_id':'diamond','switches':['101','102','103','104'] if kind=='firewall' else ['101']}}
    if kind=='firewall':d.update(match={'source':{'value':'10.6.0.1'},'destination':{'value':'10.6.0.4'},'protocol':'tcp','destination_ports':[port]},action={'type':'deny'})
    else:
        match={'source':'h1','destination':'h4','protocol':'udp'}
        d['proposal']={'target_type':'flow','rate_kbps':kbps,'match':match} if kind=='rate_limit' else {'switch':'s1','match':match,'port_weights':[{'port':2,'weight':70},{'port':3,'weight':30}]}
    return parse_policy(d)


def preview():
    p=policy();d=p.model_dump(mode='json');_,flows=compile_definition(p,1)
    proposal={'source':'h1','destination':'h4','direction':'unidirectional','protocol':'tcp','source_ports':None,'destination_ports':[443],'action':'deny'}
    return {'status':'ready','capability':'firewall','model_result':{'status':'ready','capability':'firewall','proposal':proposal},'model_validated':True,'preview_validated':True,'result_source':'phi','context_source':'lab_fixture','deployment':'not_requested','retrieved_example_ids':[],'policy':d,'compiled_flows':flows,'preview':{'network_id':'diamond','capability':'firewall','preview_only':True,'identifiers':'placeholders','policy':d,'compiled_flows':flows}}


class GateIntegration(unittest.TestCase):
    def setUp(self):
        def db():return create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
        self.pdb=db();self.tdb=db();Base.metadata.create_all(self.pdb);twin_models.Base.metadata.create_all(self.tdb)
        self.factory=sessionmaker(self.pdb,expire_on_commit=False);self.tf=sessionmaker(self.tdb,expire_on_commit=False)
        self.source=FakeSource(diamond_fixture());self.primary=Primary(self.source);self.replica=ReplicaDouble()
        self.env=patch.dict('os.environ',{'TWIN_GATE_TOKEN':SECRET,'LLNET_SAFETY_MODE':'lab'});self.env.start()
        self.twin=TestClient(create_app(self.tf,self.source,self.replica,auto_start=False))
        def transport(_client,path,body=None,timeout=90,method='POST'):
            r=self.twin.request(method,'/api/v1'+path,json=body,headers={'X-Twin-Gate-Token':SECRET})
            if r.status_code!=200:raise SafetyRefused('TWIN_REFUSED',r.text[:500])
            return r.json()
        self.http=patch.object(TwinClient,'call',transport);self.http.start()
    def tearDown(self):self.http.stop();self.twin.close();self.env.stop();self.pdb.dispose();self.tdb.dispose()
    def submit(self,kind='create',p=None,pid=None,revision=None):return submit(kind,requester='operator',key=str(uuid4()),policy=p,policy_id=pid,expected_revision=revision,session_factory=self.factory)
    def run_op(self,op,expected='succeeded'):
        status=run_operation(op,session_factory=self.factory,adapter=self.primary,sleep=lambda _:None)
        with self.factory() as db:
            row=db.get(PolicyOperation,op);self.assertEqual(status,expected,(row.error_code,row.error_message,[(e.event_type,e.details) for e in db.scalars(select(OperationEvent).where(OperationEvent.operation_id==op))]))
        return status
    def constraint(self,expected='reachable',severity='error'):
        self.twin.post('/api/v1/sync');top=self.twin.get('/api/v1/networks/diamond/topology').json();ids={h['name']:h['id'] for h in top['hosts']}
        r=self.twin.post('/api/v1/constraints',json={'network_id':'diamond','name':'required HTTPS','severity':severity,'spec':{'type':'reachability','traffic':{'source':ids['h1'],'destination':ids['h4'],'protocol':'tcp','destination_ports':[443]},'expected':expected}});self.assertEqual(r.status_code,201,r.text)
    def prepare(self,mode='human_approval'):
        row=service.create(WorkflowRequest(text='Block TCP 443 from h1 to h4.',network_id='diamond',execution_mode=mode),'operator',str(uuid4()),session_factory=self.factory)
        return service.prepare(row['intent_id'],'operator',session_factory=self.factory,preview_fn=lambda *_:preview())
    def test_direct_create_delete(self):
        op=self.submit(p=policy());self.assertFalse(self.primary.calls);self.run_op(op.operation_id);self.assertEqual(len(self.primary.calls),4)
        self.run_op(self.submit('delete',pid=op.policy_id).operation_id);self.assertEqual(len(self.primary.calls),8)
    def test_direct_unsafe_blocked(self):
        self.constraint();op=self.submit(p=policy());self.run_op(op.operation_id,'failed');self.assertFalse(self.primary.calls)
    def test_twin_unavailable_even_with_lab_env(self):
        self.source.error=True;op=self.submit(p=policy());self.run_op(op.operation_id,'failed');self.assertFalse(self.primary.calls)
    def test_deferred_preview_then_execution(self):
        r=self.prepare()
        self.assertEqual(r['status'],'awaiting_approval',r)
        self.assertEqual(r['validation']['decision'],'READY_FOR_REVIEW')
        self.assertFalse(self.primary.calls)
        self.assertFalse(self.replica.calls)
        r=service.decide(r['intent_id'],'operator',r['candidate_hash'],True,session_factory=self.factory)
        self.run_op(r['operation_id'])
        self.assertEqual(len(self.replica.calls),1)
        self.assertEqual(self.primary.calls,self.replica.calls[0]['request']['changes'])

    def test_human_approval_then_fresh_execution_report(self):
        from dataclasses import replace
        svc=self.twin.app.state.service
        svc.settings=replace(svc.settings,defer_preview=False)
        r=self.prepare();self.assertEqual(r['status'],'awaiting_approval',r);self.assertFalse(self.primary.calls)
        r=service.decide(r['intent_id'],'operator',r['candidate_hash'],True,session_factory=self.factory);self.run_op(r['operation_id']);self.assertEqual(len(self.replica.calls),2)
        self.assertNotEqual(self.replica.calls[0]['request']['changes'],self.replica.calls[1]['request']['changes'])
    def test_full_automation(self):
        r=self.prepare('full_automation');self.assertEqual(r['status'],'pending',r);self.assertEqual(r['approval']['operator_id'],'system:automation');self.run_op(r['operation_id'])
    def test_human_cannot_override_fail(self):
        self.constraint();r=self.prepare();self.assertEqual(r['status'],'blocked',r)
        with self.assertRaises(service.WorkflowError):service.decide(r['intent_id'],'operator',r['candidate_hash'],True,session_factory=self.factory)
        self.assertFalse(self.primary.calls)
    def test_changed_constraint_after_approval(self):
        r=self.prepare();self.assertEqual(r['status'],'awaiting_approval',r);r=service.decide(r['intent_id'],'operator',r['candidate_hash'],True,session_factory=self.factory);self.constraint();self.run_op(r['operation_id'],'failed');self.assertFalse(self.primary.calls)
    def test_warning(self):
        self.constraint(severity='warning');op=self.submit(p=policy());self.run_op(op.operation_id)
    def test_rate_lifecycle(self):
        op=self.submit(p=policy('rate_limit'));self.run_op(op.operation_id)
        self.run_op(self.submit('update',policy('rate_limit',7000),op.policy_id,1).operation_id)
        self.run_op(self.submit('disable',pid=op.policy_id).operation_id)
        before=len(self.primary.calls);self.run_op(self.submit('update',policy('rate_limit',8000),op.policy_id,2).operation_id);self.assertEqual(len(self.primary.calls),before)
        self.run_op(self.submit('enable',pid=op.policy_id).operation_id);self.run_op(self.submit('delete',pid=op.policy_id).operation_id)
    def test_group_lifecycle(self):
        op=self.submit(p=policy('load_profile'));self.run_op(op.operation_id);self.run_op(self.submit('delete',pid=op.policy_id).operation_id)
    def test_switch_meter(self):
        d=policy('rate_limit').model_dump(mode='json');d['proposal']={'target_type':'switch','switch':'s1','direction':'ingress','rate_kbps':10000,'match':None}
        op=self.submit(p=parse_policy(d));self.run_op(op.operation_id);self.run_op(self.submit('delete',pid=op.policy_id).operation_id)
    def test_delete_blocked_by_required_isolation(self):
        op=self.submit(p=policy());self.run_op(op.operation_id);self.constraint(expected='blocked')
        before=len(self.primary.calls);self.run_op(self.submit('delete',pid=op.policy_id).operation_id,'failed');self.assertEqual(len(self.primary.calls),before)
    def test_repair_exact_missing_group_flow(self):
        from app.policy.persistence.repositories.operation_repository import stage_operation
        op=self.submit(p=policy('load_profile'));self.run_op(op.operation_id)
        with self.factory.begin() as db:
            p=db.get(PolicyRecord,op.policy_id);flow=p.compiled_flows[0]
            repair=stage_operation(db,policy_id=p.id,operation_type='reconcile',requester_id='test:repair',idempotency_key=str(uuid4()),request_payload={},requested_revision_id=p.applied_revision_id,base_revision_id=p.applied_revision_id).operation
            repair.requested_state=repair.base_desired_state='enabled';rid=repair.id
            for d in DPIDS.values():db.add(ScopeReservation(network_id='diamond',dpid=d,operation_id=rid))
        self.primary.delete_flow(flow);before=len(self.primary.calls)
        self.run_op(rid);self.assertEqual(len(self.primary.calls),before+1);self.assertEqual(self.primary.calls[-1]['resource'],'flow')
    def test_hash_tamper(self):
        op=self.submit(p=policy())
        with self.factory.begin() as db:
            row=db.scalar(select(FlowDeployment).where(FlowDeployment.operation_id==op.operation_id).limit(1)) or db.scalar(select(FlowDeployment).limit(1));row.flow_spec={**row.flow_spec,'priority':1999}
        self.run_op(op.operation_id,'failed');self.assertFalse(self.primary.calls)
    def test_writer_lock(self):
        op=self.submit(p=policy())
        with execution_lock(self.factory):
            with self.assertRaises(OperationBusy):run_operation(op.operation_id,session_factory=self.factory,adapter=self.primary)
        self.assertFalse(self.primary.calls)
    def test_uncertain_write_quarantined(self):
        op=self.submit(p=policy());self.primary.fail_after=True;self.run_op(op.operation_id,'unresolved');self.assertEqual(len(self.primary.calls),1)
        with self.factory() as db:self.assertGreater(db.scalar(select(func.count()).select_from(ScopeReservation)),0)
        with self.assertRaises(OperationBusy):self.run_op(op.operation_id)


if __name__=='__main__':unittest.main()
