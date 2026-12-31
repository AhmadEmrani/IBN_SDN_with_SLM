#!/usr/bin/env python3
"""Live Stage 8A-D acceptance, using real pure compiler output and replica only.

This never creates a primary Policy, dispatches Airflow, or alters primary OVS.
It temporarily creates/revises its own constraint definitions, then disables them.
Run on the clean, active Diamond lab with the primary dispatcher/reconciler stopped.
"""
import argparse
import json
from pathlib import Path
import sys
from urllib.request import Request,build_opener,ProxyHandler
from uuid import uuid4
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from digital_twin.canonical import digest
from digital_twin.validation.plan import bundle_changes
from test_digital_twin import req,sync,check

POLICY='http://127.0.0.1:8000/api/v1'
def policy_api(path,body=None):
    r=Request(POLICY+path,method='POST' if body is not None else 'GET',headers={'Content-Type':'application/json'},data=json.dumps(body).encode() if body is not None else None)
    with build_opener(ProxyHandler({})).open(r,timeout=30) as f:return json.load(f)

def traffic(src,dst,protocol='udp',port=None):
    return {'source':src,'destination':dst,'protocol':protocol,'direction':'unidirectional','source_ports':None,'destination_ports':[port] if port is not None else None}
def stream(src,dst,port=5243,kind='udp_rate',duration_seconds=5,**kw):
    return {'source':src,'destination':dst,'kind':kind,'port':port,'offered_mbps':20.0,'duration_seconds':duration_seconds,**kw}
def work(*streams):return {'streams':list(streams)}

