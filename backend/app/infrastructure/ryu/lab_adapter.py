"""Ryu OF1.3 REST transport for lab-owned meters, groups and flows.

A successful POST is not proof of installation. All mutation outcomes must be
confirmed by separate stats queries. Missing/malformed replies are errors.
"""
import ipaddress
import httpx
from app.config import RYU_URL


class ObservationError(RuntimeError):
    pass


def match_signature(match):
    if not isinstance(match, dict):
        raise ObservationError('invalid match')
    aliases = {'dl_type': 'eth_type', 'nw_src': 'ipv4_src', 'nw_dst': 'ipv4_dst',
               'nw_proto': 'ip_proto', 'dl_dst': 'eth_dst'}
    out = {}
    for name, value in match.items():
        key = aliases.get(name, name)
        if key in ('ipv4_src', 'ipv4_dst'):
            value = str(ipaddress.IPv4Network(str(value), strict=False))
        elif key in ('eth_type', 'ip_proto', 'in_port', 'tcp_src', 'tcp_dst', 'udp_src', 'udp_dst', 'tp_src', 'tp_dst'):
            value = int(value)
        elif key == 'eth_dst':
            value = str(value).lower()
        if key in out:
            raise ObservationError('duplicate match alias')
        out[key] = value
    for suffix in ('src', 'dst'):
        key = f'tp_{suffix}'
        if key in out:
            proto = {6: 'tcp', 17: 'udp'}.get(out.get('ip_proto'))
            if proto is None or f'{proto}_{suffix}' in out:
                raise ObservationError('ambiguous transport alias')
            out[f'{proto}_{suffix}'] = out.pop(key)
    return out


def action_signature(actions):
    if not isinstance(actions, list):
        raise ObservationError('invalid action list')
    result = []
    fields = {'GOTO_TABLE': 'table_id', 'METER': 'meter_id', 'GROUP': 'group_id', 'OUTPUT': 'port'}
    for a in actions:
        if isinstance(a, str):
            result.append(a)
        elif isinstance(a, dict) and a.get('type') in fields:
            kind = a['type']
            result.append(f'{kind}:{int(a[fields[kind]])}')
        else:
            raise ObservationError(f'unsupported action representation: {a!r}')
    return result


def flow_signature(flow):
    return (int(flow['cookie']), int(flow['table_id']), int(flow['priority']),
            match_signature(flow['match']), action_signature(flow['actions']),
            int(flow.get('idle_timeout', 0)), int(flow.get('hard_timeout', 0)))


def resource_signature(kind, resource):
    if kind == 'meter':
        flags = resource['flags']
        if isinstance(flags, str):
            flags = [flags]
        if not isinstance(flags, list):
            raise ObservationError('invalid meter flags')
        return (int(resource['meter_id']), tuple(sorted(flags)),
                [(b['type'], int(b['rate']), int(b.get('burst_size', 0))) for b in resource['bands']])
    if kind == 'group':
        return (int(resource['group_id']), resource['type'],
                [(int(b['weight']), int(b.get('watch_port', 4294967295)),
                  int(b.get('watch_group', 4294967295)), action_signature(b['actions']))
                 for b in resource['buckets']])
    raise ValueError('unknown resource kind')


class LabRyu:
    def __init__(self, client=None):
        self.client = client or httpx.Client(base_url=RYU_URL, timeout=5)

    def close(self):
        self.client.close()

    def _get(self, path):
        response = self.client.get(path)
        response.raise_for_status()
        return response.json()

    def _post(self, path, body):
        self.client.post(path, json=body).raise_for_status()

    def switches(self):
        result = self._get('/stats/switches')
        if not isinstance(result, list):
            raise ObservationError('switch response must be list')
        return {int(v) for v in result}

    def rows(self, kind, dpid):
        result = self._get(f'/stats/{kind}/{dpid}')
        if not isinstance(result, dict) or not isinstance(result.get(str(dpid)), list):
            raise ObservationError(f'missing {kind} rows for {dpid}')
        rows = result[str(dpid)]
        if any(not isinstance(row, dict) for row in rows):
            raise ObservationError(f'malformed {kind} rows')
        return rows

    def flows(self, dpid):
        return self.rows('flow', dpid)

    def resources(self, kind, dpid):
        return self.rows({'meter': 'meterconfig', 'group': 'groupdesc'}[kind], dpid)

    def add_resource(self, kind, resource):
        self._post(f'/stats/{kind}entry/add', resource)

    def delete_resource(self, kind, resource):
        self._post(f'/stats/{kind}entry/delete', {k: resource[k] for k in ('dpid', f'{kind}_id')})

    def add_flow(self, flow):
        self._post('/stats/flowentry/add', flow)

    def delete_flow(self, flow):
        body = {k: flow[k] for k in ('dpid', 'cookie', 'table_id', 'priority', 'match')}
        body['cookie_mask'] = (1 << 64) - 1
        self._post('/stats/flowentry/delete_strict', body)
