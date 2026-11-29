"""Compile a typed rate cap into one meter and bounded classifier flows."""
from app.capabilities.lab_topology import DPIDS, CAPABILITY_PRIORITY, host
from app.capabilities.traffic_match import compile_matches
from app.capabilities.rate_limit.schema import RateLimitSpec


def compile_rate_limit(spec: RateLimitSpec, *, cookie: int, resource_id: int):
    switch = spec.switch or host(spec.match.source)[0]
    dpid = DPIDS[switch]
    matches = [{'eth_type': 2048}] if spec.target_type == 'switch' else list(compile_matches(spec.match))
    resource = {'dpid': dpid, 'meter_id': resource_id, 'flags': ['KBPS', 'STATS'],
                'bands': [{'type': 'DROP', 'rate': spec.rate_kbps, 'burst_size': 0}]}
    flows = [dict(dpid=dpid, cookie=cookie, table_id=0, priority=CAPABILITY_PRIORITY,
                  match=m, actions=[{'type': 'METER', 'meter_id': resource_id},
                                    {'type': 'GOTO_TABLE', 'table_id': 1}]) for m in matches]
    return resource, flows
