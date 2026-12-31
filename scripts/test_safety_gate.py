#!/usr/bin/env python3
"""Live Stage 8 acceptance in a clean, explicitly isolated Diamond.

Uses actual HTTP APIs, Phi, Airflow and primary observations. Never force-deletes
or rewrites switch state on a failed assertion. Leaves unexpected policies for
operator inspection. Temporary constraints belong only to this test.
"""
import argparse
import json
from pathlib import Path
import sys
import time
from uuid import uuid4
from urllib.request import Request, build_opener, ProxyHandler
from urllib.error import HTTPError
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from test_policy_validation import Lab, traffic
from test_digital_twin import req, sync, check
from digital_twin.canonical import digest
from digital_twin.replay import normalize, plan_result

BASE='http://127.0.0.1:8000/api/v1'
CLIENT='stage8-safety-smoke'
TERMINAL={'succeeded','failed','rejected','unresolved'}


def api(path,method='GET',body=None,*,expected=200,timeout=1000,revision=None):
    headers={'Content-Type':'application/json','X-Client-Id':CLIENT}
    if method!='GET':headers['Idempotency-Key']=uuid4().hex
    if revision is not None:headers['If-Match']=str(revision)
    r=Request(BASE+path,method=method,headers=headers,data=json.dumps(body).encode() if body is not None else None)
    try:
        with build_opener(ProxyHandler({})).open(r,timeout=timeout) as response:
            data=json.load(response);code=response.status
    except HTTPError as exc:
        code=exc.code;data=json.loads(exc.read())
    if code!=expected:raise RuntimeError(f'{method} {path}: expected HTTP {expected}, got {code}: {str(data)[:800]}')
    return data


def operation(oid,baseline,decision='PASS'):
    print('[OPERATION]',oid,'expected',decision,flush=True)
    deadline=time.monotonic()+1800;last=None
    while time.monotonic()<deadline:
        row=api('/operations/'+oid,timeout=20)
        if row['status']!=last:print('[STATE]',row['status'],flush=True);last=row['status']
        if row['status'] in TERMINAL:break
        time.sleep(2)
    else:raise RuntimeError('Operation polling timed out; inspect '+oid+'; no blind retry')
    events=api('/operations/'+oid+'/events');reports=[x['details'] for x in events if x['event_type']=='safety.validation_result']
    check(len(reports)==1,'one execution validation report recorded')
    report=req('/validations/'+reports[0]['validation_id']);r=report['result'];c=report['context'];binding=report['request']['binding']
    print('[VALIDATION]',report['id'],r['decision'],row.get('error_code'),flush=True)
    check(c['purpose']=='execution' and binding['operation_id']==oid and binding['revision_id']==row['requested_revision_id'],'report bound to exact operation and revision')
    check(digest(report['request']['changes'])==binding['plan_hash'] and digest(c)==r['context_hash'] and digest({k:v for k,v in r.items() if k!='report_hash'})==r['report_hash'],'plan, context and report hashes verified')
    check(r['decision']==decision,'expected validation decision')
    observed=sync();body=req('/snapshots/'+observed['snapshot_id'])
    if decision=='PASS':
        check(row['status']=='succeeded','Airflow/runner completed')
        check(any(x['event_type']=='safety.post_deployment_verified' for x in events),'final fence verification recorded')
        original=req('/snapshots/'+report['snapshot_id']);final,_=plan_result(normalize(original),original['inventory'],report['request']['changes'])
        check(digest(normalize(body))==digest(final),'primary final state exactly matches validated plan')
    else:
        check(row['status']=='failed','unsafe operation stopped')
        check(observed['snapshot_id']==baseline,'primary state unchanged by refused operation')
        check(not any(x['event_type']=='safety.execution_fence_acquired' for x in events),'no execution authorization for failed validation')
    return row,r


def direct(lab,definition,decision='PASS'):
    before=sync()['snapshot_id'];accepted=api('/policies','POST',definition,expected=202)
    row,report=operation(accepted['operation_id'],before,decision)
    return accepted['policy_id'],report


def remove(pid,baseline):
    before=sync()['snapshot_id'];accepted=api('/policies/'+pid,'DELETE',expected=202)
    operation(accepted['operation_id'],before)
    check(sync()['snapshot_id']==baseline,'gated deletion restores original configuration')


