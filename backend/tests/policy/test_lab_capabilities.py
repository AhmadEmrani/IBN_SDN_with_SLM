"""Offline regression for the new contracts, compilers and lab executor."""
import copy
import json
import unittest
import httpx
from pydantic import ValidationError
from app.capabilities.lab_plan import LabRequest, LabPlan
from app.capabilities.lab_topology import DPIDS, BRIDGES, PORTS, HOSTS, LINKS, BASE_PREFIX, baseline
from app.infrastructure.ryu.lab_adapter import LabRyu, ObservationError, action_signature, match_signature, flow_signature
from app.policy.lab.service import LabService, LabError

EPOCH = (BASE_PREFIX << 48) | 17
RATE = {'schema_version': '1.0', 'capability': 'rate_limit', 'proposal': {
    'target_type': 'flow', 'rate_kbps': 5000,
    'match': {'source': 'h1', 'destination': 'h4', 'protocol': 'udp'}}}
GROUP = {'schema_version': '1.0', 'capability': 'load_profile', 'proposal': {
    'switch': 's1', 'match': {'source': 'h1', 'destination': 'h4', 'protocol': 'udp'},
    'port_weights': [{'port': 2, 'weight': 70}, {'port': 3, 'weight': 30}]}}
SWITCH = {'capability': 'rate_limit', 'proposal': {'target_type': 'switch', 'switch': 's1', 'rate_kbps': 10000}}


class FakeRyu:
    """Simulates Ryu response shape (including legacy string actions/LOCAL)."""
    def __init__(self):
        self.flow_rows = {v: [] for v in DPIDS.values()}
        self.resource_rows = {(k, v): [] for v in DPIDS.values() for k in ('meter', 'group')}
        self.connected = set(DPIDS.values())
        self.calls = []
        self.fail_add_flow = False
        self.fail_delete_resource = False
        self.drop_add_flow = False
        self.down = False
        self.observation_failure = False
        for f in baseline(EPOCH):
            self._store_flow(f)
        for dpid in DPIDS.values():
            self.flow_rows[dpid].append({'cookie': 0, 'table_id': 0, 'priority': 0, 'match': {}, 'actions': ['OUTPUT:CONTROLLER']})

    def _store_flow(self, f):
        observed = copy.deepcopy(f)
        observed['actions'] = action_signature(f['actions'])
        self.flow_rows[f['dpid']].append(observed)

    def switches(self):
        return self.connected

    def flows(self, dpid):
        if self.observation_failure:
            raise ObservationError('stats failure')
        return copy.deepcopy(self.flow_rows[dpid])

    def resources(self, kind, dpid):
        return copy.deepcopy(self.resource_rows[kind, dpid])

    def rows(self, kind, dpid):
        if kind == 'portdesc':
            name = next(k for k, v in DPIDS.items() if v == dpid)
            return [{'port_no': 'LOCAL'}] + [{'port_no': p, 'name': f'{BRIDGES[name]}-eth{p}', 'config': 0,
                                              'state': 1 if self.down else 4} for p in PORTS[name]]
        return self.resources(kind, dpid)

    def add_resource(self, kind, resource):
        self.calls.append('add_' + kind)
        r = copy.deepcopy(resource)
        if kind == 'group':
            for b in r['buckets']:
                b['actions'] = action_signature(b['actions'])
        self.resource_rows[kind, r['dpid']].append(r)

    def delete_resource(self, kind, resource):
        self.calls.append('delete_' + kind)
        if self.fail_delete_resource:
            raise RuntimeError('delete failed')
        self.resource_rows[kind, resource['dpid']] = []

    def add_flow(self, f):
        self.calls.append('add_flow')
        if self.fail_add_flow:
            raise RuntimeError('FlowMod failed')
        if not self.drop_add_flow:
            self._store_flow(f)

    def delete_flow(self, f):
        self.calls.append('delete_flow')
        self.flow_rows[f['dpid']] = [row for row in self.flow_rows[f['dpid']] if flow_signature(row) != flow_signature(f)]


