"""Check registry. A check can only pass on positive, bounded evidence.

Mandatory checks are independent of operator-defined warnings. Any unsupported
measurement, unresolved target, budget excess or missing evidence is UNKNOWN.
"""
from dataclasses import dataclass
from math import isfinite
from digital_twin.constraints import Traffic
from digital_twin.validation.contracts import (Firewall,Rate,LoadProfile,MAX_COST,MAX_WORKLOADS,
    RATE_TOLERANCE,CONTROL_TOLERANCE,DISTRIBUTION_TOLERANCE_PP)
from digital_twin.validation.workload import Stream,Workload
from digital_twin.validation.forwarding import Forwarding,link_key
from digital_twin.replay import integrity
from digital_twin.validation.policy_binding import policy_scope,stream_within


def outcome(status,reason,**evidence):return {'status':status,'reason':reason,'evidence':evidence}
def unknown(reason,**ev):return outcome('UNKNOWN',reason,**ev)
def passed(reason,**ev):return outcome('PASS',reason,**ev)
def failed(reason,**ev):return outcome('FAIL',reason,**ev)
def number(x):return type(x) in (float,int) and isfinite(x) and x>=0

def combine(rows):
    if not rows:return unknown('no_checks')
    states=[r['status'] for r in rows]
    return outcome('FAIL' if 'FAIL'in states else 'UNKNOWN' if 'UNKNOWN'in states else 'PASS','combined',checks=rows)

class Budget:
    def __init__(self):self.workloads={};self.used=set()
    def add(self,w):
        if w.key not in self.workloads:
            if len(self.workloads)>=MAX_WORKLOADS or sum(x.cost for x in self.workloads.values())+w.cost>MAX_COST:
                raise ValueError('workload_budget_exceeded')
            self.workloads[w.key]=w
        self.used.add(w.key)
        return w.key
    def many(self,ws):
        # Do not consume the budget for a partially planned check.
        previous=dict(self.workloads)
        try:return [self.add(w) for w in ws]
        except Exception:self.workloads=previous;raise

class Evidence:
    def __init__(self,rows,workloads):
        self.rows={}; self.invalid=set()
        for r in rows or []:
            if not isinstance(r,dict):continue
            key=r.get('workload_hash')
            if not isinstance(key,str) or key not in workloads:continue
            if key in self.rows:self.invalid.add(key)
            self.rows[key]=r
        self.workloads=workloads
    def get(self,key):
        r=self.rows.get(key);w=self.workloads[key]
        if key in self.invalid or r is None:raise ValueError('missing_or_duplicate_workload_evidence')
        streams=r.get('streams',[])
        if not isinstance(streams,list) or len(streams)!=len(w.streams) or any(not isinstance(x,dict) or x.get('stream')!=s.model_dump(mode='json') or 'error'in x or not isinstance(x.get('result'),dict) for x,s in zip(streams,w.streams)):
            raise ValueError('invalid_stream_evidence')
        timed=[s.duration_seconds for s in w.streams if s.kind.endswith(('_rate','_fanout'))]
        if timed and (not number(r.get('window_seconds')) or r['window_seconds']<.8*max(timed)):
            raise ValueError('incomplete_measurement_window')
        return r
    def rates(self,key):
        r=self.get(key);values=[x['result'].get('receiver_mbps') for x in r['streams']]
        if not all(number(x) for x in values):raise ValueError('invalid_receiver_rate')
        if len(values)>1 and (not number(r.get('overlap_seconds')) or r['overlap_seconds']<.8*min(s.duration_seconds for s in self.workloads[key].streams)):
            raise ValueError('insufficient_concurrent_overlap')
        return sum(values)
    def counters(self,key,kind):
        r=self.get(key)
        if r.get('counter_error') or not isinstance(r.get('counter_delta',{}).get(kind),dict):raise ValueError('counter_evidence_unavailable')
        return r['counter_delta'][kind]