def intent(lab,mode,negative=False,stale=False):
    before=sync()['snapshot_id'];row=api('/workflows/intents','POST',{'text':'Block TCP traffic from h1 to h2 on port 443.','network_id':'diamond','execution_mode':mode},expected=201)
    path='/workflows/intents/'+row['intent_id'];print('[INTENT]',row['intent_id'],mode,flush=True)
    row=api(path+'/prepare','POST');candidate=api(path+'/candidate');d=candidate['definition'];match=d['match']
    check(d['policy']['type']=='firewall' and d['scope']['network_id']=='diamond' and match['source']['value']=='10.6.0.1/32' and match['destination']['value']=='10.6.0.2/32' and match['protocol']=='tcp' and match['destination_ports']==[443] and match['direction']=='unidirectional' and d['action']['type']=='deny','actual Phi candidate semantics match intent')
    v=candidate['preview']['validation'];check(v['decision'] in (('FAIL',) if negative else ('PASS','READY_FOR_REVIEW')),'expected preview decision')
    if v['decision']=='READY_FOR_REVIEW':
        check(v['selection']['route']=='deferred_preview' and v['selection']['replica_runs']==0,'preview deferred')
    if negative:
        check(row['status']=='blocked' and row['operation_id'] is None,'unsafe intent never submitted')
        api(path+'/approve','POST',{'candidate_hash':candidate['candidate_hash']},expected=409)
        check(sync()['snapshot_id']==before,'failed preview cannot be overridden');return
    if mode=='human_approval':
        check(row['status']=='awaiting_approval' and row['operation_id'] is None,'human review before staging')
        check(sync()['snapshot_id']==before,'preview has no primary effects')
        if stale:lab.constraint({'type':'reachability','traffic':lab.ids(traffic('h1','h2','tcp',443)),'expected':'reachable'})
        row=api(path+'/approve','POST',{'candidate_hash':candidate['candidate_hash']})
    else:check(row['approval']['operator_id']=='system:automation','automatic approval recorded')
    check(bool(row['operation_id']),'durable operation submitted')
    operation(row['operation_id'],before,'FAIL' if stale else 'PASS')
    if not stale:remove(row['policy_id'],before)


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('case',choices=['firewall','rate','switch','group','human','auto','negative','stale','all']);p.add_argument('--confirm-isolated-lab',action='store_true');a=p.parse_args()
    if not a.confirm_isolated_lab:p.error('--confirm-isolated-lab required (this test deploys temporary policies to the primary lab)')
    health=api('/workflows/status');check(health['safety_mode']=='required' and health['digital_twin']=='mandatory','mandatory gate active')
    cases=['firewall','rate','switch','group','human','auto','negative','stale'] if a.case=='all' else [a.case]
    for case in cases:
        lab=Lab()
        try:
            print('[CASE]',case,flush=True)
            if case in ('human','auto','stale'):intent(lab,'full_automation' if case=='auto' else 'human_approval',stale=case=='stale')
            elif case=='negative':
                rule=lab.constraint({'type':'reachability','traffic':lab.ids(traffic('h1','h4','tcp',443)),'expected':'reachable'})
                direct(lab,lab.definition('firewall'),'FAIL')
                rule=lab.revise(rule,severity='warning');pid,r=direct(lab,lab.definition('firewall'));check(r['warning_count']>=1,'warning preserved in report');remove(pid,lab.sid)
                lab.cleanup();lab.constraint({'type':'reachability','traffic':lab.ids(traffic('h1','h2','tcp',443)),'expected':'reachable'})
                intent(lab,'human_approval',negative=True);intent(lab,'full_automation',negative=True)
            else:
                match=traffic('h1','h4')
                if case=='rate':d=lab.definition('rate_limit',{'target_type':'flow','switch':'s1','direction':'ingress','rate_kbps':5000,'match':match})
                elif case=='switch':d=lab.definition('rate_limit',{'target_type':'switch','switch':'s1','direction':'ingress','rate_kbps':10000,'match':None})
                elif case=='group':d=lab.definition('load_profile',{'switch':'s1','match':match,'port_weights':[{'port':2,'weight':70},{'port':3,'weight':30}]})
                else:d=lab.definition('firewall')
                pid,_=direct(lab,d);remove(pid,lab.sid)
            print('PASS:',case,flush=True)
        finally:lab.cleanup()
    print('PASS: selected mandatory safety gate live acceptance',flush=True)


if __name__=='__main__':
    try:main()
    except Exception as exc:
        print('[ERROR]',exc,'— inspect operation/report and primary state; no blind cleanup',file=sys.stderr);raise SystemExit(1)
