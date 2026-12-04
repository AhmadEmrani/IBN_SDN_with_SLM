#!/usr/bin/env python3
"""Live acceptance; no handwritten topology in Twin; primary only measured, never modified."""
import argparse
import json
import os
import subprocess
import sys
import time
from ipaddress import IPv4Interface
from urllib.request import Request,build_opener,ProxyHandler
from urllib.error import HTTPError
from uuid import uuid4

BASE=os.getenv('TWIN_TEST_URL','http://127.0.0.1:8070')

def req(path,method='GET',body=None,headers=None,timeout=450):
    h={'Content-Type':'application/json',**(headers or {})}
    r=Request(BASE+'/api/v1'+path,method=method,headers=h,data=json.dumps(body).encode() if body is not None else None)
    try:
        with build_opener(ProxyHandler({})).open(r,timeout=timeout) as resp:return json.load(resp)
    except HTTPError as e:raise RuntimeError(f'HTTP {e.code}: {e.read().decode()[:1200]}') from None

def sync():
    for _ in range(20):
        result=req('/sync','POST',timeout=100)
        if result['status']=='synchronized':return result
        print('[WAIT]',result,flush=True);time.sleep(2)
    raise RuntimeError('no stable live snapshot; is primary Mininet CLI running?')

def check(condition,message):
    if not condition:raise RuntimeError(message)
    print('[OK]',message,flush=True)

def primary(p):
    args=['docker','compose','exec','-T','mininet-net','python3','-m','digital_twin.lab.probe',p['source'],p['destination'],'--kind',p['kind'],'--port',str(p['port']),'--offered-mbps',str(p.get('offered_mbps',20)),'--duration',str(p.get('duration_seconds',5))]
    r=subprocess.run(args,capture_output=True,text=True,timeout=70)
    if r.returncode:raise RuntimeError('primary probe failed: '+r.stderr[-1000:]+r.stdout[-500:])
    return json.loads(r.stdout.strip().splitlines()[-1])

def experiment(net,sid,probes,changes):
    print('[WAIT] Reconstructing isolated Twin; verifying actual state and probes...',flush=True)
    r=req('/experiments','POST',{'network_id':net,'snapshot_id':sid,'confirm_isolated_lab':True,'probes':probes,'changes':changes})
    result=r['result'];check(r['status']=='completed' and result.get('structural_fidelity') and result.get('configuration_fidelity'),f"experiment {r['id']} completed: {result if r['status']!='completed' else 'structural + config fidelity'}")
    check(result['safety_decision']=='not_evaluated_stage7','no deployment authorization')
    check(result.get('verified_steps')==len(changes),'every hypothetical change read back')
    return result

def attachment(t,host):
    hid=host['id'];pid=next(a['port_id'] for a in t['host_attachments'] if a['host_id']==hid);return next(p for p in t['ports'] if p['id']==pid)

def actions_for(body,dpid,ingress,src,dst):
    # Bounded test fixture: derive the forwarding action from existing table-0
    # match, not a hard-coded topology. Refuse ambiguous/unsupported paths.
    matches=[]
    for f in body['flow'][str(dpid)]:
        if f['table_id']!=0:continue
        m={ {'dl_src':'eth_src','dl_dst':'eth_dst','dl_type':'eth_type','nw_proto':'ip_proto'}.get(k,k):v for k,v in f['match'].items()}
        context={'in_port':ingress,'eth_src':src['mac'],'eth_dst':dst['mac'],'eth_type':2048,'ip_proto':17}
        if any(k not in context or str(context[k]).lower()!=str(v).lower() for k,v in m.items()):continue
        matches.append(f)
    if not matches:raise RuntimeError('no test forwarding entry for source')
    f=max(matches,key=lambda r:r['priority']);actions=f['actions']
    if len(actions)!=1:raise RuntimeError('test requires simple output or goto')
    a=actions[0]
    if isinstance(a,str):
        name,_,v=a.partition(':');key={'OUTPUT':'port','GOTO_TABLE':'table_id'}.get(name)
        if key and v.isdecimal():return {'type':name,key:int(v)}
    if isinstance(a,dict) and a.get('type') in ('OUTPUT','GOTO_TABLE'):return a
    raise RuntimeError('test forwarding is controller-dependent; warm primary pair or use fidelity-only')