def logical_traffic(raw,top):
    data=raw.model_dump(mode='json') if isinstance(raw,Traffic) else dict(raw)
    names={h['id']:h['name'] for h in top['hosts']}
    if data['source'] not in names or data['destination'] not in names:raise ValueError('stale_host_target')
    data.update(source=names[data['source']],destination=names[data['destination']]);return Traffic.model_validate(data)


def traffic_for_stream(s):
    proto='icmp' if s.kind=='ping' else 'tcp' if s.kind.startswith('tcp') else 'udp'
    return Traffic(source=s.source,destination=s.destination,protocol=proto,
                   source_ports=[s.source_port] if s.source_port and s.fanout==1 else None,
                   destination_ports=[s.port] if proto!='icmp' else None)


def traffic_overlap(a,b):
    def dirs(t):return [(t.source,t.destination,t.source_ports,t.destination_ports)]+([(t.destination,t.source,t.destination_ports,t.source_ports)] if t.direction=='bidirectional' else [])
    if a.protocol!='any' and b.protocol!='any' and a.protocol!=b.protocol:return False
    def intersects(x,y):return x is None or y is None or bool(set(x)&set(y))
    return any(s==u and d==v and intersects(sp,up) and intersects(dp,vp) for s,d,sp,dp in dirs(a) for u,v,up,vp in dirs(b))


def echo_workloads(t,base,after):
    classes=base.classes(t,after);ws=[]
    for src,dst,proto,sp,dp in classes:
        if proto not in (1,6,17) or (proto!=1 and (not sp or not dp)):continue # structural coverage only
        ws.append(Workload(streams=[Stream(source=src,destination=dst,kind={1:'ping',6:'tcp_echo',17:'udp_echo'}[proto],source_port=sp,port=dp or 5241)]))
    return ws


def route_evaluation(fwd,t,expected):
    traces=fwd.analyze(t)
    # A possible SELECT/ALL path is not a measured delivered packet. A known
    # contradictory route is enough to conservatively reject; unknown controller
    # output or equal-priority overlap must not pass.
    statuses={r['status'] for r in traces};summary={'packet_classes':len(fwd.classes(t)),'outcomes':{s:sum(r['status']==s for r in traces) for s in sorted(statuses)},'examples':traces[:8]}
    if 'unknown'in statuses:return unknown('forwarding_indeterminate',**summary)
    wanted='delivered' if expected=='reachable' else 'dropped'
    if statuses=={wanted}:return passed('directional_ipv4_forwarding_matches',**summary)
    return failed('directional_ipv4_forwarding_contradicts_expectation',**summary)


def reach(fwd,t,keys,ev,expected):
    route=route_evaluation(fwd,t,expected)
    checks=[route];wanted=expected=='reachable'
    if ev is None:
        if not keys or (wanted and t.protocol=='any'):
            return unknown('service_probe_coverage_incomplete')
        return route
    for k in keys:
        r=ev.get(k)['streams'][0]['result'];actual=r.get('reachable')
        if type(actual)is not bool:checks.append(unknown('missing_connectivity_result',workload=k))
        elif actual!=wanted:checks.append(failed('connectivity_mismatch',workload=k,actual=actual))
        else:checks.append(passed('bounded_connectivity_observed',workload=k,actual=actual))
    if not keys:checks.append(unknown('no_service_probe'))
    if expected=='reachable' and t.protocol=='any':checks.append(unknown('service_reachability_any_protocol_not_exhaustively_probeable'))
    return combine(checks)


def representative(t,kind,rate,duration):
    if t.protocol not in ('tcp','udp'):raise ValueError('throughput_protocol_not_supported')
    # Throughput is an explicit representative workload, not exhaustive capacity
    # over all ports; require a singleton if a port list was specified.
    if any(v is not None and len(v)!=1 for v in (t.source_ports,t.destination_ports)):raise ValueError('throughput_requires_single_port_per_direction')
    dirs=[(t.source,t.destination,t.source_ports,t.destination_ports)]
    if t.direction=='bidirectional':dirs.append((t.destination,t.source,t.destination_ports,t.source_ports))
    return [Workload(streams=[Stream(source=a,destination=b,kind=kind,source_port=(sp or [49152])[0],port=(dp or [5243])[0],offered_mbps=rate,duration_seconds=duration)]) for a,b,sp,dp in dirs]


