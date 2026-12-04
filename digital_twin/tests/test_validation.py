"""Validation logic, persistence and failure modes; no real OVS required."""
import os
import unittest
from copy import deepcopy
from datetime import datetime,timezone,timedelta
from unittest.mock import patch
from fastapi.testclient import TestClient
from sqlalchemy import create_engine,event,select,func
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from digital_twin import models as m
from digital_twin.api import create_app
from digital_twin.canonical import digest
from digital_twin.constraints import Traffic,Definition,save
from digital_twin.replay import normalize,plan_result
from digital_twin.store import prune
from digital_twin.tests.fixtures import fixture,FakeSource
from digital_twin.validation.contracts import ValidationRequest
from digital_twin.validation.workload import Stream,Workload
from digital_twin.validation.forwarding import Forwarding,link_key
from digital_twin.validation.evaluators import (Budget,Evidence,Planner,distribution,evaluate_path,route_evaluation,representative,traffic_overlap,utilization,safe)
from digital_twin.validation.engine import decision
from digital_twin.validation.measurements import differences,receiver_mbps,iperf_mbps
from digital_twin.validation.plan import bundle_changes


def base_fixture(parallel=False):
    body=fixture();inv=body['inventory']
    # Add static return path (the original fixture was deliberately one-way).
    mac=next(h['mac'] for h in inv['hosts'] if h['name']=='alice')
    for d,port in [(701,5),(902,3)]:body['flow'][str(d)].append({'cookie':3,'table_id':0,'priority':10,'match':{'eth_dst':mac},'actions':[f'OUTPUT:{port}']})
    if parallel:
        for d,p in [(701,8),(902,4)]:
            value={'dpid':d,'number':p,'name':f'p{d}-{p}','up':True,'mac':f'02:00:00:{d%256:02x}:00:{p:02x}'};inv['ports'].append(value)
            body['portdesc'][str(d)].append({'port_no':p,'name':value['name'],'hw_addr':value['mac'],'config':0,'state':4})
        inv['links'].append({'a':{'kind':'port','dpid':701,'port':8,'host':None},'b':{'kind':'port','dpid':902,'port':4,'host':None},'bandwidth_mbps':50.0,'tc_a':{'qdiscs':[],'classes':[]},'tc_b':{'qdiscs':[],'classes':[]},'reconstruction_supported':True})
    return body


def switch_fixture():
    body=base_fixture();inv=body['inventory']
    h={'name':'charlie','ip':'10.8.0.3/24','mac':'02:00:00:00:00:03','interface':'charlie-eth0','up':True,'neighbors':{},'routes':[]}
    p={'dpid':902,'number':11,'name':'p902-11','up':True,'mac':'02:00:00:86:00:0b'}
    inv['hosts'].append(h);inv['ports'].append(p);inv['links'].append({'a':{'kind':'host','host':'charlie','dpid':None,'port':None},'b':{'kind':'port','dpid':902,'port':11,'host':None},'bandwidth_mbps':None,'tc_a':{'qdiscs':[],'classes':[]},'tc_b':{'qdiscs':[],'classes':[]},'reconstruction_supported':True})
    body['portdesc']['902'].append({'port_no':11,'name':p['name'],'hw_addr':p['mac'],'config':0,'state':4})
    body['flow']['902'].append({'cookie':3,'table_id':0,'priority':10,'match':{'eth_dst':h['mac']},'actions':['OUTPUT:11']})
    for r in body['flow']['701']:r['table_id']=1
    body['flow']['701'].append({'cookie':5,'table_id':0,'priority':10,'match':{},'actions':['GOTO_TABLE:1']})
    return body