class ContractTests(unittest.TestCase):
    def request(self, value):
        return LabRequest.model_validate(value)

    def invalid(self, value, changes):
        raw = copy.deepcopy(value); raw['proposal'].update(changes)
        with self.assertRaises(ValidationError): self.request(raw)

    def test_rate_valid(self): self.assertEqual(self.request(RATE).proposal.rate_kbps, 5000)
    def test_switch_valid(self): self.assertEqual(self.request(SWITCH).proposal.switch, 's1')
    def test_group_valid(self): self.assertEqual(self.request(GROUP).proposal.port_weights[0].weight, 70)
    def test_rate_invalid_values(self):
        for n in (0, -1, 50001, True, '5000', 1.5):
            with self.subTest(n=n): self.invalid(RATE, {'rate_kbps': n})
    def test_reject_unknown_switch(self): self.invalid(SWITCH, {'switch': 's9'})
    def test_reject_transit_meter(self): self.invalid(RATE, {'switch': 's2'})
    def test_reject_missing_match(self): self.invalid(RATE, {'match': None})
    def test_reject_egress(self): self.invalid(RATE, {'direction': 'egress'})
    def test_reject_injected_id(self): self.invalid(RATE, {'meter_id': 1})
    def test_reject_duplicate_ports(self): self.invalid(GROUP, {'port_weights': [{'port': 2, 'weight': 1}, {'port': 2, 'weight': 1}]})
    def test_reject_wrong_port(self): self.invalid(GROUP, {'port_weights': [{'port': 1, 'weight': 1}, {'port': 3, 'weight': 1}]})
    def test_reject_nonpositive_weight(self): self.invalid(GROUP, {'port_weights': [{'port': 2, 'weight': 0}, {'port': 3, 'weight': 1}]})
    def test_reject_unknown_host(self): self.invalid(RATE, {'match': {'source': 'evil', 'destination': 'h4'}})
    def test_reject_same_host(self): self.invalid(RATE, {'match': {'source': 'h1', 'destination': 'h1'}})
    def test_reject_group_same_edge(self): self.invalid(GROUP, {'match': {'source': 'h1', 'destination': 'h2'}})
    def test_reject_group_reverse_scope(self): self.invalid(GROUP, {'match': {'source': 'h4', 'destination': 'h1'}})
    def test_reject_ports_without_transport(self): self.invalid(RATE, {'match': {'source': 'h1', 'destination': 'h4', 'destination_ports': [80]}})
    def test_reject_cross_capability(self):
        raw = copy.deepcopy(RATE); raw['capability'] = 'load_profile'
        with self.assertRaises(ValidationError): self.request(raw)
    def test_reject_raw_flow_in_plan(self):
        p = LabService(FakeRyu()).plan(self.request(RATE)).model_dump()
        p['flows'] = []
        with self.assertRaises(ValidationError): LabPlan.model_validate(p)
    def test_rate_compiler(self):
        plan = LabService(FakeRyu()).plan(self.request(RATE)); resource, flows = plan.compile()
        self.assertEqual(resource['bands'][0]['rate'], 5000)
        self.assertEqual(flows[0]['match']['ipv4_src'], '10.6.0.1/32')
        self.assertEqual(action_signature(flows[0]['actions']), [f'METER:{plan.resource_id}', 'GOTO_TABLE:1'])
        self.assertLess(flows[0]['priority'], 1010)
        self.assertEqual(flows[0]['table_id'], 0)
    def test_switch_compiler(self):
        _, flows = LabService(FakeRyu()).plan(self.request(SWITCH)).compile()
        self.assertEqual(flows[0]['match'], {'eth_type': 2048})
    def test_group_compiler(self):
        plan = LabService(FakeRyu()).plan(self.request(GROUP)); resource, flows = plan.compile()
        self.assertEqual(resource['type'], 'SELECT')
        self.assertEqual([b['weight'] for b in resource['buckets']], [70, 30])
        self.assertEqual(flows[0]['table_id'], 1)
        self.assertEqual(flows[0]['match']['in_port'], 1)
        self.assertEqual(action_signature(flows[0]['actions']), [f'GROUP:{plan.resource_id}'])
    def test_bidir_rate_same_edge(self):
        raw = copy.deepcopy(RATE); raw['proposal']['match']['direction'] = 'bidirectional'
        raw['proposal']['match']['destination'] = 'h2'
        _, flows = LabService(FakeRyu()).plan(self.request(raw)).compile()
        self.assertEqual(len(flows), 2)
        self.assertEqual(flows[0]['match']['ipv4_src'], flows[1]['match']['ipv4_dst'])
    def test_bidir_rate_cross_edge_rejected(self):
        raw = copy.deepcopy(RATE); raw['proposal']['match']['direction'] = 'bidirectional'
        with self.assertRaises(ValidationError): self.request(raw)

    def test_aliases(self):
        self.assertEqual(match_signature({'nw_src': '10.6.0.1', 'nw_proto': 17, 'tp_dst': '80'}),
                         {'ipv4_src': '10.6.0.1/32', 'ip_proto': 17, 'udp_dst': 80})


