"""Conservative match overlap, independent of logical network aliases."""
from ipaddress import ip_network
from app.capabilities.lab_topology import DPIDS
from app.policy.domain.policy_contract import compile_definition

DIAMOND_DPIDS = frozenset(DPIDS.values())


def physical_scope(policy):
    dpids = {int(d) for d in policy.scope.switches}
    if dpids & DIAMOND_DPIDS:
        dpids |= DIAMOND_DPIDS
    return {(policy.scope.network_id, dpid) for dpid in dpids}


def matches_overlap(left, right):
    # Missing key is a wildcard. All emitted IPv4 matches use these fields.
    # Ignore transport ports for conservative conflict detection, as legacy firewall does.
    for key in ('eth_type', 'ip_proto', 'in_port'):
        if key in left and key in right and left[key] != right[key]:
            return False
    for key in ('ipv4_src', 'ipv4_dst'):
        if key in left and key in right and not ip_network(left[key]).overlaps(ip_network(right[key])):
            return False
    return True


def conflicts(a, b):
    _, left = compile_definition(a, 1)
    _, right = compile_definition(b, 1)
    return any((x['dpid'] == y['dpid'] or {x['dpid'], y['dpid']} <= DIAMOND_DPIDS) and matches_overlap(x['match'], y['match']) for x in left for y in right)
