"""Authenticated Twin client. No report supplied by a user is an execution token."""
import os
import httpx
from app.policy.domain.fingerprint import sha256_json


class SafetyRefused(RuntimeError):
    def __init__(self,code,detail=None,report=None):
        self.code=code;self.detail=detail or code;self.report=report
        super().__init__(self.detail)


def bundle_changes(old,new):
    def change(row,operation,kind):
        spec=dict(row);dpid=int(spec.pop('dpid'))
        return {'operation':operation,'resource':kind,'dpid':dpid,'spec':spec}
    return ([change(f,'delete','flow') for f in old['flows']]+
            [change(r['spec'],'delete',r['kind']) for r in old['resources']]+
            [change(r['spec'],'add',r['kind']) for r in new['resources']]+
            [change(f,'add','flow') for f in new['flows']])


EMPTY={'flows':[],'resources':[]}


def reviewable(summary,digest):
    if (summary.get('purpose')!='preview' or not digest or summary.get('candidate_hash')!=digest
        or summary.get('definition_hash')!=digest or summary.get('deployment_authorized') is not False):
        return False
    if summary.get('decision')=='PASS':
        return True
    checks=summary.get('checks') or []
    return (summary.get('decision')=='READY_FOR_REVIEW'
        and summary.get('selection',{}).get('route')=='deferred_preview'
        and summary.get('system_check',{}).get('status')=='PASS'
        and any(x['id']=='policy' and x['severity']=='error' and x['decision']['status']=='PENDING' for x in checks)
        and all(x['decision']['status'] in ('PASS','PENDING') for x in checks if x['severity']=='error'))


def report_summary(report):
    r=report['result'];c=report['context']
    selection={k:v for k,v in r.get('selection',{}).items() if k not in ('graph','planned')}
    selection['graph']={k:v for k,v in r.get('selection',{}).get('graph',{}).items() if k not in ('edges','source_reports','class_examples')}
    return {'selection':selection,'validation_id':report['id'],'decision':r['decision'],'report_hash':r['report_hash'],
            'snapshot_id':report['snapshot_id'],'snapshot_hash':c['snapshot_hash'],
            'constraint_profile_version':c['constraint_profile_version'],'constraint_profile_hash':c['constraint_profile_hash'],
            'plan_hash':report['request']['binding']['plan_hash'],'candidate_hash':report['request']['binding']['candidate_hash'],'definition_hash':report['request']['binding']['definition_hash'],'system_check':r['system_check'],
            'warning_count':r['warning_count'],'checks':[{**{k:x[k] for k in ('id','kind','severity')},'metadata':{k:v for k,v in x['metadata'].items() if k!='dependencies'},**{k:{'status':x[k]['status'],'reason':x[k]['reason']} for k in ('baseline','hypothetical','decision')}} for x in r['checks']],'purpose':c['purpose'],
            'deployment_authorized':False}


def check_report(out,submitted):
    """Verify report content and exact request binding, including repair subset."""
    try:
        req=out['request'];c=out['context'];r=out['result'];binding=req['binding'];sent=submitted['binding']
        if (out['status']!='completed' or not out.get('id') or out['network_id']!=submitted['network_id']
            or out['snapshot_id']!=submitted['snapshot_id'] or req['snapshot_id']!=submitted['snapshot_id']
            or req['network_id']!=submitted['network_id'] or req['definition']!=submitted['definition']
            or c['purpose']!=submitted['purpose'] or c['binding_source']!='trusted_policy_backend'
            or c['binding']!=binding or c['request_hash']!=sha256_json(req)
            or {k:v for k,v in binding.items() if k!='plan_hash'}!={k:v for k,v in sent.items() if k!='plan_hash'}
            or binding['plan_hash']!=sha256_json(req['changes']) or r['context_hash']!=sha256_json(c)
            or r['report_hash']!=sha256_json({k:v for k,v in r.items() if k!='report_hash'})
            or r['deployment_authorized'] is not False):raise ValueError('report_binding_mismatch')
        if sent['operation_type'] in ('repair','reconcile'):
            # Exact ordered subsequence only. Twin chooses missing slots, never an arbitrary plan.
            it=iter(submitted['changes'])
            if not req['changes'] or any(not any(c==x for x in it) for c in req['changes']):raise ValueError('repair_plan_not_subset')
        elif req['changes']!=submitted['changes'] or binding['plan_hash']!=sent['plan_hash']:
            raise ValueError('report_plan_mismatch')
        if r['decision'] not in ('PASS','FAIL','UNKNOWN','READY_FOR_REVIEW'):raise ValueError('invalid_decision')
        pending=r['decision']=='READY_FOR_REVIEW'
        if pending:
            if (c['purpose']!='preview' or r['selection']['route']!='deferred_preview'
                or r['experiment_id'] is not None or r['selection']['replica_runs']!=0
                or any(x['decision']['status']=='PENDING' and (not x['metadata']['workload_keys']
                    or x['metadata']['structural_status']!='PASS' or x['decision']['reason']!='measurement_required') for x in r['checks'])):
                raise ValueError('invalid_conditional_preview')
        if pending or r['decision']=='PASS':
            allowed=('PASS','PENDING') if pending else ('PASS',)
            checks=r['checks'];expected={'policy':'error',**{x['id']:x['definition']['severity'] for x in c['constraints']}}
            if (r['system_check']['status']!='PASS' or r['unassessed_constraints']!=0 or len(checks)!=len(expected)
                or {x['id']:x['severity'] for x in checks}!=expected or c['active_constraint_count']!=len(expected)-1 or any(x['severity']=='error' and x['decision']['status'] not in allowed for x in checks)
                or not any(x['id']=='policy' and x['severity']=='error' and x['decision']['status']==('PENDING' if pending else 'PASS') for x in checks)):
                raise ValueError('incomplete_mandatory_evidence')
        return out
    except (ValueError,TypeError,KeyError,AttributeError) as exc:
        raise SafetyRefused('TWIN_REPORT_INVALID',str(exc)) from None


