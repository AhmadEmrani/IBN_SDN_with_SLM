"""Pure description of the isolated Stage 6 diamond; no runtime dependencies."""
from itertools import product

DPIDS = {f's{i}': 100 + i for i in range(1, 5)}
BRIDGES = {name: f's6{name[1:]}' for name in DPIDS}
HOSTS = {
    'h1': ('s1', 1, '10.6.0.1', '02:00:00:06:00:01'),
    'h2': ('s1', 4, '10.6.0.2', '02:00:00:06:00:02'),
    'h3': ('s4', 4, '10.6.0.3', '02:00:00:06:00:03'),
    'h4': ('s4', 1, '10.6.0.4', '02:00:00:06:00:04'),
}
LINKS = (('s1', 2, 's2', 1), ('s1', 3, 's3', 1),
         ('s2', 2, 's4', 2), ('s3', 2, 's4', 3))
PORTS = {name: (1, 4, 2, 3) if name in ('s1', 's4') else (1, 2)
         for name in DPIDS}
BASE_PREFIX = 0x6A01
PLAN_PREFIX = 0x6A02
BASE_PRIORITY = 10
FORWARD_PRIORITY = 100
CAPABILITY_PRIORITY = 800  # Firewall remains 1010..1999 in table 0.
LINK_RATE_KBPS = 50_000


def host(name):
    try:
        return HOSTS[name]
    except KeyError as exc:
        raise ValueError(f'unknown lab host: {name}') from exc


def baseline(epoch):
    """Static unicast forwarding, no flood, no loop. Both branches deliver.

    Default inter-edge traffic uses branch s2. Alternate branch s3 is reachable
    when a SELECT rule at the source edge overrides the default in table 1.
    """
    rules = []
    for switch, dpid in DPIDS.items():
        def add(table, priority, match, actions):
            rules.append(dict(dpid=dpid, cookie=epoch, table_id=table,
                              priority=priority, match=match, actions=actions))
        add(0, BASE_PRIORITY, {}, [{'type': 'GOTO_TABLE', 'table_id': 1}])
        for ingress, (edge, port, _, mac) in product(PORTS[switch], HOSTS.values()):
            output = None
            if switch in ('s1', 's4'):
                if edge == switch and ingress != port:
                    output = port
                elif edge != switch and ingress in (1, 4):
                    output = 2
            elif ingress == 1 and edge == 's4':
                output = 2
            elif ingress == 2 and edge == 's1':
                output = 1
            if output is not None:
                add(1, FORWARD_PRIORITY, {'in_port': ingress, 'eth_dst': mac},
                    [{'type': 'OUTPUT', 'port': output}])
    return rules