def port_target(top,pid):
    row=next((p for p in top['ports'] if p['id']==pid),None)
    if row is None:raise ValueError('stale_port_target')
    return (row['dpid'],row['number'])
def switch_target(top,sid):
    row=next((s for s in top['switches'] if s['id']==sid),None)
    if row is None:raise ValueError('stale_switch_target')
    return row['dpid']
def link_target(top,lid):
    row=next((l for l in top['links'] if l['id']==lid),None)
    if row is None:raise ValueError('stale_link_target')
    return row


def evaluate_path(fwd,t,target,required):
    traces=fwd.analyze(t);delivered=[r for r in traces if r['status']=='delivered'];unknowns=[r for r in traces if r['status']=='unknown']
    bad=[r for r in traces if (r['status']=='delivered' and target not in r['path'])] if required else [r for r in traces if target in r['path']]
    evidence={'packet_classes':len(fwd.classes(t)),'possible_branches':len(traces),'examples':(bad or unknowns or delivered or traces)[:8]}
    if bad:return failed('possible_path_constraint_violation',**evidence)
    if unknowns:return unknown('path_indeterminate',**evidence)
    if required and (not delivered or len(delivered)!=len(traces)):return failed('required_path_not_reachable',**evidence)
    return passed('path_constraint_in_supported_forwarding_model',**evidence)


def utilization(link,direction,keys,ev):
    bw=link.get('bandwidth_mbps')
    if not number(bw) or bw<=0 or not keys:return unknown('explicit_workload_and_link_capacity_required')
    values=[];a,b=link['a'],link['b']
    for key in keys:
        r=ev.get(key);seconds=r.get('window_seconds');ports=ev.counters(key,'port')
        if not number(seconds) or seconds<=0:raise ValueError('invalid_counter_window')
        for src,dst,label in [(a,b,'a_to_b'),(b,a,'b_to_a')]:
            if direction not in ('both',label):continue
            e=src if src['kind']=='port' else dst
            sample=ports.get(f"{e['dpid']}:{e['port']}",{})
            counter=sample.get('tx_bytes' if src['kind']=='port' else 'rx_bytes');elapsed=sample.get('sample_seconds')
            if not number(counter) or not number(elapsed) or elapsed<=0:raise ValueError('missing_link_counter')
            values.append({'workload':key,'direction':label,'percent':counter*8/elapsed/1e6/bw*100,'window_seconds':elapsed})
    return values


def distribution(fwd,d,weights,key,ev,tolerance,workload=None):
    w=workload if workload is not None else ev.workloads[key]
    s=w.streams[0]
    if s.kind!='udp_fanout':return unknown('independent_udp_flows_required')
    # Verify the workload actually reaches the intended SELECT group. Use all
    # fanout source ports, and require exactly one candidate group on this DPID.
    groups=set()
    for sp in range(s.source_port,s.source_port+s.fanout):
        traces=fwd.trace(s.source,s.destination,17,sp,s.port)
        if any(r['status']=='unknown' for r in traces):return unknown('distribution_path_indeterminate')
        if not traces or any(r['status']!='delivered' for r in traces):return failed('distribution_path_drops_traffic')
        for r in traces:
            ids={gid for sw,gid in r['groups'] if sw==d}
            if len(ids)!=1:return failed('traffic_not_routed_through_one_select_group')
            groups.update(ids)
    if len(groups)!=1:return unknown('ambiguous_group_attribution')
    gid=next(iter(groups));g=next(x for x in fwd.state['groupdesc'][str(d)] if x['group_id']==gid)
    if g['type']!='SELECT':return failed('not_select_group')
    ports=[]
    for b in g['buckets']:
        if len(b['actions'])!=1 or b['actions'][0]['type']!='OUTPUT':return unknown('complex_group_bucket')
        ports.append(b['actions'][0]['port'])
    actual=dict(zip(ports,[b['weight'] for b in g['buckets']]))
    if len(ports)!=len(actual) or actual!=weights:return failed('group_weights_or_ports_mismatch',actual=actual,expected=weights)
    if ev is None:return passed('select_paths_and_weights_verified',group_id=gid)
    r=ev.get(key)['streams'][0]['result'];counts=ev.counters(key,'group').get(f'{d}:{gid}',{}).get('buckets')
    if not isinstance(counts,list) or len(counts)!=len(ports) or not all(type(v)is int and v>=0 for v in counts) or sum(counts)<100 or r.get('sent_streams')!=s.fanout or not number(r.get('receiver_mbps')) or r['receiver_mbps']<=0 or not number(r.get('received_streams')) or r['received_streams']!=s.fanout:
        return unknown('insufficient_distribution_samples')
    rows=[{'port':p,'packets':n,'observed_percent':100*n/sum(counts),'target_percent':100*weights[p]/sum(weights.values())} for p,n in zip(ports,counts)]
    good=all(abs(x['observed_percent']-x['target_percent'])<=tolerance for x in rows)
    return outcome('PASS' if good else 'FAIL','measured_distribution_within_tolerance' if good else 'distribution_outside_tolerance',group_id=gid,shares=rows,tolerance_percentage_points=tolerance,workload=key,independent_streams=s.fanout,packet_count=sum(counts))


