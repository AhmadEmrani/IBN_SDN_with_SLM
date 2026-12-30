"""Check declared behavioral expectations against a normalized Policy definition.

This adapter knows the three current capability contracts, not Mininet fixture
names or compiler implementation. Stage 8E must still bind the exact reserved
revision/bundle to the trusted Policy DB and execution gate.
"""
from ipaddress import IPv4Interface, IPv4Network
from digital_twin.constraints import Traffic
from digital_twin.validation.contracts import Firewall, Rate, LoadProfile


def require(condition,reason):
    if not condition:raise ValueError(reason)


def policy_scope(req,top):
    d=req.definition;e=req.expected;scope=d['scope'];switches={s['name']:s['dpid'] for s in top['switches']}
    require(scope['network_id']==req.network_id,'definition_network_mismatch')
    if isinstance(e,Firewall):
        match=d['match'];require(d['action']['type']=='deny' and e.expected=='blocked','firewall_action_mismatch')
        def host_name(value):
            network=IPv4Network(value)
            require(network.prefixlen==32,'cidr_scope_not_supported_for_behavioral_validation')
            names=[h['name'] for h in top['hosts'] if IPv4Interface(h['ip']).ip==network.network_address]
            require(len(names)==1,'policy_host_not_uniquely_bound');return names[0]
        expected=Traffic.model_validate({**match,'source':host_name(match['source']['value']),'destination':host_name(match['destination']['value'])})
        require(e.traffic==expected,'firewall_traffic_mismatch')
        require({int(x) for x in scope['switches']}<={s['dpid'] for s in top['switches']},'firewall_scope_not_live')
        return expected
    p=d['proposal'];require([str(e.dpid)]==scope['switches'],'resource_scope_mismatch')
    if p.get('switch') is not None:require(switches.get(p['switch'])==e.dpid,'resource_switch_mismatch')
    if isinstance(e,Rate):
        require(p['target_type']==e.target_type and p['rate_kbps']==e.rate_kbps and p.get('direction','ingress')=='ingress','rate_expectation_mismatch')
        if e.target_type=='switch':require(p.get('match') is None,'switch_match_not_null');return None
        return Traffic.model_validate(p['match'])
    if isinstance(e,LoadProfile):
        require({x['port']:x['weight'] for x in p['port_weights']}=={x.port:x.weight for x in e.ports},'group_expectation_mismatch')
        return Traffic.model_validate(p['match'])
    raise ValueError('unsupported_policy_type')


def stream_within(t,s):
    protocol='icmp' if s.kind=='ping' else 'tcp' if s.kind.startswith('tcp') else 'udp'
    if t.protocol not in ('any',protocol):return False
    pairs=[(t.source,t.destination,t.source_ports,t.destination_ports)]
    if t.direction=='bidirectional':pairs.append((t.destination,t.source,t.destination_ports,t.source_ports))
    for a,b,sp,dp in pairs:
        if (s.source,s.destination)!=(a,b):continue
        if dp is not None and s.port not in dp:continue
        if sp is not None and (s.source_port is None or any(x not in sp for x in range(s.source_port,s.source_port+s.fanout))):continue
        return True
    return False
