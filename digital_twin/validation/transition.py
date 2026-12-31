"""Conservative behavioral removal checks. Strict deletes are also read back.

Removal must preserve control traffic and leave target traffic reachable; a
rate/group removal must not degrade measured target/control throughput.
"""
from digital_twin.validation.contracts import Firewall
from digital_twin.validation.evaluators import Check, safe, reach, combine, unknown, failed, passed, CONTROL_TOLERANCE
from digital_twin.validation.policy_binding import policy_scope
from digital_twin.validation.evaluators import traffic_for_stream


def removal(planner):
    exp=planner.req.expected
    policy_scope(planner.req,planner.top)
    if any(c.operation!='delete' for c in planner.req.changes):
        raise ValueError('removal_requires_delete_only')
    if isinstance(exp,Firewall):
        target=exp.traffic;keys=planner.echo(target)
        controls=[(c,planner.echo(c)) for c in exp.controls]
        def checks(f,e,expected):
            return combine([safe(reach,f,target,keys,e,expected)]+[safe(reach,f,c,k,e,'reachable') for c,k in controls])
        def compare(b,a):
            if a['status']!='PASS':return a
            if b['status']!='PASS':return unknown('removal_baseline_unverified')
            return a
        return Check('policy',exp.type,'error',lambda f,e:checks(f,e,'reachable'),{'baseline_fn':lambda f,e:checks(f,e,'blocked'),'compare_fn':compare})
    key=planner.budget.add(exp.workload);controls=planner.budget.many(exp.controls)
    def evaluate(f,e):
        for w in [exp.workload,*exp.controls]:
            for s in w.streams:
                traces=f.analyze(traffic_for_stream(s))
                if any(r['status']=='unknown' for r in traces):return unknown('removal_path_indeterminate')
                if not traces or any(r['status']!='delivered' for r in traces):return failed('removal_traffic_not_forwarded')
        if e is None:return passed('removal_paths_verified')
        return passed('removal_workload_measured',receiver_mbps=e.rates(key),controls=[e.rates(k) for k in controls])
    def compare(b,a):
        if a['status']!='PASS':return a
        if b['status']!='PASS':return unknown('removal_baseline_unverified')
        old,new=b['evidence'],a['evidence']
        if old['receiver_mbps']<=0 or any(v<=0 for v in old['controls']):return unknown('removal_baseline_not_exercised')
        if new['receiver_mbps']<.8*old['receiver_mbps'] or any(abs(y-x)>CONTROL_TOLERANCE*x for x,y in zip(old['controls'],new['controls'])):return failed('removal_throughput_regression',before=old,after=new)
        return a
    return Check('policy',exp.type,'error',evaluate,{'compare_fn':compare})