class Lab:
    def __init__(self):
        s=sync();self.net=s['network_id'];self.sid=s['snapshot_id'];self.top=req('/networks/'+self.net+'/topology');self.body=req('/snapshots/'+self.sid)
        check(self.net=='diamond' and {s['dpid'] for s in self.top['switches']}=={101,102,103,104},'active clean Diamond')
        self.hosts={h['name']:h for h in self.top['hosts']};self.switches={s['name']:s for s in self.top['switches']}
        check(set(self.hosts)=={'h1','h2','h3','h4'},'expected Diamond hosts')
        active=[p['id'] for p in policy_api('/policies') if p.get('desired_state')=='enabled' or p.get('applied_state')=='unknown' and p.get('status') not in ('failed','deleted')]
        check(not active,'no active or unresolved primary policies')
        active_constraints=req('/networks/diamond/constraint-profile')['constraints']
        check(not active_constraints,'no preexisting active constraints; inspect/disable your own test constraints explicitly first')
        self.policies={p['id'] for p in policy_api('/policies')};self.rules=[]
    def ids(self,t):return {**t,'source':self.hosts[t['source']]['id'],'destination':self.hosts[t['destination']]['id']}
    def constraint(self,spec,severity='error'):
        d={'network_id':'diamond','name':'validation-smoke-'+uuid4().hex[:8],'severity':severity,'enabled':True,'spec':spec}
        row=req('/constraints','POST',d);self.rules.append(row);return row
    def revise(self,row,**changes):
        v=req('/constraints/'+row['id'],'PUT',{**row['definition'],**changes},headers={'If-Match':str(row['revision'])});self.rules=[v if x['id']==v['id'] else x for x in self.rules];return v
    def cleanup(self):
        for row in reversed(self.rules):
            if row['definition']['enabled']:self.revise(row,enabled=False)
        self.rules=[]
    def run(self,label,definition,expectation,wanted='PASS',workloads=None):
        normalized=policy_api('/policies/validate',definition)['normalized_policy'];preview=policy_api('/policies/compile',normalized)
        check(preview['dry_run'] is True and preview['identifiers']=='placeholders','actual compiler preview (isolated IDs only)')
        changes=bundle_changes({'flows':[],'resources':[]},preview)
        request={'network_id':'diamond','snapshot_id':self.sid,'definition':normalized,
            'binding':{'operation_id':'smoke-'+uuid4().hex,'revision_id':'preview-'+uuid4().hex,'operation_type':'create','definition_hash':digest(normalized),'plan_hash':digest(changes)},'changes':changes,'expected':expectation,'workloads':workloads or [],'confirm_isolated_lab':True}
        print('[WAIT]',label,'— isolated before/after validation',flush=True)
        out=req('/validations','POST',request,timeout=560);r=out['result']
        self.last_report=out
        print('[REPORT]',out['id'],r['decision'],r['system_check']['reason'],flush=True)
        for c in r['checks']:
            print(' ',c['kind'],c['severity'],c['baseline']['status'],'->',c['hypothetical']['status'],c['decision']['status'],c['decision']['reason'],flush=True)
        for c in r['checks']:
            if c['id']=='policy' and c['kind']=='rate_limit':
                print('[METER EVIDENCE]',json.dumps({'baseline':c['baseline'],'hypothetical':c['hypothetical']},sort_keys=True),flush=True)
        check(r['deployment_authorized'] is False and r['valid_until'] is None,'no deployment authorization issued')
        check(digest({k:v for k,v in r.items() if k!='report_hash'})==r['report_hash'],'report content hash verified')
        check(req('/validations/'+out['id'])['result']==r,'persisted validation report readable')
        check(sync()['snapshot_id']==self.sid,'primary configuration hash unchanged')
        check({p['id'] for p in policy_api('/policies')}==self.policies,'no primary policy rows created')
        if r['decision']!=wanted:
            print(json.dumps({'system_check':r['system_check'],'checks':r['checks']},indent=2),flush=True)
            raise RuntimeError(f'{label}: expected {wanted}, got {r["decision"]}; inspect report {out["id"]} (do not loosen thresholds blindly)')
        print('PASS:',label,flush=True);return r
    def definition(self,kind,proposal=None):
        d={'schema_version':'1.0','policy':{'name':'validation smoke '+kind,'type':kind},'scope':{'network_id':'diamond','switches':['101','102','103','104'] if kind=='firewall' else ['101']}}
        if kind=='firewall':d.update(match={'source':{'value':'10.6.0.1/32'},'destination':{'value':'10.6.0.4/32'},'direction':'unidirectional','protocol':'tcp','destination_ports':[443]},action={'type':'deny'})
        else:d['proposal']=proposal
        return d
    def firewall(self,negative=False):
        exp={'type':'firewall','traffic':traffic('h1','h4','tcp',443),'expected':'blocked','controls':[traffic('h1','h4','tcp',444)]}
        self.constraint({'type':'resource_integrity','switch':self.switches['s1']['id']})
        control=self.ids(exp['controls'][0]);self.constraint({'type':'required_path','traffic':control,'target_kind':'switch','target':self.switches['s2']['id']});self.constraint({'type':'forbidden_path','traffic':control,'target_kind':'switch','target':self.switches['s3']['id']})
        self.constraint({'type':'reachability','traffic':control,'expected':'reachable'})
        self.run('safe firewall with structural/path constraints',self.definition('firewall'),exp)
        if negative:
            rule=self.constraint({'type':'reachability','traffic':self.ids(exp['traffic']),'expected':'reachable'})
            self.run('firewall violates mandatory reachability',self.definition('firewall'),exp,'FAIL')
            self.revise(rule,severity='warning');r=self.run('same violation with warning severity',self.definition('firewall'),exp)
            check(r['warning_count']>=1,'warning reported, not silently discarded')
    def rate(self,duration=15):
        target=traffic('h1','h4');proposal={'target_type':'flow','switch':'s1','direction':'ingress','rate_kbps':5000,'match':target}
        workload=work(stream('h1','h4',duration_seconds=duration));ctrl=work(stream('h2','h3',5244,duration_seconds=duration))
        exp={'type':'rate_limit','target_type':'flow','dpid':101,'rate_kbps':5000,'workload':workload,'controls':[ctrl]}
        # Same exact workload keys are shared by the generic checks and policy test.
        workload['streams'][0]['source_port']=49152;ctrl['streams'][0]['source_port']=49152
        self.constraint({'type':'minimum_throughput','traffic':self.ids(traffic('h2','h3','udp',5244)),'threshold_mbps':10.0,'offered_mbps':20.0,'duration_seconds':duration})
        self.constraint({'type':'maximum_throughput','traffic':self.ids(traffic('h1','h4','udp',5243)),'threshold_mbps':6.5,'offered_mbps':20.0,'duration_seconds':duration})
        link=next(l for l in self.top['links'] if {l['a'].get('dpid'),l['b'].get('dpid')}=={101,102})
        self.constraint({'type':'link_utilization','link':link['id'],'maximum_percent':90.0,'direction':'both'})
        self.run('flow meter and bounded throughput/utilization constraints',self.definition('rate_limit',proposal),exp,workloads=[workload])
    def switch(self,duration=15):
        proposal={'target_type':'switch','switch':'s1','direction':'ingress','rate_kbps':10000,'match':None}
        exp={'type':'rate_limit','target_type':'switch','dpid':101,'rate_kbps':10000,'workload':work(stream('h1','h4',duration_seconds=duration),stream('h2','h3',5244,duration_seconds=duration)),'controls':[work(stream('h3','h4',5245,duration_seconds=duration))]}
        self.run('aggregate switch meter and disjoint control',self.definition('rate_limit',proposal),exp)
    def group(self,wanted='PASS'):
        weights=[{'port':2,'weight':70},{'port':3,'weight':30}];target=traffic('h1','h4')
        proposal={'switch':'s1','match':target,'port_weights':weights}
        workload=work(stream('h1','h4',kind='udp_fanout',source_port=55000,fanout=32));exp={'type':'load_profile','dpid':101,'ports':weights,'workload':workload,'controls':[work(stream('h2','h3',5244))]}
        ports=[next(p['id'] for p in self.top['ports'] if p['dpid']==101 and p['number']==port) for port in (2,3)]
        self.constraint({'type':'group_distribution','traffic':self.ids(traffic('h1','h4','udp',5243)),'switch':self.switches['s1']['id'],'ports':ports,'weights':[70,30],'tolerance_percentage_points':15.0})
        return self.run('SELECT group real bucket distribution and control' if wanted=='PASS' else 'forbidden SELECT branch',self.definition('load_profile',proposal),exp,wanted)

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('case',choices=('firewall','rate','switch','group','all'),nargs='?',default='all');p.add_argument('--confirm-isolated-lab',action='store_true');p.add_argument('--rate-duration',type=int,choices=(5,10,15),default=15,help='fixed throughput observation window for rate/switch cases (default 15 s; 5 s reproduces original smoke)');args=p.parse_args()
    if not args.confirm_isolated_lab:p.error('explicit isolated lab confirmation required')
    lab=Lab()
    for case in ('firewall','rate','switch','group') if args.case=='all' else (args.case,):
        try:
            if case=='firewall':lab.firewall(negative=True)
            elif case in ('rate','switch'):
                print(f'[INFO] Meter workload duration: {args.rate_duration}s; validation thresholds unchanged',flush=True)
                getattr(lab,case)(args.rate_duration)
            else:getattr(lab,case)()
        finally:lab.cleanup()
    print('PASS: Stage 8A-D isolated policy validation acceptance; no deployment authorization',flush=True)
if __name__=='__main__':
    try:main()
    except Exception as exc:print('[ERROR]',exc,file=sys.stderr);raise SystemExit(1)