def main():
    p=argparse.ArgumentParser();p.add_argument('--confirm-isolated-lab',action='store_true');p.add_argument('--fidelity-only',action='store_true');a=p.parse_args()
    if not a.confirm_isolated_lab:p.error('explicit --confirm-isolated-lab required; generates bounded traffic')
    one=sync();net=one['network_id'];t=req('/networks/'+net+'/topology');hosts=t['hosts']
    check(len(hosts)>=2,'discovered at least two live hosts')
    src,dst=sorted(hosts,key=lambda h:h['name'])[0],sorted(hosts,key=lambda h:h['name'])[-1]
    check(t['status']=='synchronized','fresh topology')
    print('[INFO] network',net,'switches',len(t['switches']),'hosts',len(hosts),'links',len(t['links']),flush=True)
    probes=[{'source':src['name'],'destination':dst['name'],'kind':'tcp','port':5241}, {'source':src['name'],'destination':dst['name'],'kind':'tcp','port':5242}, {'source':src['name'],'destination':dst['name'],'kind':'udp','port':5243,'offered_mbps':20.0,'duration_seconds':6}]
    primary_before=[primary(p) for p in probes]
    check(all(r.get('reachable') is True for r in primary_before[:2]),'primary TCP baseline reachable')
    check(primary_before[2]['receiver_mbps']>8,'primary offered UDP baseline > 8 Mbps')
    # Warm learning controller before taking the immutable reference.
    one=sync();two=sync();sid=one['snapshot_id'];check(two['snapshot_id']==sid,'unchanged configuration deduplicated despite counters')
    t=req('/networks/'+net+'/topology');body=req('/snapshots/'+sid)
    oldhash=next(x['state_hash'] for x in req('/networks/'+net+'/snapshots') if x['id']==sid)
    # Typed constraint API and optimistic revisions, no policy submission.
    definition={'network_id':net,'name':'acceptance-'+uuid4().hex[:8],'severity':'error','enabled':True,'spec':{'type':'reachability','traffic':{'source':src['id'],'destination':dst['id'],'protocol':'tcp','destination_ports':[5241]},'expected':'reachable'}}
    rule=req('/constraints','POST',definition);check(rule['target_status']=='current' and rule['evaluation_status']=='not_evaluated_stage7','typed constraint bound to live SQL inventory')
    disabled=req('/constraints/'+rule['id'],'PUT',{**definition,'enabled':False},headers={'If-Match':'1'});check(disabled['revision']==2,'constraint revision persisted; smoke constraint disabled')
    changes=[]
    if not a.fidelity_only:
        edge=attachment(t,src);d=edge['dpid'];ingress=edge['number'];mid=next(i for i in range(700,1000) if i not in {int(r['meter_id']) for r in body['meterconfig'][str(d)]});gid=next(i for i in range(700,1000) if i not in {int(r['group_id']) for r in body['groupdesc'][str(d)]})
        srcip=str(IPv4Interface(src['ip']).ip)+'/32';dstip=str(IPv4Interface(dst['ip']).ip)+'/32';cookie=int(uuid4().hex[:12],16)
        match={'eth_type':2048,'ipv4_src':srcip,'ipv4_dst':dstip}
        forward=actions_for(body,d,ingress,src,dst)
        def add(resource,spec):return {'operation':'add','resource':resource,'dpid':d,'spec':spec}
        meter={'meter_id':mid,'flags':['KBPS','STATS'],'bands':[{'type':'DROP','rate':5000,'burst_size':0}]}
        changes=[add('meter',meter),add('flow',{'cookie':cookie,'table_id':0,'priority':900,'match':{**match,'ip_proto':17},'actions':[{'type':'METER','meter_id':mid},forward]}),add('flow',{'cookie':cookie+1,'table_id':0,'priority':1100,'match':{**match,'ip_proto':6,'tcp_dst':5241},'actions':[]})]
        physical=[p['number'] for p in t['ports'] if p['dpid']==d]
        if len(physical)>=2:
            group={'group_id':gid,'type':'SELECT','buckets':[{'weight':70,'watch_port':4294967295,'watch_group':4294967295,'actions':[{'type':'OUTPUT','port':physical[0]}]},{'weight':30,'watch_port':4294967295,'watch_group':4294967295,'actions':[{'type':'OUTPUT','port':physical[1]}]}]}
            # Structural add/delete readback, no group steering unless valid paths are proven (Stage 8).
            changes.extend([add('group',group),{**add('group',group),'operation':'delete'}])
    r=experiment(net,sid,probes,changes)
    b=[x['result'] for x in r['before']];after=[x['result'] for x in r['after']]
    check(all(x['reachable'] for x in b[:2]),'Twin TCP baseline matches primary')
    check(abs(b[2]['receiver_mbps']-primary_before[2]['receiver_mbps'])<=max(2,primary_before[2]['receiver_mbps']*.2),f"baseline receiver fidelity primary={primary_before[2]['receiver_mbps']:.2f}, twin={b[2]['receiver_mbps']:.2f} Mbps")
    if changes:
        check(not after[0]['reachable'] and after[1]['reachable'],'hypothetical firewall affects only target TCP port')
        check(3.5<=after[2]['receiver_mbps']<=6.7,f"hypothetical meter receiver={after[2]['receiver_mbps']:.2f} Mbps")
    primary_after=[primary(p) for p in probes]
    check(all(x['reachable'] for x in primary_after[:2]),'primary TCP unchanged')
    check(abs(primary_after[2]['receiver_mbps']-primary_before[2]['receiver_mbps'])<=max(2,primary_before[2]['receiver_mbps']*.2),'primary UDP baseline preserved')
    last=sync();check(last['snapshot_id']==sid,'primary configuration hash unchanged after isolated experiment')
    check(r['replica_namespace']!=body['inventory']['namespace'],'distinct network namespaces')
    print('PASS: live Digital Twin acceptance (bounded workload, no safety authorization)',flush=True)

if __name__=='__main__':
    try:main()
    except Exception as e:print('[ERROR]',e,file=sys.stderr);raise SystemExit(1)
