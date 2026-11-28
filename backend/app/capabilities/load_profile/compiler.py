"""Compile SELECT group and a source-edge steering classifier in table 1."""
from app.capabilities.lab_topology import DPIDS, CAPABILITY_PRIORITY, host
from app.capabilities.traffic_match import compile_matches
from app.capabilities.load_profile.schema import LoadProfileSpec


def compile_load_profile(spec: LoadProfileSpec, *, cookie: int, resource_id: int):
    dpid = DPIDS[spec.switch]
    resource = {'dpid': dpid, 'group_id': resource_id, 'type': 'SELECT',
                'buckets': [{'weight': p.weight, 'watch_port': 4294967295,
                             'watch_group': 4294967295,
                             'actions': [{'type': 'OUTPUT', 'port': p.port}]}
                            for p in spec.port_weights]}
    ingress = host(spec.match.source)[1]
    flows = [dict(dpid=dpid, cookie=cookie, table_id=1, priority=CAPABILITY_PRIORITY,
                  match={**m, 'in_port': ingress},
                  actions=[{'type': 'GROUP', 'group_id': resource_id}])
             for m in compile_matches(spec.match)]
    return resource, flows