class TwinClient:
    def __init__(self):
        self.base=os.getenv('LLNET_TWIN_API','http://digital-twin:8070').rstrip('/')
        self.secret=os.getenv('TWIN_GATE_TOKEN','')
        if not self.secret:raise SafetyRefused('TWIN_GATE_TOKEN_MISSING')
    def call(self,path,body=None,timeout=90,method='POST'):
        try:
            with httpx.Client(timeout=httpx.Timeout(timeout,connect=5),trust_env=False) as client:
                r=client.request(method,self.base+'/api/v1'+path,json=body,headers={'X-Twin-Gate-Token':self.secret})
                if r.status_code!=200:
                    detail=r.json().get('detail',r.status_code)
                    raise SafetyRefused('TWIN_REFUSED',str(detail)[:500])
                data=r.json()
                return data
        except SafetyRefused:raise
        except (httpx.HTTPError,ValueError,TypeError,OSError) as exc:
            raise SafetyRefused('TWIN_UNAVAILABLE',type(exc).__name__) from None
    def validate(self,definition,changes,operation_id,revision_id,operation_type,*,candidate_hash=None,purpose='execution'):
        sync=self.call('/sync')
        # The poller may own the observation lock. Retry only a read-only sync.
        if sync.get('status')=='busy':
            import time
            for _ in range(35):
                time.sleep(1);sync=self.call('/sync')
                if sync.get('status')!='busy':break
        network=definition['scope']['network_id']
        if sync.get('status')!='synchronized' or sync.get('network_id')!=network:raise SafetyRefused('TWIN_FRESH_SNAPSHOT_REQUIRED')
        body={'purpose':purpose,'network_id':network,'snapshot_id':sync['snapshot_id'],'definition':definition,'changes':changes,
              'binding':{'operation_id':operation_id,'revision_id':revision_id,'operation_type':operation_type,'definition_hash':sha256_json(definition),'candidate_hash':candidate_hash,'plan_hash':sha256_json(changes)}}
        report=check_report(self.call('/internal/validations',body,timeout=600),body)
        return report
    def acquire(self,report):
        if report['context']['purpose']!='execution' or report['result']['decision']!='PASS':raise SafetyRefused('TWIN_VALIDATION_'+report['result']['decision'],report=report)
        data=self.call('/internal/fence/acquire',{'report_id':report['id'],'request_hash':report['context']['request_hash']})
        if not isinstance(data.get('token'),str) or not data['token'] or data.get('report_id')!=report['id'] or data.get('steps')!=len(report['request']['changes']):raise SafetyRefused('TWIN_FENCE_INVALID')
        return data['token']


class GuardedAdapter:
    """Only the validated next step can reach an OpenFlow writer."""
    def __init__(self,adapter,client,token,on_write):
        self._adapter=adapter;self.client=client;self.token=token;self.on_write=on_write;self.attempted=False;self.uncertain=False
    def __getattr__(self,name):
        # Explicit read-only allowlist; do not proxy arbitrary mutation methods.
        if name not in ('switches','flows','observed_flows','resources','rows','flow_present','epoch','snapshot','ports','portdesc','port_stats','meter_stats','group_stats'):
            raise AttributeError(name)
        return getattr(self._adapter,name)
    def _call(self,kind,operation,row):
        spec=dict(row);dpid=int(spec.pop('dpid'));change={'operation':operation,'resource':kind,'dpid':dpid,'spec':spec}
        self.on_write()
        result=self.client.call('/internal/fence/step',{'token':self.token,'change':change})
        if result.get('allowed') is not True:raise SafetyRefused('TWIN_STEP_REFUSED')
        self.attempted=True;self.uncertain=True
        if kind=='flow':result=getattr(self._adapter,operation+'_flow')(row)
        else:result=getattr(self._adapter,operation+'_resource')(kind,row)
        self.uncertain=False
        return result
    def add_flow(self,row):return self._call('flow','add',row)
    def delete_flow(self,row):return self._call('flow','delete',row)
    def add_resource(self,kind,row):return self._call(kind,'add',row)
    def delete_resource(self,kind,row):return self._call(kind,'delete',row)
    def rollback_validated(self):
        if self.uncertain:raise SafetyRefused('AMBIGUOUS_OPENFLOW_RESPONSE_NO_AUTOMATIC_ROLLBACK')
        result=self.client.call('/internal/fence/rollback',{'token':self.token})
        for c in result['changes']:self._call(c['resource'],c['operation'],{**c['spec'],'dpid':c['dpid']})
        self.finish(rolled_back=True)
    def finish(self,rolled_back=False):
        data=self.client.call('/internal/fence/finish',{'token':self.token})
        if data.get('verified') is not True or data.get('rolled_back') is not rolled_back:raise SafetyRefused('TWIN_FINAL_STATE_UNVERIFIED')
    def release(self):
        try:self.client.call('/internal/fence/release',{'token':self.token},timeout=10)
        except SafetyRefused:pass # lease expires; no reuse and no silent continuation