def traffic(src='alice',dst='bob',proto='tcp',port=443,**kw):return {'source':src,'destination':dst,'protocol':proto,'destination_ports':[port] if port is not None else None,**kw}
def flow(match,actions,dpid=701,priority=1100,cookie=99):return {'operation':'add','resource':'flow','dpid':dpid,'spec':{'cookie':cookie,'table_id':0,'priority':priority,'match':match,'actions':actions}}
def firewall_change():return flow({'eth_type':2048,'ip_proto':6,'tcp_dst':443,'ipv4_src':'10.8.0.1/32','ipv4_dst':'10.8.0.2/32'},[])
def fw():return {'type':'firewall','traffic':traffic(),'expected':'blocked','controls':[traffic(port=444)]}
def rate_stream(src='alice',dst='bob',port=5243,kind='udp_rate',**kw):return {'source':src,'destination':dst,'kind':kind,'port':port,'offered_mbps':20.0,'duration_seconds':3,**kw}
def meter_changes(switch=False):
    return [{'operation':'add','resource':'meter','dpid':701,'spec':{'meter_id':7,'flags':['KBPS','STATS'],'bands':[{'type':'DROP','rate':10000 if switch else 5000,'burst_size':0}]}},flow({'eth_type':2048} if switch else {'eth_type':2048,'ip_proto':17,'ipv4_src':'10.8.0.1/32','ipv4_dst':'10.8.0.2/32'},[{'type':'METER','meter_id':7},({'type':'GOTO_TABLE','table_id':1} if switch else {'type':'OUTPUT','port':7})],priority=800)]
def rate_expected(switch=False):return {'type':'rate_limit','target_type':'switch' if switch else 'flow','dpid':701,'rate_kbps':10000 if switch else 5000,'workload':{'streams':[rate_stream()]+([rate_stream(port=5244)] if switch else [])},'controls':[{'streams':[rate_stream('bob','charlie' if switch else 'alice',5245)]}]}
def group_changes():
    return [{'operation':'add','resource':'group','dpid':701,'spec':{'group_id':7,'type':'SELECT','buckets':[{'weight':w,'watch_port':4294967295,'watch_group':4294967295,'actions':[{'type':'OUTPUT','port':p}]} for p,w in [(7,70),(8,30)]]}},flow({'eth_type':2048,'ip_proto':17,'ipv4_src':'10.8.0.1/32','ipv4_dst':'10.8.0.2/32'},[{'type':'GROUP','group_id':7}],priority=800)]
def group_expected():return {'type':'load_profile','dpid':701,'ports':[{'port':7,'weight':70},{'port':8,'weight':30}],'workload':{'streams':[rate_stream(kind='udp_fanout',source_port=55000,fanout=32)]},'controls':[{'streams':[rate_stream('bob','alice',5245)]}]}
def request(sid,changes=None,expected=None,workloads=None,operation='create'):
    changes=changes or [firewall_change()];expected=expected or fw();definition={'policy':{'type':expected['type'],'name':'test'},'scope':{'network_id':'arbitrary','switches':['701']}}
    if expected['type']=='firewall':
        t=deepcopy(expected['traffic']);t.update(source={'value':'10.8.0.1/32'},destination={'value':'10.8.0.2/32'});definition.update(match=t,action={'type':'deny'})
    elif expected['type']=='rate_limit':definition['proposal']={'target_type':expected['target_type'],'rate_kbps':expected['rate_kbps'],'direction':'ingress','switch':'edge-west','match':None if expected['target_type']=='switch' else traffic(proto='udp',port=None)}
    else:definition['proposal']={'switch':'edge-west','match':traffic(proto='udp',port=None),'port_weights':expected['ports']}
    return {'network_id':'arbitrary','snapshot_id':sid,'definition':definition,'binding':{'operation_id':'test-op','revision_id':'test-rev','definition_hash':digest(definition),'plan_hash':digest(changes),'operation_type':operation},'changes':changes,'expected':expected,'workloads':workloads or [],'confirm_isolated_lab':True}