def group_workload(t):
    if t.protocol!='udp' or t.direction!='unidirectional' or t.source_ports is not None or (t.destination_ports is not None and len(t.destination_ports)!=1):raise ValueError('group_requires_unidirectional_udp_and_unrestricted_source_ports')
    return Workload(streams=[Stream(source=t.source,destination=t.destination,kind='udp_fanout',source_port=55000,port=(t.destination_ports or [5243])[0],duration_seconds=5,offered_mbps=20,fanout=32)])

@dataclass
class Check:
    id: str
    kind: str
    severity: str
    evaluate: object
    metadata: dict


def safe(fn,*args):
    try:return fn(*args)
    except (ValueError,KeyError,TypeError,StopIteration,OverflowError,RecursionError) as exc:return unknown(str(exc)[:240] or type(exc).__name__)

class Planner:
    def __init__(self,base,final,inv,top,request,session=None):
        self.base=Forwarding(base,inv,session);self.after=Forwarding(final,inv,session);self.top=top;self.req=request;self.budget=Budget()
        self.base.peer_index=self.after.index
        self.after.peer_index=self.base.index
    def echo(self,t):return self.budget.many(echo_workloads(t,self.base,self.after))
    def constraint(self,row):
        spec=row['definition']['spec'];kind=spec['type'];meta={'revision_id':row['revision_id'],'revision':row['revision'],'definition_hash':row['definition_hash'],'name':row['definition']['name']}
        saved=dict(self.budget.workloads)
        try:
            if row['target_status']!='current':raise ValueError('stale_constraint_target')
            fn=REGISTRY[kind](self,spec)
        except (ValueError,KeyError,TypeError,StopIteration) as exc:
            self.budget.workloads=saved;reason=str(exc);meta['planning_error']=reason;fn=lambda f,e:unknown(reason)
        return Check(row['id'],kind,row['definition']['severity'],fn,meta)
    def policy(self):
        exp=self.req.expected;saved=dict(self.budget.workloads)
        try:
            scope=policy_scope(self.req,self.top)
            if isinstance(exp,Firewall):
                if any(traffic_overlap(exp.traffic,c) for c in exp.controls):raise ValueError('control_overlaps_target')
                keys=self.echo(exp.traffic);controls=[(c,self.echo(c)) for c in exp.controls]
                def check(f,e):
                    result=combine([safe(reach,f,exp.traffic,keys,e,exp.expected)]+[safe(reach,f,c,k,e,'reachable') for c,k in controls])
                    if f is self.base and self.req.binding.operation_type in ('create','enable'):
                        if e is None:
                            target=route_evaluation(f,exp.traffic,'reachable')
                        else:
                            target=safe(reach,f,exp.traffic,keys,e,'reachable')
                        if target['status']!='PASS':
                            return unknown('deny_target_baseline_not_reachable',target=target)
                    return result
                def compare(b,a):
                    if a['status']!='PASS':return a
                    prior=b.get('evidence',{}).get('checks',[])
                    if len(prior)!=len(controls)+1 or any(x['status']!='PASS' for x in prior[1:]):return unknown('control_baseline_unverified')
                    if prior[0]['status']=='UNKNOWN':return unknown('target_baseline_unverified')
                    return a
                return Check('policy','firewall','error',check,{'compare_fn':compare})
            if isinstance(exp,Rate):
                # Bind the measured cap to one exact meter from the proposed changes.
                meters=[c.spec['meter_id'] for c in self.req.changes if c.operation=='add' and c.resource=='meter' and c.dpid==exp.dpid and 'KBPS'in c.spec['flags'] and len(c.spec['bands'])==1 and c.spec['bands'][0]['rate']==exp.rate_kbps]
                if self.req.binding.operation_type in ('repair','reconcile') and not meters:
                    meters=list({a['meter_id'] for c in self.req.changes if c.operation=='add' and c.resource=='flow' and c.dpid==exp.dpid for a in c.spec.get('actions',[]) if a['type']=='METER'})
                    meters=[mid for mid in meters if any(m['meter_id']==mid and 'KBPS' in m['flags'] and len(m['bands'])==1 and m['bands'][0]['rate']==exp.rate_kbps for m in self.after.state['meterconfig'][str(exp.dpid)])]
                if len(meters)!=1:raise ValueError('expected_rate_meter_not_identified')
                mid=meters[0];key=self.budget.add(exp.workload);controls=self.budget.many(exp.controls)
                if any(traffic_overlap(traffic_for_stream(s),traffic_for_stream(c)) for s in exp.workload.streams for w in exp.controls for c in w.streams):raise ValueError('control_overlaps_target')
                if scope is not None:
                    if not all(stream_within(scope,s) for s in exp.workload.streams):raise ValueError('target_workload_outside_policy_match')
                    if any(traffic_overlap(scope,traffic_for_stream(s)) for w in exp.controls for s in w.streams):raise ValueError('control_overlaps_policy_match')
                    pairs={(s.source,s.destination) for s in exp.workload.streams};expected_pairs={(scope.source,scope.destination)}
                    if scope.direction=='bidirectional':expected_pairs.add((scope.destination,scope.source))
                    if pairs!=expected_pairs or len(exp.workload.streams)!=len(expected_pairs):raise ValueError('flow_workload_direction_coverage_missing')
                if exp.target_type=='switch':
                    for s in exp.workload.streams:
                        peer=self.base.peers.get(('host',s.source),(None,None))[0]
                        if not peer or peer[0]!='port' or peer[1]!=exp.dpid:raise ValueError('switch_workload_not_ingress')
                if exp.target_type=='switch' and not any(c.resource=='flow' and c.operation=='add' and c.dpid==exp.dpid and c.spec.get('match')=={'eth_type':2048} and {'type':'METER','meter_id':mid} in c.spec.get('actions',[]) for c in self.req.changes):raise ValueError('aggregate_meter_classifier_not_identified')
                cap=exp.rate_kbps/1000;upper=cap*(1+RATE_TOLERANCE)
                def check(f,e):
                    marker=('meter',exp.dpid,mid)
                    for t in ([scope] if scope is not None else [traffic_for_stream(s) for s in exp.workload.streams]):
                        traces=f.analyze(t)
                        if any(r['status']=='unknown' for r in traces):return unknown('meter_path_indeterminate')
                        if any(r['status']!='delivered' or marker not in r['path'] for r in traces):return failed('target_not_forwarded_through_exact_meter')
                    for w in exp.controls:
                        for s in w.streams:
                            traces=f.analyze(traffic_for_stream(s))
                            if any(r['status']=='unknown' for r in traces):return unknown('control_path_indeterminate')
                            if any(marker in r['path'] or r['status']!='delivered' for r in traces):return failed('control_intersects_meter_or_is_dropped')
                    if e is None:return passed("meter_and_control_paths_verified",meter=mid)
                    value=e.rates(key);control_values=[e.rates(k) for k in controls];drops=e.counters(key,'meter').get(f'{exp.dpid}:{mid}',{}).get('drops')
                    if not number(drops):return unknown('meter_drop_evidence_missing',receiver_mbps=value)
                    senders=[x['result'].get('sender_mbps') for x in e.get(key)['streams']]
                    if not all(number(x) for x in senders) or sum(senders)<=upper:return unknown('insufficient_offered_sender_evidence',sender_mbps=senders)
                    return outcome('PASS' if cap*.65<=value<=upper and drops>0 else 'FAIL','bounded_meter_behavior',receiver_mbps=value,cap_mbps=cap,tolerance_fraction=RATE_TOLERANCE,drops=drops,controls=control_values)
                def baseline(f,e):return passed('baseline_measured',receiver_mbps=e.rates(key),controls=[e.rates(k) for k in controls])
                def compare(b,a):
                    if a['status']!='PASS' or b['status']!='PASS':return a if a['status']=='FAIL' else unknown('rate_evidence_incomplete')
                    old,new=b['evidence'],a['evidence'];base=old['receiver_mbps']
                    if base<=upper and self.req.binding.operation_type in ('create','enable'):return unknown('baseline_does_not_exercise_cap',baseline_mbps=base,upper_mbps=upper)
                    if any(x<=0 for x in old['controls']):return unknown('unrelated_baseline_not_reachable')
                    if any(abs(y-x)>CONTROL_TOLERANCE*x for x,y in zip(old['controls'],new['controls'])):return failed('unrelated_throughput_changed',before=old['controls'],after=new['controls'])
                    return a
                return Check('policy','rate_limit','error',check,{'baseline_fn':baseline,'compare_fn':compare})
            if isinstance(exp,LoadProfile):
                weights={p.port:p.weight for p in exp.ports};key=self.budget.add(exp.workload);controls=self.budget.many(exp.controls)
                target=scope
                if not stream_within(target,exp.workload.streams[0]):raise ValueError('group_workload_outside_policy_match')
                if any(traffic_overlap(target,traffic_for_stream(s)) for w in exp.controls for s in w.streams):raise ValueError('control_overlaps_target')
                def check(f,e):
                    result=distribution(f,exp.dpid,weights,key,e,DISTRIBUTION_TOLERANCE_PP,exp.workload)
                    if result['status']!='PASS':return result
                    gid=result['evidence']['group_id'];traces=f.analyze(target)
                    if any(r['status']=='unknown' for r in traces):return unknown('group_policy_match_path_indeterminate')
                    if any(r['status']!='delivered' or (exp.dpid,gid) not in r['groups'] for r in traces):return failed('group_not_used_for_entire_declared_match')
                    if not any(c.operation=='add' and c.dpid==exp.dpid and ((c.resource=='group' and c.spec.get('group_id')==gid) or (self.req.binding.operation_type in ('repair','reconcile') and c.resource=='flow' and {'type':'GROUP','group_id':gid} in c.spec.get('actions',[]))) for c in self.req.changes):return unknown('measured_group_not_in_proposed_plan')
                    for workload in exp.controls:
                        for stream in workload.streams:
                            traces=f.analyze(traffic_for_stream(stream))
                            if not traces or any(r['status']=='unknown' for r in traces):
                                return unknown('group_control_path_indeterminate')
                            if any(r['status']!='delivered' or (exp.dpid,gid) in r['groups'] for r in traces):
                                return failed('group_control_changed_or_in_target_group')
                    if e is None:return result
                    result['evidence'].update(receiver_mbps=e.rates(key),controls=[e.rates(k) for k in controls]);return result
                def baseline(f,e):return passed('baseline_measured',receiver_mbps=e.rates(key),controls=[e.rates(k) for k in controls])
                def compare(b,a):
                    if a['status']!='PASS':return a
                    if b['status']!='PASS' or b['evidence']['receiver_mbps']<=0 or any(x<=0 for x in b['evidence']['controls']):return unknown('distribution_baseline_unavailable')
                    if a['evidence']['receiver_mbps']<.8*b['evidence']['receiver_mbps'] or any(abs(y-x)>CONTROL_TOLERANCE*x for x,y in zip(b['evidence']['controls'],a['evidence']['controls'])):return failed('distribution_or_control_throughput_regression')
                    return a
                return Check('policy','load_profile','error',check,{'baseline_fn':baseline,'compare_fn':compare})
        except (ValueError,KeyError,TypeError,StopIteration) as exc:
            self.budget.workloads=saved;reason=str(exc);return Check('policy',exp.type,'error',lambda f,e:unknown(reason),{'planning_error':reason})
        raise ValueError('unknown_policy_expectation')


