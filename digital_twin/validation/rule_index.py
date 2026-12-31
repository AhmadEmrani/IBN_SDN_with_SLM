from collections import defaultdict
from ipaddress import IPv4Interface, IPv4Network
from itertools import product

from digital_twin.canonical import digest


class PrefixIndex:
    def __init__(self):
        self.root = {}

    def add(self, network, rule_id):
        node = self.root
        prefix = IPv4Network(network)
        bits = int(prefix.network_address)
        for i in range(prefix.prefixlen):
            node = node.setdefault((bits >> (31 - i)) & 1, {})
        node.setdefault('ids', set()).add(rule_id)

    def matching(self, address):
        bits = int(IPv4Interface(address).ip)
        node = self.root
        result = set(node.get('ids', ()))
        for i in range(32):
            node = node.get((bits >> (31 - i)) & 1)
            if node is None:
                break
            result.update(node.get('ids', ()))
        return result


class RuleIndex:
    # Intersect two prefix tries with exact and wildcard header dimensions.
    def __init__(self, state, hosts):
        self.hosts = hosts
        self.rules = []
        self.src, self.dst = PrefixIndex(), PrefixIndex()
        self.by_field = defaultdict(lambda: defaultdict(set))
        self.queries = {}
        for dpid, flows in state['flow'].items():
            for flow in flows:
                key = len(self.rules)
                self.rules.append((int(dpid), flow, digest([dpid, flow])))
                match = flow['match']
                self.src.add(match.get('ipv4_src', '0.0.0.0/0'), key)
                self.dst.add(match.get('ipv4_dst', '0.0.0.0/0'), key)
                for field in (
                    'eth_type',
                    'eth_src',
                    'eth_dst',
                    'ip_proto',
                    'tcp_src',
                    'tcp_dst',
                    'udp_src',
                    'udp_dst',
                ):
                    self.by_field[field][match.get(field)].add(key)

    def compatible(self, src, dst, proto=None, sp=None, dp=None):
        k = (src, dst, proto)
        if k not in self.queries:
            a, b = self.hosts[src], self.hosts[dst]
            ids = self.src.matching(a['ip']) & self.dst.matching(b['ip'])
            for field, value in [
                ('eth_type', 2048),
                ('eth_src', a['mac'].lower()),
                ('eth_dst', b['mac'].lower()),
                ('ip_proto', proto),
            ]:
                if value is not None:
                    dimension = self.by_field[field]
                    ids.intersection_update(dimension[None] | dimension.get(value, set()))
            if len(self.queries) >= 64:
                self.queries.pop(next(iter(self.queries)))
            self.queries[k] = ids
        ids = self.queries[k]
        if proto in (6, 17):
            prefix = 'tcp_' if proto == 6 else 'udp_'
            for field, value in [('src', sp), ('dst', dp)]:
                if value is not None:
                    dimension = self.by_field[prefix + field]
                    ids = ids.intersection(dimension[None] | dimension.get(value, set()))
        return [self.rules[i] for i in sorted(ids)]

    def classes(self, t, limit, other=None):
        dirs = [(t.source, t.destination, t.source_ports, t.destination_ports)]
        if t.direction == 'bidirectional':
            dirs.append((t.destination, t.source, t.destination_ports, t.source_ports))
        rows = []
        for src, dst, sp, dp in dirs:
            if src not in self.hosts or dst not in self.hosts:
                raise ValueError('unknown_host')
            rules = self.compatible(src, dst)
            if other is not None:
                rules += other.compatible(src, dst)
            matches = [f['match'] for _, f, _ in rules]
            protocols = {'tcp': [6], 'udp': [17], 'icmp': [1]}
            if t.protocol == 'any':
                known = {1, 6, 17} | {
                    r['ip_proto'] for r in matches if 'ip_proto' in r and 0 <= r['ip_proto'] <= 255
                }
                protocols['any'] = sorted(known) + [p for p in range(256) if p not in known][:1]
            for proto in protocols[t.protocol]:
                prefix = {6: 'tcp', 17: 'udp'}.get(proto)
                if not prefix:
                    pairs = [(None, None)]
                else:
                    a = partition(matches, prefix + '_src', sp)
                    b = partition(matches, prefix + '_dst', dp)
                    pairs = product(a, b)
                for x, y in pairs:
                    rows.append((src, dst, proto, x, y))
                    if len(rows) > limit:
                        raise ValueError('packet_class_budget_exceeded')
        return rows


def partition(matches, field, explicit):
    if explicit is not None:
        return explicit
    matched = {r[field] for r in matches if field in r}
    rest = next((x for x in range(49152, 65536) if x not in matched), None)
    if rest is None:
        rest = next((x for x in range(65536) if x not in matched), None)
    return sorted(matched) + ([] if rest is None else [rest])