class FakeRuntime:
    def __init__(self):self.calls=[];self.mutate=None;self.hook=None;self.distribution=[700,300];self.control_rate=19.9;self.sender_rate=20.0
    def __call__(self,payload):
        self.calls.append(payload);body=payload['snapshot'];req=payload['request'];base=normalize(body);final,_=plan_result(base,body['inventory'],req['changes'])
        # Explicit test doubles, not an actual runtime fidelity claim.
        has_fw=any(c['resource']=='flow' and c['spec']['match'].get('tcp_dst')==443 and not c['spec']['actions'] for c in req['changes'])
        metered=any(c['resource']=='meter' for c in req['changes']);group=any(c['resource']=='group' for c in req['changes'])
        def measure(after):
            out=[]
            for w in req['workloads']:
                rows=[];delta={'port':{},'meter':{},'group':{}}
                for s in w['streams']:
                    if s['kind'] in ('tcp_echo','udp_echo','ping'):
                        value={'reachable':not (has_fw and after and s['kind']=='tcp_echo' and s['port']==443 and s['source']=='alice')}
                    else:
                        value={'receiver_mbps':5.3 if metered and after and s['source']=='alice' else self.control_rate if after and s['source']=='bob' else 19.9,'sender_mbps':self.sender_rate}
                        if s['kind']=='udp_fanout':value.update(sent_streams=32,received_streams=32)
                    rows.append({'stream':s,'result':value})
                for p in body['inventory']['ports']:delta['port'][f"{p['dpid']}:{p['number']}"]={'rx_bytes':1000000,'tx_bytes':1000000,'sample_seconds':4.0}
                if metered and after:delta['meter']['701:7']={'drops':100,'sample_seconds':4.0}
                if group and after:delta['group']['701:7']={'buckets':self.distribution,'sample_seconds':4.0}
                out.append({'workload_hash':digest(w),'streams':rows,'counter_delta':delta,'counter_error':None,'window_seconds':4.0,'overlap_seconds':3.0})
            return out
        result={'status':'completed','structural_fidelity':True,'configuration_fidelity':True,'baseline_hash':digest(base),'hypothetical_hash':digest(final),'verified_steps':len(req['changes']),'change_count':len(req['changes']),'replica_namespace':'net:[987654]','measurements_before':measure(False),'measurements_after':measure(True)}
        if self.hook:self.hook()
        if self.mutate:self.mutate(result)
        return result

