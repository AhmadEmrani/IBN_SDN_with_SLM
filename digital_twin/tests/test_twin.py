import os
import unittest
from copy import deepcopy
from datetime import datetime,timedelta,timezone
from unittest.mock import patch
from sqlalchemy import create_engine,select,func,event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi.testclient import TestClient
from digital_twin import models as m
from digital_twin.api import create_app
from digital_twin.store import publish,prune,status,get_topology,snapshot_body,entity_id
from digital_twin.collector import Source,config_row,validate_inventory
from digital_twin.canonical import digest
from digital_twin.replay import normalize,plan_result,norm_flow,norm_group,flow_text,meter_text,group_text
from digital_twin.constraints import Definition
from digital_twin.lab.inventory import rate_from_tc
from digital_twin.runtime.replica import comparison_inventory
from digital_twin.tests.fixtures import fixture,FakeSource

class DBTests(unittest.TestCase):
    def setUp(self):
        self.engine=create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
        @event.listens_for(self.engine,'connect')
        def fk(c,r):c.execute('PRAGMA foreign_keys=ON')
        m.Base.metadata.create_all(self.engine);self.f=sessionmaker(self.engine,expire_on_commit=False)
        self.src=FakeSource();self.called=[]
        def runtime(payload):self.called.append(payload);return {'status':'completed','structural_fidelity':True,'configuration_fidelity':True,'safety_decision':'not_evaluated_stage7'}
        self.client=TestClient(create_app(self.f,self.src,runtime,auto_start=False))
    def tearDown(self):self.client.close();self.engine.dispose()
    def sync(self):
        r=self.client.post('/api/v1/sync');self.assertEqual(r.status_code,200,r.text);return r.json()
    def count(self,model):
        with self.f() as db:return db.scalar(select(func.count()).select_from(model))
    def topo(self):return self.client.get('/api/v1/networks/arbitrary/topology').json()
    def constraint(self):
        t=self.topo();ids={x['name']:x['id'] for x in t['hosts']}
        return {'network_id':'arbitrary','name':'Protected service','severity':'error','spec':{'type':'reachability','traffic':{'source':ids['alice'],'destination':ids['bob'],'protocol':'tcp','destination_ports':[443]},'expected':'reachable'}}
    def test_unchanged_dedup(self):
        one=self.sync();two=self.sync();self.assertEqual(one['snapshot_id'],two['snapshot_id']);self.assertFalse(two['changed']);self.assertEqual(self.count(m.Snapshot),1);self.assertEqual(self.count(m.Component),4);self.assertEqual(self.count(m.SyncEvent),1)
    def test_changed_dedup_and_sql_inventory(self):
        a=self.sync();self.src.body=fixture(changed=True);b=self.sync();self.assertNotEqual(a['snapshot_id'],b['snapshot_id']);self.assertEqual(self.count(m.Snapshot),2);self.assertEqual(self.count(m.Component),5)
        self.assertEqual(self.count(m.Host),2);self.assertEqual(self.count(m.Port),4);self.assertEqual(self.count(m.Attachment),2);self.assertEqual(self.count(m.Link),3)
        with self.f() as db:self.assertEqual(snapshot_body(db,b['snapshot_id']),self.src.body)
    def test_constraint_versions(self):
        self.sync();d=self.constraint();r=self.client.post('/api/v1/constraints',json=d);self.assertEqual(r.status_code,201,r.text);v=r.json();self.assertEqual(v['target_status'],'current');self.assertEqual(self.count(m.ConstraintTarget),2)
        d['severity']='warning';p='/api/v1/constraints/'+v['id'];r=self.client.put(p,json=d,headers={'If-Match':'1'});self.assertEqual(r.status_code,200,r.text);self.assertEqual(r.json()['revision'],2)
        self.assertEqual(self.client.put(p,json=d,headers={'If-Match':'1'}).status_code,409);self.assertEqual(self.count(m.ConstraintRevision),2)
        profile=self.client.get('/api/v1/networks/arbitrary/constraint-profile').json();self.assertEqual(profile['version'],2)
    def test_stale_entity_and_explicit_disable(self):
        self.sync();d=self.constraint();r=self.client.post('/api/v1/constraints',json=d).json();self.src.body=fixture(epoch='epoch-b');self.sync();p='/api/v1/constraints/'+r['id'];self.assertEqual(self.client.get(p).json()['target_status'],'unknown');self.assertEqual(self.client.post('/api/v1/constraints',json=d).status_code,422)
        d['enabled']=False;self.assertEqual(self.client.put(p,json=d,headers={'If-Match':'1'}).status_code,200);self.assertEqual(self.client.get('/api/v1/networks/arbitrary/constraint-profile').json()['constraints'],[])
    def test_wrong_target_kind(self):
        self.sync();d=self.constraint();d['spec']['traffic']['source']=self.topo()['switches'][0]['id'];self.assertEqual(self.client.post('/api/v1/constraints',json=d).status_code,422)
    def test_ports_validate(self):
        self.sync();d=self.constraint();d['spec']['traffic']['protocol']='icmp';self.assertEqual(self.client.post('/api/v1/constraints',json=d).status_code,422)
    def test_failed_observation_does_not_refresh(self):
        self.sync();old=self.topo()['last_seen'];self.src.error=True;self.assertEqual(self.sync()['status'],'unavailable');t=self.topo();self.assertEqual(t['last_seen'],old);self.assertEqual(t['status'],'unavailable');self.assertEqual(self.client.post('/api/v1/constraints',json=self.constraint()).status_code,409)
    def test_network_switch(self):
        self.sync();self.src.body=fixture(network='next');self.sync();self.assertEqual(self.topo()['status'],'unavailable')
    def test_retention_protects_pin_and_head(self):
        first=self.sync()['snapshot_id'];self.client.put('/api/v1/snapshots/'+first+'/pin?pinned=true');self.src.body=fixture(changed=True);head=self.sync()['snapshot_id'];at=datetime.now(timezone.utc)+timedelta(days=10)
        with self.f.begin() as db:prune(db,at)
        self.assertEqual(self.count(m.Snapshot),2)
        self.client.put('/api/v1/snapshots/'+first+'/pin?pinned=false')
        with self.f.begin() as db:prune(db,at)
        self.assertEqual(self.count(m.Snapshot),1)
        with self.f() as db:self.assertIsNotNone(db.get(m.Snapshot,head))
    def test_retention_referenced_entities(self):
        self.sync();d=self.constraint();self.client.post('/api/v1/constraints',json=d);self.src.body=fixture(epoch='epoch-b');self.sync();at=datetime.now(timezone.utc)+timedelta(days=10)
        with self.f.begin() as db:prune(db,at)
        self.assertEqual(self.count(m.ConstraintTarget),2)
    def test_experiment_no_authorization(self):
        sid=self.sync()['snapshot_id'];r=self.client.post('/api/v1/experiments',json={'network_id':'arbitrary','snapshot_id':sid,'confirm_isolated_lab':True});self.assertEqual(r.status_code,200,r.text);self.assertEqual(r.json()['result']['safety_decision'],'not_evaluated_stage7');self.assertEqual(len(self.called),1);self.assertEqual(self.count(m.Experiment),1)
    def test_experiment_invalid_plan_no_worker(self):
        sid=self.sync()['snapshot_id'];r=self.client.post('/api/v1/experiments',json={'network_id':'arbitrary','snapshot_id':sid,'confirm_isolated_lab':True,'changes':[{'operation':'delete','resource':'meter','dpid':701,'spec':{'meter_id':4,'flags':['KBPS'],'bands':[{'type':'DROP','rate':5000}]}}]});self.assertEqual(r.status_code,422,r.text);self.assertFalse(self.called);self.assertEqual(self.count(m.Experiment),0)
    def test_experiment_confirmation_required(self):
        sid=self.sync()['snapshot_id'];self.assertEqual(self.client.post('/api/v1/experiments',json={'network_id':'arbitrary','snapshot_id':sid,'confirm_isolated_lab':False}).status_code,422)
    def test_telemetry_dedup_and_aggregation(self):
        body=fixture();at=datetime.now(timezone.utc).replace(minute=2,second=0,microsecond=0)
        def telemetry(rx,tx):return {'port':{'701':[{'port_no':5,'rx_bytes':rx,'tx_bytes':tx}]},'meter':{},'group':{}}
        with patch.dict(os.environ,{'TWIN_TELEMETRY_INTERVAL':'60'}):
            with self.f.begin() as db:publish(db,body,telemetry(100,200),None,at,at)
            with self.f.begin() as db:publish(db,body,telemetry(300,600),None,at+timedelta(seconds=60),at+timedelta(seconds=60))
        self.assertEqual(self.count(m.Snapshot),1);self.assertEqual(self.count(m.Telemetry),2)
        with self.f() as db:r=db.scalar(select(m.TelemetryAggregate));self.assertEqual((r.rx_bytes,r.tx_bytes,r.seconds),('200','400',60))
    def test_payload_budget_preserves_head(self):
        old=self.sync()['snapshot_id'];self.src.body=fixture(changed=True);head=self.sync()['snapshot_id']
        with patch.dict(os.environ,{'TWIN_COMPONENT_BUDGET_BYTES':'1'}):
            with self.f.begin() as db:out=prune(db)
        self.assertTrue(out['budget_exceeded']);self.assertEqual(self.count(m.Snapshot),1)
        with self.f() as db:self.assertIsNotNone(db.get(m.Snapshot,head));self.assertIsNone(db.get(m.Snapshot,old))
    def test_physical_graph_api(self):
        self.sync();r=self.client.get('/api/v1/networks/arbitrary/graph').json()
        self.assertEqual(len(r['nodes']),4);self.assertEqual(len(r['edges']),3);self.assertEqual(len(r['physical_connected_components']),1)
        self.assertIn('not policy reachability',r['note'])
    def test_catalog_schema(self):
        r=self.client.get('/api/v1/constraint-types').json();self.assertFalse(r['evaluation_available']);self.assertIn('oneOf',r['definition_schema']['properties']['spec']);self.assertEqual(len(r['types']),8)