class TopologyTests(unittest.TestCase):
    def route(self, source, destination, alternate=False):
        rules = baseline(EPOCH)
        edge, ingress, _, _ = HOSTS[source]
        target_edge, target_port, _, mac = HOSTS[destination]
        seen = set()
        for _ in range(8):
            if (edge, ingress) in seen:
                self.fail('forwarding loop')
            seen.add((edge, ingress))
            matches = [r for r in rules if r['dpid'] == DPIDS[edge] and r['table_id'] == 1
                       and r['match'] == {'in_port': ingress, 'eth_dst': mac}]
            self.assertEqual(len(matches), 1)
            output = matches[0]['actions'][0]['port']
            if alternate and len(seen) == 1 and edge != target_edge:
                output = 3
            if (edge, output) == (target_edge, target_port):
                return seen
            neighbors = [(b, pb) for a, pa, b, pb in LINKS if (a, pa) == (edge, output)]
            neighbors += [(a, pa) for a, pa, b, pb in LINKS if (b, pb) == (edge, output)]
            self.assertEqual(len(neighbors), 1)
            edge, ingress = neighbors[0]
        self.fail('destination unreachable')

    def test_all_ordered_host_pairs_reachable(self):
        for source in HOSTS:
            for destination in HOSTS:
                if source != destination:
                    with self.subTest(source=source, destination=destination):
                        self.route(source, destination)

    def test_all_cross_edge_pairs_have_alternate_route(self):
        for source in HOSTS:
            for destination in HOSTS:
                if HOSTS[source][0] != HOSTS[destination][0]:
                    with self.subTest(source=source, destination=destination):
                        primary = self.route(source, destination)
                        alternate = self.route(source, destination, alternate=True)
                        self.assertTrue(any(edge == 's2' for edge, _ in primary))
                        self.assertTrue(any(edge == 's3' for edge, _ in alternate))

    def test_baseline_no_flood_and_unique_rule_identity(self):
        rules = baseline(EPOCH)
        identities = [(r['dpid'], r['table_id'], r['priority'], tuple(sorted(r['match'].items()))) for r in rules]
        self.assertEqual(len(identities), len(set(identities)))
        self.assertTrue(all(a['type'] in ('OUTPUT', 'GOTO_TABLE') for r in rules for a in r['actions']))
        self.assertTrue(all(a['port'] < 5 for r in rules for a in r['actions'] if a['type'] == 'OUTPUT'))


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.ryu = FakeRyu(); self.service = LabService(self.ryu, pause=lambda _: None, attempts=3)
        self.plan = self.service.plan(LabRequest.model_validate(RATE))

    def test_plan_read_only(self): self.assertEqual(self.ryu.calls, [])
    def test_apply_remove_meter(self):
        self.assertEqual(self.service.apply(self.plan)['state'], 'installed')
        self.assertEqual(self.service.remove(self.plan)['state'], 'absent')
        self.assertEqual(self.ryu.calls, ['add_meter','add_flow','delete_flow','delete_meter'])
    def test_apply_remove_group(self):
        plan = self.service.plan(LabRequest.model_validate(GROUP))
        self.assertEqual(self.service.apply(plan)['state'], 'installed')
        self.assertEqual(self.service.remove(plan)['state'], 'absent')
        self.assertEqual(self.ryu.calls, ['add_group','add_flow','delete_flow','delete_group'])
    def test_idempotent_apply(self):
        self.service.apply(self.plan); self.service.apply(self.plan)
        self.assertEqual(self.ryu.calls, ['add_meter','add_flow'])
    def test_idempotent_remove(self):
        self.assertEqual(self.service.remove(self.plan)['state'], 'absent')
        self.assertEqual(self.ryu.calls, [])
    def test_wrong_topology(self):
        self.ryu.connected.add(1)
        with self.assertRaises(LabError): self.service.apply(self.plan)
        self.assertEqual(self.ryu.calls, [])
    def test_missing_baseline(self):
        self.ryu.flow_rows[101].pop(0)
        with self.assertRaises(LabError): self.service.apply(self.plan)
    def test_link_down(self):
        self.ryu.down = True
        with self.assertRaises(LabError): self.service.apply(self.plan)
        self.assertEqual(self.ryu.calls, [])
    def test_stale_plan(self):
        for flows in self.ryu.flow_rows.values():
            for f in flows:
                if f['cookie'] == EPOCH: f['cookie'] += 1
        with self.assertRaisesRegex(LabError, 'stale'): self.service.apply(self.plan)
    def test_foreign_flow(self):
        self.ryu.flow_rows[101].append({'cookie': 23, 'table_id': 0, 'priority': 800, 'match': {}, 'actions': []})
        with self.assertRaisesRegex(LabError, 'foreign'): self.service.apply(self.plan)
        self.assertEqual(self.ryu.calls, [])
    def test_foreign_resource(self):
        self.ryu.resource_rows['meter',101].append({'meter_id': 99999, 'flags': ['KBPS'], 'bands': []})
        with self.assertRaisesRegex(LabError, 'foreign'): self.service.apply(self.plan)
        self.assertEqual(self.ryu.calls, [])
    def test_flow_failure_compensates(self):
        self.ryu.fail_add_flow = True
        with self.assertRaisesRegex(LabError, 'compensation verified'): self.service.apply(self.plan)
        self.assertEqual(self.service.status(self.plan)['state'], 'absent')
    def test_http_success_without_install_compensates(self):
        self.ryu.drop_add_flow = True
        with self.assertRaisesRegex(LabError, 'compensation verified'): self.service.apply(self.plan)
        self.assertEqual(self.service.status(self.plan)['state'], 'absent')
    def test_failed_cleanup_unresolved(self):
        self.ryu.fail_add_flow = self.ryu.fail_delete_resource = True
        with self.assertRaisesRegex(LabError, 'UNRESOLVED'): self.service.apply(self.plan)
        self.assertEqual(self.service.status(self.plan)['state'], 'partial')
    def test_orphan_requires_confirmation(self):
        resource, _ = self.plan.compile(); self.ryu.add_resource('meter', resource)
        with self.assertRaisesRegex(LabError, 'orphan'): self.service.remove(self.plan)
        self.assertEqual(self.service.remove(self.plan, allow_orphan=True)['state'], 'absent')
    def test_modified_flow_not_deleted(self):
        self.service.apply(self.plan)
        self.ryu.flow_rows[101][-1]['actions'] = []
        with self.assertRaisesRegex(LabError, 'modified'): self.service.remove(self.plan)
        self.assertNotIn('delete_flow', self.ryu.calls)
    def test_observation_error_refuses_mutation(self):
        self.ryu.observation_failure = True
        with self.assertRaises(ObservationError): self.service.apply(self.plan)
        self.assertEqual(self.ryu.calls, [])
    def test_no_second_experiment(self):
        group = self.service.plan(LabRequest.model_validate(GROUP))
        self.service.apply(self.plan)
        with self.assertRaises(LabError): self.service.apply(group)