class ValidationAPITests(unittest.TestCase):
    def setUp(self):
        self.db=create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
        @event.listens_for(self.db,'connect')
        def fk(c,r):c.execute('PRAGMA foreign_keys=ON')
        m.Base.metadata.create_all(self.db);self.f=sessionmaker(self.db,expire_on_commit=False);self.source=FakeSource(base_fixture());self.runtime=FakeRuntime();self.app=create_app(self.f,self.source,self.runtime,auto_start=False);self.client=TestClient(self.app)
        self.sid=self.sync()
    def tearDown(self):self.client.close();self.db.dispose()
    def sync(self):return self.client.post('/api/v1/sync').json()['snapshot_id']
    def top(self):return self.client.get('/api/v1/networks/arbitrary/topology').json()
    def constraint(self,spec,severity='error'):
        data={'network_id':'arbitrary','name':'test constraint','severity':severity,'spec':spec}
        r=self.client.post('/api/v1/constraints',json=data);self.assertEqual(r.status_code,201,r.text);return r.json()
    def constraint_traffic(self,port=443,proto='tcp'):
        ids={h['name']:h['id'] for h in self.top()['hosts']};return traffic(ids['alice'],ids['bob'],proto,port)
    def validate(self,body=None,expected='PASS'):
        r=self.client.post('/api/v1/validations',json=body or request(self.sid));self.assertEqual(r.status_code,200,r.text);out=r.json();report=out['result'];self.assertEqual(report['decision'],expected,report);self.assertIs(report['deployment_authorized'],False);self.assertIsNone(report['valid_until']);self.assertEqual(digest({k:v for k,v in report.items() if k!='report_hash'}),report['report_hash']);return out
    def test_firewall_pass_persist_and_list(self):
        self.constraint({'type':'resource_integrity','switch':self.top()['switches'][0]['id']})
        out=self.validate();r=out['result'];self.assertEqual(len(r['checks']),2);self.assertEqual(r['checks'][0]['baseline']['status'],'FAIL');self.assertEqual(r['checks'][0]['hypothetical']['status'],'PASS');self.assertEqual(r['system_check']['status'],'PASS');self.assertEqual(self.client.get('/api/v1/validations/'+out['id']).json()['result'],r);self.assertEqual(self.client.get('/api/v1/networks/arbitrary/validations').json()[0]['decision'],'PASS')
    def test_mandatory_conflict(self):
        c=self.constraint({'type':'reachability','traffic':self.constraint_traffic(),'expected':'reachable'});r=self.validate(expected='FAIL')['result'];row=next(x for x in r['checks'] if x['id']==c['id']);self.assertEqual((row['baseline']['status'],row['hypothetical']['status']),('PASS','FAIL'))
    def test_warning_conflict(self):
        self.constraint({'type':'reachability','traffic':self.constraint_traffic(),'expected':'reachable'},'warning');r=self.validate()['result'];self.assertEqual(r['warning_count'],1)
    def test_repair_existing_violation_by_policy(self):
        c=self.constraint({'type':'reachability','traffic':self.constraint_traffic(),'expected':'blocked'});r=self.validate()['result'];row=next(x for x in r['checks'] if x['id']==c['id']);self.assertEqual((row['baseline']['status'],row['hypothetical']['status']),('FAIL','PASS'))
    def test_active_constraint_budget_fails_closed(self):
        for _ in range(2):self.constraint({'type':'resource_integrity','switch':self.top()['switches'][0]['id']})
        with patch('digital_twin.validation.engine.MAX_ACTIVE_CONSTRAINTS',1):
            r=self.validate(expected='UNKNOWN')['result'];self.assertEqual(r['unassessed_constraints'],1);self.assertFalse(self.runtime.calls)
    def test_stale_constraint_target(self):
        self.constraint({'type':'reachability','traffic':self.constraint_traffic(),'expected':'reachable'});self.source.body['inventory']['epoch']='new-epoch';self.sid=self.sync();self.validate(expected='UNKNOWN')
    def test_stale_snapshot(self):
        self.source.body['inventory']['epoch']='new-epoch';self.sync();self.validate(expected='UNKNOWN');self.assertFalse(self.runtime.calls)
    def test_no_runtime_for_conflict(self):
        body=request(self.sid,[flow({'eth_dst':'02:00:00:00:00:02'},[{'type':'OUTPUT','port':7}],priority=10)]);r=self.validate(body,'FAIL')['result'];self.assertEqual(r['system_check']['reason'],'strict_change_plan_rejected');self.assertFalse(self.runtime.calls)
    def test_definition_hash_binding_rejected(self):
        body=request(self.sid);body['definition']['policy']['name']='tampered';self.assertEqual(self.client.post('/api/v1/validations',json=body).status_code,422)
    def test_expectation_mismatch_blocks_pass(self):
        body=request(self.sid);body['expected']['traffic']['destination_ports']=[444];body['expected']['controls']=[traffic(port=445)];self.validate(body,'UNKNOWN')
    def test_hash_binding_rejected(self):
        body=request(self.sid);body['binding']['plan_hash']='0'*64;self.assertEqual(self.client.post('/api/v1/validations',json=body).status_code,422);self.assertFalse(self.runtime.calls)
    def test_caller_cannot_supply_result(self):
        body=request(self.sid);body['result']={'decision':'PASS'};self.assertEqual(self.client.post('/api/v1/validations',json=body).status_code,422)
    def test_missing_measurements(self):
        self.runtime.mutate=lambda r:r.update(measurements_after=[]);self.validate(expected='UNKNOWN')
    def test_missing_measurements_warning_nonblocking(self):
        c=self.constraint({'type':'minimum_throughput','traffic':self.constraint_traffic(5243,'udp'),'threshold_mbps':5.0,'offered_mbps':20.0,'duration_seconds':3},'warning')
        self.runtime.mutate=lambda r:r.update(measurements_after=[w for w in r['measurements_after'] if w['streams'][0]['stream']['kind']!='udp_rate']);out=self.validate()['result'];self.assertEqual(next(x for x in out['checks'] if x['id']==c['id'])['decision']['status'],'UNKNOWN')
    def test_invalid_fidelity(self):
        self.runtime.mutate=lambda r:r.update(configuration_fidelity=False);self.validate(expected='UNKNOWN')
    def test_hash_mismatch(self):
        self.runtime.mutate=lambda r:r.update(hypothetical_hash='0'*64);self.validate(expected='UNKNOWN')
    def test_wrong_namespace(self):
        self.runtime.mutate=lambda r:r.update(replica_namespace=self.source.body['inventory']['namespace']);self.validate(expected='UNKNOWN')
    def test_unverified_step(self):
        self.runtime.mutate=lambda r:r.update(verified_steps=0);self.validate(expected='UNKNOWN')
    def test_snapshot_changes_during_runtime(self):
        self.runtime.hook=lambda:self.source.body['inventory'].update(epoch='new-epoch');r=self.validate(expected='UNKNOWN')['result'];self.assertEqual(r['system_check']['reason'],'network_or_constraint_profile_changed_during_validation')
    def test_constraint_changes_during_runtime(self):
        d=Definition.model_validate({'network_id':'arbitrary','name':'new constraint','severity':'error','spec':{'type':'resource_integrity','switch':self.top()['switches'][0]['id']}})
        def hook():
            with self.f.begin() as db:save(db,d)
        self.runtime.hook=hook;self.validate(expected='UNKNOWN')
    def test_delete_transition_deferred(self):
        self.validate(request(self.sid,operation='delete'),'UNKNOWN');self.assertFalse(self.runtime.calls)
    def test_rate_policy(self):self.validate(request(self.sid,meter_changes(),rate_expected()))
    def test_rate_controls_fail(self):
        self.runtime.control_rate=3.0;self.validate(request(self.sid,meter_changes(),rate_expected()),'FAIL')
    def test_rate_no_drop_evidence(self):
        def mutate(r):
            for w in r['measurements_after']:w['counter_delta']['meter']={}
        self.runtime.mutate=mutate;self.validate(request(self.sid,meter_changes(),rate_expected()),'UNKNOWN')
    def test_switch_aggregate(self):
        self.source.body=switch_fixture();self.sid=self.sync();self.validate(request(self.sid,meter_changes(True),rate_expected(True)))
    def test_switch_no_overlap(self):
        self.source.body=switch_fixture();self.sid=self.sync()
        def mutate(r):
            for w in r['measurements_after']:w['overlap_seconds']=0
        self.runtime.mutate=mutate;self.validate(request(self.sid,meter_changes(True),rate_expected(True)),'UNKNOWN')
    def test_group_pass_and_fail(self):
        self.source.body=base_fixture(True);self.sid=self.sync();self.validate(request(self.sid,group_changes(),group_expected()));self.runtime.distribution=[1000,0];self.validate(request(self.sid,group_changes(),group_expected()),'FAIL')
    def test_group_unused(self):
        self.source.body=base_fixture(True);self.sid=self.sync();self.validate(request(self.sid,group_changes()[:1],group_expected()),'FAIL')
    def test_all_path_constraints(self):
        top=self.top();switch=next(s['id'] for s in top['switches'] if s['dpid']==902)
        self.constraint({'type':'required_path','traffic':self.constraint_traffic(444),'target_kind':'switch','target':switch})
        self.constraint({'type':'forbidden_path','traffic':self.constraint_traffic(443),'target_kind':'switch','target':switch})
        r=self.validate()['result'];self.assertEqual([x['decision']['status'] for x in r['checks']],['PASS','PASS','PASS'])
    def test_minimum_and_maximum(self):
        for kind,threshold in [('minimum_throughput',5.0),('maximum_throughput',19.95)]:self.constraint({'type':kind,'traffic':self.constraint_traffic(5243,'udp'),'threshold_mbps':threshold,'offered_mbps':20.0,'duration_seconds':3})
        self.validate();self.runtime.sender_rate=10.0;self.validate(expected='UNKNOWN')
    def test_link_workload_required(self):
        self.constraint({'type':'link_utilization','link':self.top()['links'][0]['id'],'maximum_percent':80.0,'direction':'both'});self.validate(expected='UNKNOWN')
    def test_link_utilization(self):
        self.source.body=base_fixture(True);self.sid=self.sync();link=next(l for l in self.top()['links'] if l['bandwidth_mbps']==50.0);self.constraint({'type':'link_utilization','link':link['id'],'maximum_percent':80.0,'direction':'both'});self.validate(request(self.sid,workloads=[{'streams':[rate_stream()]}]));
    def test_group_constraint(self):
        self.source.body=base_fixture(True);self.sid=self.sync();t=self.top();ports=[next(p['id'] for p in t['ports'] if p['dpid']==701 and p['number']==port) for port in (7,8)];self.constraint({'type':'group_distribution','switch':next(s['id'] for s in t['switches'] if s['dpid']==701),'traffic':self.constraint_traffic(5243,'udp'),'ports':ports,'weights':[70,30],'tolerance_percentage_points':15.0});self.validate(request(self.sid,group_changes(),group_expected()))
    def test_retention_and_interrupted_recovery(self):
        out=self.validate();self.source.body['inventory']['epoch']='later';self.sync()
        with self.f.begin() as db:
            row=db.get(m.ValidationRun,out['id']);row.status='running';row.created_at=datetime.now(timezone.utc)-timedelta(days=10);prune(db);self.assertIsNotNone(db.get(m.Snapshot,self.sid))
        with patch.dict(os.environ,{'TWIN_AUTO_SYNC':'false'}):self.app.state.service.start()
        with self.f() as db:self.assertEqual(db.get(m.ValidationRun,out['id']).status,'interrupted');self.assertEqual(db.get(m.ValidationRun,out['id']).result['decision'],'UNKNOWN')
        with self.f.begin() as db:prune(db);self.assertIsNone(db.get(m.ValidationRun,out['id']))