class PureTests(unittest.TestCase):
    def setUp(self):self.body=fixture();self.base=normalize(self.body);self.inv=self.body['inventory']
    def meter(self):return {'meter_id':5,'flags':['KBPS','STATS'],'bands':[{'type':'DROP','rate':5000,'burst_size':0}]}
    def flow(self):return {'cookie':10,'table_id':0,'priority':800,'match':{'eth_type':2048,'ip_proto':17,'ipv4_src':'10.8.0.1/32'},'actions':[{'type':'METER','meter_id':5},{'type':'OUTPUT','port':7}]}
    def change(self,op,kind,spec):return {'operation':op,'resource':kind,'dpid':701,'spec':spec}
    def test_meter_then_flow_add_delete(self):
        mtr=self.change('add','meter',self.meter());fl=self.change('add','flow',self.flow());res,ops=plan_result(self.base,self.inv,[mtr,fl]);self.assertEqual(len(ops),2);self.assertEqual(len(res['flow']['701']),2)
        rev,_=plan_result(res,self.inv,[{**fl,'operation':'delete'},{**mtr,'operation':'delete'}]);self.assertEqual(rev,self.base)
    def test_invalid_order(self):
        with self.assertRaisesRegex(ValueError,'missing_meter'):plan_result(self.base,self.inv,[self.change('add','flow',self.flow())])
    def test_strict_conflict(self):
        f=self.base['flow']['701'][0]
        with self.assertRaisesRegex(ValueError,'slot_conflict'):plan_result(self.base,self.inv,[self.change('add','flow',f)])
        with self.assertRaisesRegex(ValueError,'delete_mismatch'):plan_result(self.base,self.inv,[self.change('delete','flow',{**f,'cookie':999})])
    def test_unknown_match_or_action(self):
        for extra in ({'match':{'metadata':1}},{'actions':['NORMAL']},{'hard_timeout':10},{'flags':1}):
            with self.assertRaises(ValueError):norm_flow({**self.flow(),**extra})
    def test_group_replay(self):
        group={'group_id':9,'type':'SELECT','buckets':[{'weight':70,'actions':['OUTPUT:7']},{'weight':30,'actions':['OUTPUT:5']}]}
        r,_=plan_result(self.base,self.inv,[self.change('add','group',group)]);self.assertEqual(r['groupdesc']['701'][0]['buckets'][0]['weight'],70);self.assertIn('bucket=weight:70',group_text(norm_group(group)))
    def test_command_rendering(self):
        self.assertIn('meter=5,kbps,stats,bands=type=drop,rate=5000',meter_text({'meter_id':5,'flags':['KBPS','STATS'],'bands':[{'rate':5000,'burst_size':0}]}));self.assertIn('actions=meter:5,output:7',flow_text(norm_flow(self.flow())));self.assertIn('/0xffffffffffffffff',flow_text(norm_flow(self.flow()),True))
    def test_topology_unmapped_port_rejected(self):
        inv=deepcopy(self.inv);inv['links'].pop()
        with self.assertRaises(ValueError):validate_inventory(inv)
    def test_arbitrary_order_normalized(self):
        inv=deepcopy(self.inv);inv['switches'].reverse();inv['links'].reverse();self.assertEqual(validate_inventory(inv),self.inv)
    def test_comparison_labels_only(self):
        inv=deepcopy(self.inv);inv['namespace']='net:[999]';inv['switches'][0]['name']='random';self.assertEqual(comparison_inventory(inv),comparison_inventory(self.inv))
        inv['ports'][0]['up']=False;self.assertNotEqual(comparison_inventory(inv),comparison_inventory(self.inv))
    def test_tc_unsupported(self):
        self.assertEqual(rate_from_tc({'classes':[{'kind':'htb','options':{'rate':6250000}}],'qdiscs':[{'kind':'htb'}]}),(50.0,True));self.assertEqual(rate_from_tc({'classes':[],'qdiscs':[{'kind':'netem'}]}),(None,False))
    def test_counters_not_config(self):
        f=self.body['flow']['701'][0];self.assertEqual(config_row('flow',{**f,'packet_count':50,'byte_count':100,'duration_sec':10}),config_row('flow',{**f,'packet_count':100}))
    def test_source_double_read(self):
        body=fixture();calls=[]
        def getter(base,path):
            calls.append(path)
            if path=='/inventory':return body['inventory']
            if path=='/stats/switches':return [701,902]
            _,_,kind,dpid=path.split('/')
            return {dpid:body.get(kind,{}).get(dpid,[])}
        state,*_=Source(getter=getter).collect();self.assertEqual(state['inventory'],body['inventory']);self.assertEqual(calls.count('/inventory'),3);self.assertEqual(calls.count('/stats/flow/701'),2)
    def test_source_rejects_unstable(self):
        body=fixture();count=0
        def getter(base,path):
            nonlocal count
            if path=='/inventory':return body['inventory']
            if path=='/stats/switches':return [701,902]
            _,_,kind,dpid=path.split('/')
            if kind=='flow' and dpid=='701':
                count+=1;return {dpid:[{**body[kind][dpid][0],'cookie':count}]}
            return {dpid:body.get(kind,{}).get(dpid,[])}
        with self.assertRaisesRegex(ValueError,'unstable'):Source(getter=getter).collect()

