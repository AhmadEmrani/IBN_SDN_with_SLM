"""Server-selected bounded workloads for trusted policy-backend requests.

No fixed topology names; never accept expected behavior from the SLM or operator.
An unsupported policy or insufficient control traffic is a refusal, not PASS.
"""
from copy import deepcopy
from ipaddress import IPv4Interface, IPv4Network
from itertools import permutations
from typing import Literal
from pydantic import Field, model_validator
from digital_twin.experiment_contract import Strict, Change
from digital_twin.validation.contracts import Binding, ValidationRequest
from digital_twin.validation.workload import Stream, Workload
from digital_twin.validation.evaluators import traffic_overlap, group_workload
from digital_twin.validation.forwarding import Forwarding
from digital_twin.constraints import Traffic
from digital_twin.canonical import digest
from digital_twin.replay import normalize, NORMALIZERS, slot


class AutomaticRequest(Strict):
    purpose: Literal['preview', 'execution']
    network_id: str = Field(min_length=1, max_length=64)
    snapshot_id: str = Field(min_length=1, max_length=64)
    binding: Binding
    definition: dict
    changes: list[Change] = Field(min_length=1, max_length=256)

    @model_validator(mode='after')
    def hashes(self):
        if self.binding.definition_hash != digest(self.definition):
            raise ValueError('definition_hash_mismatch')
        if self.binding.plan_hash != digest([c.model_dump(mode='json') for c in self.changes]):
            raise ValueError('plan_hash_mismatch')
        return self


def missing_only(changes, body):
    """Repair is additive, exact slots only; never overwrite a modified entry."""
    base = normalize(body)
    result = []
    for c in changes:
        if c['operation'] != 'add':
            raise ValueError('repair_not_additive')
        kind = {'flow':'flow', 'meter':'meterconfig', 'group':'groupdesc'}[c['resource']]
        spec = NORMALIZERS[kind](c['spec'])
        rows = base[kind][str(c['dpid'])]
        same = [r for r in rows if slot(kind, r) == slot(kind, spec)]
        if not same:
            result.append(c)
        elif same != [spec]:
            raise ValueError('modified_repair_slot')
    return result


def _reachable(fwd, traffic, avoid=None):
    traces = fwd.analyze(traffic)
    return bool(traces) and all(t['status']=='delivered' and (avoid is None or ('switch',avoid) not in t['path']) for t in traces)


def _rate_stream(t, port=5243, offered=20.0):
    if t.protocol not in ('any','tcp','udp'):
        raise ValueError('automatic_rate_requires_transport')
    if len(t.source_ports or [])>1 or len(t.destination_ports or [])>1:
        raise ValueError('automatic_rate_multiple_port_classes_unsupported')
    return Stream(source=t.source, destination=t.destination,
                  kind=('tcp' if t.protocol=='tcp' else 'udp')+'_rate',
                  port=(t.destination_ports or [port])[0],
                  source_port=(t.source_ports or [49152])[0],
                  offered_mbps=offered, duration_seconds=15)


def derive(auto, body):
    d=auto.definition; inv=body['inventory']; f=Forwarding(normalize(body),inv)
    hosts=sorted(f.hosts); kind=d['policy']['type']; scope=d['scope']
    if scope['network_id']!=auto.network_id or inv['network_id']!=auto.network_id:
        raise ValueError('network_scope_mismatch')
    # Use observed host identity, never a fixture assumption.
    def host_name(cidr):
        n=IPv4Network(cidr)
        choices=[h for h in hosts if IPv4Interface(f.hosts[h]['ip']).ip==n.network_address]
        if n.prefixlen!=32 or len(choices)!=1:raise ValueError('policy_host_not_uniquely_bound')
        return choices[0]
    def control(target, *, avoid=None, protocol='udp'):
        pairs=list(permutations(hosts,2))
        # Prefer the same endpoints with a different transport port, then disjoint host pairs.
        if target is not None:
            pairs.sort(key=lambda p: (p!=(target.source,target.destination), bool(set(p)&{target.source,target.destination}),p))
        for a,b in pairs:
            for port in (444,5244,5245,8443):
                t=Traffic(source=a,destination=b,protocol=protocol,destination_ports=[port])
                if target is not None and traffic_overlap(target,t):continue
                if _reachable(f,t,avoid):return t
        raise ValueError('no_independent_reachable_control')
    if kind=='firewall':
        match=d['match'];t=Traffic.model_validate({**match,'source':host_name(match['source']['value']),'destination':host_name(match['destination']['value'])})
        c=control(t,protocol='udp' if t.protocol=='udp' else 'tcp')
        expected={'type':kind,'traffic':t.model_dump(mode='json'),'expected':'blocked','controls':[c.model_dump(mode='json')]}
        workloads=[]
    else:
        p=d['proposal'];dpid=int(scope['switches'][0]);target=Traffic.model_validate(p['match']) if p.get('match') else None
        if kind=='rate_limit':
            cap=p['rate_kbps']/1000
            # Exercise the cap while preserving the bounded 100 Mbps workload budget.
            offered=max(20.0,cap*1.6)
            if p['target_type']=='switch':
                streams=[]
                for a,b in sorted(permutations(hosts,2),key=lambda p:(f.peers.get(('host',p[1]),((None,None),None))[0][1]==dpid,p)):
                    peer=f.peers.get(('host',a),(None,None))[0]
                    if not peer or peer[0]!='port' or peer[1]!=dpid:continue
                    t=Traffic(source=a,destination=b,protocol='udp')
                    if not _reachable(f,t):continue
                    if streams and streams[0].source==a:continue
                    streams.append(_rate_stream(t,5243+len(streams),max(20.0,cap*.8)))
                    if len(streams)==2:break
                if len(streams)!=2:raise ValueError('two_independent_ingress_hosts_required')
                c=control(None,avoid=dpid)
            else:
                if target is None:raise ValueError('missing_flow_match')
                streams=[_rate_stream(target,offered=offered)]
                if target.direction=='bidirectional':
                    reverse=Traffic(source=target.destination,destination=target.source,protocol=target.protocol,source_ports=target.destination_ports,destination_ports=target.source_ports)
                    streams.append(_rate_stream(reverse,5244,offered=offered))
                c=control(target)
            w=Workload(streams=streams);ctrl=Workload(streams=[_rate_stream(c,5245)])
            expected={'type':kind,'target_type':p['target_type'],'dpid':dpid,'rate_kbps':p['rate_kbps'],'workload':w.model_dump(mode='json'),'controls':[ctrl.model_dump(mode='json')]}
            workloads=[w.model_dump(mode='json')]
        elif kind=='load_profile':
            w=group_workload(target);c=control(target);ctrl=Workload(streams=[_rate_stream(c,5245)])
            expected={'type':kind,'dpid':dpid,'ports':p['port_weights'],'workload':w.model_dump(mode='json'),'controls':[ctrl.model_dump(mode='json')]}
            workloads=[w.model_dump(mode='json')]
        else:raise ValueError('unsupported_policy_type')
    changes=[c.model_dump(mode='json') for c in auto.changes]
    if auto.binding.operation_type in ('repair','reconcile'):
        changes=missing_only(changes,body)
        if not changes:raise ValueError('repair_has_no_missing_changes')
    data=auto.binding.model_dump(mode='json');data['plan_hash']=digest(changes)
    return ValidationRequest.model_validate({'network_id':auto.network_id,'snapshot_id':auto.snapshot_id,'binding':data,'definition':deepcopy(d),'changes':changes,'expected':expected,'workloads':workloads,'confirm_isolated_lab':True})