class LogicTests(unittest.TestCase):
    def test_compiler_plan_conversion(self):
        old={'flows':[{'dpid':701,'cookie':1}],'resources':[{'kind':'meter','spec':{'dpid':701,'meter_id':1}}]};new={'flows':[{'dpid':902,'cookie':2}],'resources':[{'kind':'group','spec':{'dpid':902,'group_id':2}}]};out=bundle_changes(old,new);self.assertEqual([(x['operation'],x['resource']) for x in out],[('delete','flow'),('delete','meter'),('add','group'),('add','flow')]);self.assertNotIn('dpid',out[-1]['spec']);self.assertIn('dpid',new['flows'][0])
    def test_packet_classes_partition_ports(self):
        body=base_fixture();state=normalize(body);final,_=plan_result(state,body['inventory'],[firewall_change()]);f=Forwarding(final,body['inventory']);t=Traffic.model_validate(traffic(port=None));classes=f.classes(t);self.assertIn(443,{x[4] for x in classes});self.assertTrue(any(x[4]!=443 for x in classes));self.assertEqual(route_evaluation(f,t,'reachable')['status'],'FAIL')
    def test_unknown_controller(self):
        body=base_fixture();state=normalize(body);state['flow']['701']=[{'cookie':0,'table_id':0,'priority':0,'match':{},'actions':[{'type':'OUTPUT','port':4294967293}]}];self.assertEqual(route_evaluation(Forwarding(state,body['inventory']),Traffic.model_validate(traffic()),'reachable')['status'],'UNKNOWN')
    def test_path_select_all_possible_branches(self):
        body=base_fixture(True);state=normalize(body);final,_=plan_result(state,body['inventory'],group_changes());f=Forwarding(final,body['inventory']);t=Traffic.model_validate(traffic(proto='udp',port=5243));self.assertEqual(evaluate_path(f,t,('port',701,7),True)['status'],'FAIL');self.assertEqual(evaluate_path(f,t,('port',701,8),False)['status'],'FAIL');self.assertEqual(evaluate_path(f,t,('switch',902),True)['status'],'PASS')
    def test_concurrent_switch_control_must_avoid_metered_path(self):
        body=switch_fixture();state=normalize(body);final,_=plan_result(state,body['inventory'],meter_changes(True));f=Forwarding(final,body['inventory'])
        # A reverse cross-edge flow still traverses the aggregate meter;
        # the same-edge Bob->Charlie control does not.
        self.assertTrue(all(('meter',701,7) in r['path'] for r in f.analyze(Traffic.model_validate(traffic('bob','alice','udp',5245)))))
        self.assertTrue(all(('meter',701,7) not in r['path'] for r in f.analyze(Traffic.model_validate(traffic('bob','charlie','udp',5245)))))
    def test_counter_deltas_reset_and_sentinel(self):
        a={'port':{'ok':{'rx_bytes':10,'at':1.0},'reset':{'rx_bytes':30,'at':1.0},'unsupported':{'rx_bytes':2**64-1,'at':1.0}}};b={'port':{'ok':{'rx_bytes':20,'at':3.0},'reset':{'rx_bytes':1,'at':3.0},'unsupported':{'rx_bytes':2**64-1,'at':3.0}}};self.assertEqual(differences(a,b),{'port':{'ok':{'rx_bytes':10,'sample_seconds':2.0}}})
    def test_receiver_parsing_older_iperf(self):
        data={'end':{'sum':{'bytes':0}},'intervals':[{'sum':{'bytes':1000000,'seconds':2.0,'sender':False}}]};self.assertEqual(receiver_mbps(data),4.0)
        with self.assertRaises(ValueError):receiver_mbps({'end':{'sum_received':{'bytes':100,'seconds':1.0,'sender':True}}})
    def test_sender_parsing(self):self.assertEqual(iperf_mbps({'end':{'sum_sent':{'bytes':2500000,'seconds':1.0,'sender':True}}},True),20.0)
    def test_evidence_duplicate_and_mismatch(self):
        w=Workload(streams=[Stream(source='alice',destination='bob',kind='udp_rate')]);r={'workload_hash':w.key,'streams':[{'stream':w.streams[0].model_dump(mode='json'),'result':{'receiver_mbps':5.0}}]};self.assertEqual(Evidence([r],{w.key:w}).rates(w.key),5.0)
        with self.assertRaises(ValueError):Evidence([r,r],{w.key:w}).get(w.key)
        r['streams'][0]['stream']['port']=9999
        with self.assertRaises(ValueError):Evidence([r],{w.key:w}).get(w.key)
    def test_budget_is_atomic(self):
        b=Budget();ws=[Workload(streams=[Stream(source='a',destination='b',kind='udp_rate',port=5000+i,duration_seconds=15)]) for i in range(5)]
        with self.assertRaises(ValueError):b.many(ws)
        self.assertEqual(b.workloads,{})
    def test_collision_and_fanout_bounds(self):
        with self.assertRaises(ValueError):Workload(streams=[Stream(source='a',destination='b',kind='udp_rate'),Stream(source='c',destination='b',kind='udp_rate')])
        with self.assertRaises(ValueError):Stream(source='a',destination='b',kind='udp_fanout',source_port=65530,fanout=32)
    def test_decision_mandatory_and_warning(self):
        sys={'status':'PASS'};row=lambda severity,status:{'severity':severity,'decision':{'status':status}}
        self.assertEqual(decision([row('error','PASS'),row('warning','FAIL')],sys),'PASS');self.assertEqual(decision([row('error','UNKNOWN')],sys),'UNKNOWN');self.assertEqual(decision([row('error','PASS')],{'status':'UNKNOWN'}),'UNKNOWN');self.assertEqual(decision([row('error','FAIL'),row('error','UNKNOWN')],sys),'FAIL');self.assertEqual(decision([],sys),'UNKNOWN')