class RestTests(unittest.TestCase):
    def test_strict_delete_request(self):
        calls = []
        def handler(request):
            calls.append((request.url.path, json.loads(request.content)))
            return httpx.Response(200)
        adapter = LabRyu(httpx.Client(base_url='http://ryu', transport=httpx.MockTransport(handler)))
        plan = LabService(FakeRyu()).plan(LabRequest.model_validate(RATE))
        resource, flows = plan.compile()
        adapter.add_resource('meter', resource); adapter.add_flow(flows[0]); adapter.delete_flow(flows[0]); adapter.delete_resource('meter', resource)
        self.assertEqual([x[0] for x in calls], ['/stats/meterentry/add','/stats/flowentry/add','/stats/flowentry/delete_strict','/stats/meterentry/delete'])
        self.assertEqual(calls[2][1]['cookie_mask'], 2**64 - 1)
        self.assertEqual(calls[3][1], {'dpid': 101, 'meter_id': plan.resource_id})
        adapter.close()
    def test_missing_dpid_not_absent(self):
        adapter = LabRyu(httpx.Client(base_url='http://ryu', transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))))
        with self.assertRaises(ObservationError): adapter.resources('group', 101)
        adapter.close()
    def test_http_errors_propagate(self):
        adapter = LabRyu(httpx.Client(base_url='http://ryu', transport=httpx.MockTransport(lambda r: httpx.Response(500))))
        with self.assertRaises(httpx.HTTPStatusError): adapter.switches()
        adapter.close()

if __name__ == '__main__': unittest.main()