def plan_reach(p,s):
    t=logical_traffic(s['traffic'],p.top);keys=p.echo(t)
    return lambda f,e:reach(f,t,keys,e,s['expected'])
def plan_rate(p,s):
    t=logical_traffic(s['traffic'],p.top);keys=p.budget.many(representative(t,t.protocol+'_rate',s['offered_mbps'],s['duration_seconds']))
    def evaluate(f,e):
        if e is None:return passed('throughput_test_planned')
        rates=[e.rates(k) for k in keys];threshold=s['threshold_mbps'];good=all(x>=threshold for x in rates) if s['type']=='minimum_throughput' else all(x<=threshold for x in rates)
        # A capped receiver alone does not demonstrate a maximum under load.
        if good and s['type']=='maximum_throughput':
            senders=[e.get(k)['streams'][0]['result'].get('sender_mbps') for k in keys]
            if not all(number(x) and x>threshold for x in senders):return unknown('insufficient_offered_sender_evidence',receiver_mbps=rates,sender_mbps=senders,threshold_mbps=threshold)
        return outcome('PASS' if good else 'FAIL','bounded_receiver_threshold',receiver_mbps=rates,threshold_mbps=threshold,workloads=keys)
    return evaluate

def plan_integrity(p,s):
    d=switch_target(p.top,s['switch'])
    def evaluate(f,e):integrity(f.state,f.inv);return passed('normalized_resource_references_valid',dpid=d)
    return evaluate