class RefactorTests(unittest.TestCase):
    def test_old_tc_text(self):
        state={'classes':[{'kind':'htb','text':'class htb 5:1 root prio 0 rate 50Mbit ceil 50Mbit burst 15Kb cburst 15Kb'}],'qdiscs':[{'kind':'htb'}],'filters':''}
        self.assertEqual(rate_from_tc(state),(50.0,True));state['filters']='filter unexpected';self.assertEqual(rate_from_tc(state),(None,False))
    def test_controller_output_scope(self):
        f={'cookie':0,'table_id':0,'priority':0,'match':{},'actions':['OUTPUT:CONTROLLER']};self.assertEqual(norm_flow(f)['actions'][0]['port'],0xfffffffd)
        with self.assertRaisesRegex(ValueError,'unsupported_controller_action'):norm_flow({**f,'priority':1})
    def test_runtime_namespace_refusal(self):
        from digital_twin.runtime.replica import execute
        body=fixture();req={'network_id':'arbitrary','snapshot_id':'test','confirm_isolated_lab':True}
        with patch.dict(os.environ,{'LLNET_TWIN_RUNTIME':'isolated'}),patch('digital_twin.runtime.replica.os.readlink',return_value=body['inventory']['namespace']),patch('digital_twin.runtime.replica.cmd') as cmd:
            with self.assertRaisesRegex(RuntimeError,'primary_namespace_detected'):execute(body,req)
            cmd.assert_not_called()
    def test_runtime_foreign_bridge_refusal(self):
        from digital_twin.runtime.replica import execute
        body=fixture();req={'network_id':'arbitrary','snapshot_id':'test','confirm_isolated_lab':True}
        with patch.dict(os.environ,{'LLNET_TWIN_RUNTIME':'isolated'}),patch('digital_twin.runtime.replica.os.readlink',return_value='net:[1]'),patch('digital_twin.runtime.replica.cmd',return_value='foreign') as cmd:
            with self.assertRaisesRegex(RuntimeError,'replica_not_empty'):execute(body,req)
            cmd.assert_called_once_with('ovs-vsctl','list-br')
    def test_group_reference_required(self):
        base=fixture();state=normalize(base);f={'cookie':4,'table_id':0,'priority':99,'match':{},'actions':['GROUP:22']}
        with self.assertRaisesRegex(ValueError,'missing_group_reference'):plan_result(state,base['inventory'],[{'operation':'add','resource':'flow','dpid':701,'spec':f}])
    def test_port_on_wrong_switch(self):
        base=fixture();state=normalize(base);f={'cookie':4,'table_id':0,'priority':99,'match':{},'actions':['OUTPUT:9']}
        with self.assertRaisesRegex(ValueError,'output_port_not_found'):plan_result(state,base['inventory'],[{'operation':'add','resource':'flow','dpid':701,'spec':f}])

if __name__=='__main__':unittest.main()
