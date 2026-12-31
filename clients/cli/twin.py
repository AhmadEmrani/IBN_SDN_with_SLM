"""Interactive typed constraint designer backed by the Twin API, never local YAML."""
import os
from clients.cli.api_client import API,APIError
from clients.cli.validation import render,from_report

def endpoint_label(endpoint, names):
    if endpoint['kind']=='host':return endpoint['host']
    return f"{names.get(endpoint['dpid'], endpoint['dpid'])}:{endpoint['port']}"


class TwinConsole:
    def __init__(self,term):self.term=term;self.api=API(base=os.getenv('LLNET_TWIN_API','http://digital-twin:8070'))
    def req(self,path,method='GET',body=None,**kw):return self.api.request('/api/v1'+path,method,body,**kw)
    def choose(self,rows,label,display):
        if not rows:raise ValueError('No '+label+' available')
        self.term.table(label,['#','Entity'],[(i+1,display(r)) for i,r in enumerate(rows)])
        if getattr(self.term,'structured',False):
            answer=self.term.select('Select '+label,[(str(i+1),str(display(r))) for i,r in enumerate(rows)])
        else:answer=self.term.input('Select '+label)
        i=int(answer)
        if not 1<=i<=len(rows):raise ValueError('Invalid selection')
        return rows[i-1]
    def _structured(self):
        return getattr(self.term,'structured',False) and not self.term.debug
    def overview(self):
        rows=self.req('/networks')
        if not self._structured():self.term.json(rows);return
        self.term.table('Registered networks', ['#','Network','Status','Age (s)','Telemetry','Version'], [
            (i+1,r['network_id'],r['status'],round(r['age_seconds'],1) if r.get('age_seconds') is not None else '-',r.get('telemetry_status'),r.get('constraint_version'))
            for i,r in enumerate(rows)])
        self.term.log('INFO','Unavailable networks contain historical data, not live state.')
    def snapshots(self,net):
        rows=self.req('/networks/'+net+'/snapshots')
        if not self._structured():self.term.json(rows);return
        self.term.table('Snapshots — '+net,['#','Snapshot ID','Captured (UTC)','Last seen (UTC)','Pinned'],[
            (i+1,r['id'],r['captured_at'],r['last_seen'],r['pinned']) for i,r in enumerate(rows)])
        if rows and self.term.confirm('View full snapshot metadata JSON?'):self.term.json(rows)
    def storage(self):
        data=self.req('/storage')
        if not self._structured():self.term.json(data);return
        self.term.table('Storage — logical data',['Metric','Value'],[(k.replace('_',' '),v) for k,v in data.items()])
    def network(self):return self.choose(self.req('/networks'),'network',lambda n:f"{n['network_id']} ({n['status']})")['network_id']
    def topology(self,net):
        t=self.req('/networks/'+net+'/topology')
        names={r['dpid']:r['name'] for r in t['switches']}
        if t['status']!='synchronized':self.term.log('WARN','Historical snapshot — not live; '+t['status'])
        if self._structured():self.term.topology_map(t)
        for kind,cols,fn in [('switches',['Name','DPID','ID'],lambda r:(r['name'],r['dpid'],r['id'])),('hosts',['Name','IP','MAC','ID'],lambda r:(r['name'],r['ip'],r['mac'],r['id'])),('ports',['DPID','Port','Up','ID'],lambda r:(r['dpid'],r['number'],r['up'],r['id'])),('links',['Endpoint A','Endpoint B','Mbps','Up','ID'],lambda r:(endpoint_label(r['a'],names),endpoint_label(r['b'],names),r['bandwidth_mbps'],r['up'],r['id']))]:
            self.term.table(kind,cols,[fn(r) for r in t[kind]])
        self.term.log('INFO',f"Snapshot {t['snapshot_id']} | {t['status']} | epoch {t['epoch']}")
        return t
    def build(self,net):
        t=self.req('/networks/'+net+'/topology')
        kinds=self.req('/constraint-types')['types'];kind=self.choose(kinds,'constraint type',lambda r:r['type'])['type']
        name=self.term.input('Constraint name');severity=self.term.input('Severity [error/warning]',default='error')
        spec={'type':kind}
        def host(label,skip=None):return self.choose([r for r in t['hosts'] if r['id']!=skip],label,lambda r:f"{r['name']} {r['ip']}")['id']
        def switch():return self.choose(t['switches'],'switch',lambda r:f"{r['name']} DPID {r['dpid']}")['id']
        def link():
            names={r['dpid']:r['name'] for r in t['switches']}
            return self.choose(t['links'],'link',lambda r:f"{endpoint_label(r['a'],names)} ↔ {endpoint_label(r['b'],names)}")['id']
        if kind in ('reachability','minimum_throughput','maximum_throughput','required_path','forbidden_path','group_distribution'):
            src=host('source host');dst=host('destination host',src);proto=self.term.input('Protocol [tcp/udp/icmp/any]',default='tcp');direction=self.term.input('Direction [unidirectional/bidirectional]',default='unidirectional')
            traffic={'source':src,'destination':dst,'protocol':proto,'direction':direction}
            if proto in ('tcp','udp'):
                for field in ('source_ports','destination_ports'):
                    raw=self.term.input(field+' (comma-separated; blank=any)',default='')
                    if raw:traffic[field]=[int(p) for p in raw.split(',')]
            spec['traffic']=traffic
        if kind=='reachability':spec['expected']=self.term.input('Expected [reachable/blocked]',default='reachable')
        elif kind in ('minimum_throughput','maximum_throughput'):
            spec.update(threshold_mbps=float(self.term.input('Threshold Mbps')),offered_mbps=float(self.term.input('Offered Mbps (max 100)')),duration_seconds=int(self.term.input('Duration seconds (3–15)',default='10')))
        elif kind=='resource_integrity':spec['switch']=switch()
        elif kind=='link_utilization':spec.update(link=link(),maximum_percent=float(self.term.input('Maximum percent')),direction=self.term.input('Direction [a_to_b/b_to_a/both]',default='both'))
        elif kind in ('required_path','forbidden_path'):
            target_kind=self.term.input('Target [switch/link/port]',default='link')
            target=switch() if target_kind=='switch' else link() if target_kind=='link' else self.choose(t['ports'],'port',lambda r:f"{r['dpid']}:{r['number']}")['id']
            spec.update(target_kind=target_kind,target=target)
        elif kind=='group_distribution':
            sid=switch();avail=[r for r in t['ports'] if r['switch_id']==sid];count=int(self.term.input('Number of ports',default='2'))
            if not 2<=count<=min(16,len(avail)):raise ValueError('Invalid number of ports')
            ps=[];weights=[]
            for _ in range(count):
                chosen=self.choose([r for r in avail if r['id'] not in ps],'port',lambda r:str(r['number']));ps.append(chosen['id']);weights.append(int(self.term.input('Weight')))
            spec.update(switch=sid,ports=ps,weights=weights,tolerance_percentage_points=float(self.term.input('Tolerance percentage points',default='15')))
        return {'network_id':net,'name':name,'severity':severity,'enabled':True,'spec':spec}
    def constraints(self,net):
        rows=self.req('/networks/'+net+'/constraints');self.term.table('Constraints',['ID','Revision','Name','Type','Severity','Enabled','Target'],[(r['id'],r['revision'],r['definition']['name'],r['definition']['spec']['type'],r['definition']['severity'],r['definition']['enabled'],r['target_status']) for r in rows]);return rows
    def experiments(self,net):
        rows=self.req('/networks/'+net+'/experiments')
        if not rows:self.term.log('INFO','No experiments');return
        if self.term.debug:self.term.json(rows);return
        self.term.table('Experiments',['#','ID','Status','Steps','Safety'],[
            (i+1,r['id'],r['status'],f"{(r.get('result') or {}).get('verified_steps','-')}/{len(r.get('request',{}).get('changes',[]))}",
             (r.get('result') or {}).get('safety_decision','-')) for i,r in enumerate(rows)])
        raw=self.term.input('Experiment # for full JSON (blank=back)',default='')
        if raw:
            index=int(raw)
            if not 1<=index<=len(rows):raise ValueError('Invalid selection')
            self.term.json(rows[index-1])

    def validations(self,net):
        rows=self.req('/networks/'+net+'/validations')
        if not rows:self.term.log('INFO','No validation reports');return
        self.term.table('Validation history',['#','ID','Status','Decision','Created'],[(i+1,r['id'],r['status'],r['decision'],r['created_at']) for i,r in enumerate(rows)])
        if self.term.confirm('Open validation report?'):
            row=self.choose(rows,'validation',lambda r:f"{r['decision']} {r['id']}")
            report=self.req('/validations/'+row['id']);render(self.term,from_report(report))
            if self.term.debug or self.term.confirm('View full evidence JSON?'):self.term.json(report)

    def run(self):
        self.term.log('INFO','Digital Twin — isolated experiments, validation history and mandatory backend safety')
        while True:
            self.term.menu('LLNet | Digital Twin', '1 Networks   2 Synchronize   3 Topology   4 Snapshots\n5 Storage   6 Constraints   7 Create constraint   8 Revise constraint\n9 Enable/disable constraint   10 Baseline replica test   11 Experiments   12 Constraint history   13 Validations   14 Validation settings   0 Back')
            try:
                c=self.term.input('Twin option',default='1')
                if c=='0':return
                if c=='1':self.overview()
                elif c=='2':self.term.json(self.req('/sync','POST',timeout=90))
                elif c=='5':self.storage()
                elif c=='14':
                    info=self.req('/validation-settings')
                    for key,label in (('settings','Active validation settings'),('graph','Graph cache'),('events','Synchronization events')):
                        self.term.table(label,['Name','Value'],list(info[key].items()))
                elif c in ('3','4','6','7','8','9','10','11','12','13'):
                    n=self.network();base='/networks/'+n
                    if c=='3':self.topology(n)
                    elif c=='4':self.snapshots(n)
                    elif c=='6':self.constraints(n)
                    elif c=='7':
                        d=self.build(n);self.term.json(d)
                        if self.term.confirm('Save constraint?'):self.term.json(self.req('/constraints','POST',d))
                    elif c in ('8','9','12'):
                        row=self.choose(self.constraints(n),'constraint',lambda r:r['definition']['name']);path='/constraints/'+row['id']
                        if c=='12':self.term.json(self.req(path+'/revisions'));continue
                        d=self.build(n) if c=='8' else {**row['definition'],'enabled':not row['definition']['enabled']}
                        self.term.json(d)
                        if self.term.confirm('Save new revision?'):self.term.json(self.req(path,'PUT',d,revision=row['revision']))
                    elif c=='10':
                        t=self.req(base+'/topology');hosts=t['hosts'];probes=[]
                        if len(hosts)>=2 and self.term.confirm('Include ping probe?'):
                            a=self.choose(hosts,'source',lambda r:r['name']);b=self.choose([r for r in hosts if r!=a],'destination',lambda r:r['name']);probes=[{'source':a['name'],'destination':b['name'],'kind':'ping'}]
                        if self.term.confirm('Run isolated replica experiment (no primary changes)?'):
                            with self.term.console.status('Reconstructing and verifying replica...'):
                                self.term.json(self.req('/experiments','POST',{'network_id':n,'snapshot_id':t['snapshot_id'],'confirm_isolated_lab':True,'probes':probes},timeout=450))
                    elif c=='13':self.validations(n)
                    else:self.experiments(n)
                else:self.term.log('ERROR','Unknown option')
            except (APIError,ValueError,KeyError,TypeError) as exc:self.term.log('ERROR',str(exc))
            except (KeyboardInterrupt,EOFError):return