def plan_link(p,s):
    link=link_target(p.top,s['link'])
    if any(x.kind not in ('tcp_rate','udp_rate','udp_fanout') for w in p.req.workloads for x in w.streams):raise ValueError('link_utilization_requires_explicit_throughput_workloads')
    keys=p.budget.many(p.req.workloads)
    def evaluate(f,e):
        if e is None and keys and number(link.get('bandwidth_mbps')) and link['bandwidth_mbps']>0:return passed('utilization_test_planned')
        values=utilization(link,s['direction'],keys,e)
        if isinstance(values,dict):return values
        return outcome('PASS' if all(x['percent']<=s['maximum_percent'] for x in values) else 'FAIL','bounded_window_link_utilization',windows=values,maximum_percent=s['maximum_percent'])
    return evaluate

def plan_path(p,s):
    t=logical_traffic(s['traffic'],p.top);kind=s['target_kind'];target=('switch',switch_target(p.top,s['target'])) if kind=='switch' else ('port',*port_target(p.top,s['target'])) if kind=='port' else link_key(link_target(p.top,s['target'])['a'],link_target(p.top,s['target'])['b'])
    return lambda f,e:evaluate_path(f,t,target,s['type']=='required_path')
def plan_group(p,s):
    d=switch_target(p.top,s['switch']);weights={}
    for pid,w in zip(s['ports'],s['weights']):
        sw,port=port_target(p.top,pid)
        if sw!=d:raise ValueError('port_switch_mismatch')
        weights[port]=w
    key=p.budget.add(group_workload(logical_traffic(s['traffic'],p.top)))
    return lambda f,e:distribution(f,d,weights,key,e,s['tolerance_percentage_points'],p.budget.workloads[key])

REGISTRY={'reachability':plan_reach,'minimum_throughput':plan_rate,'maximum_throughput':plan_rate,'resource_integrity':plan_integrity,'link_utilization':plan_link,'required_path':plan_path,'forbidden_path':plan_path,'group_distribution':plan_group}
