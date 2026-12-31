import os
import random
import unittest
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch

from digital_twin import models as m
from digital_twin.constraints import Traffic
from digital_twin.replay import normalize, plan_result
from digital_twin.tests import test_validation as fixture
from digital_twin.tests import test_execution_fence as gate
from digital_twin.validation.forwarding import Forwarding
from digital_twin.validation.forwarding_graph import GraphSession, ForwardingGraph
from digital_twin.validation.settings import Settings


def instrument(s):
    collect = s.source.collect
    s.counters = {}
    for port in s.source.body['inventory']['ports']:
        s.counters.setdefault(str(port['dpid']), []).append(
            dict(port_no=port['number'], rx_bytes=20, tx_bytes=10, rx_packets=3, tx_packets=2)
        )

    def observe():
        body, _, error, start, end = collect()
        return body, dict(port=deepcopy(s.counters)), error, start, end

    s.source.collect = observe


class SelectionTests(unittest.TestCase):
    setUp = fixture.ValidationAPITests.setUp
    tearDown = fixture.ValidationAPITests.tearDown
    top = fixture.ValidationAPITests.top
    sync = fixture.ValidationAPITests.sync
    validate = fixture.ValidationAPITests.validate
    constraint = fixture.ValidationAPITests.constraint
    traffic = fixture.ValidationAPITests.constraint_traffic

    def test_bidirectional_dependency_index(self):
        cid = self.constraint(dict(type='reachability', traffic=self.traffic(444), expected='reachable'))[
            'id'
        ]
        out = self.validate()
        data = self.client.get('/api/v1/validations/' + out['id'] + '/dependencies').json()
        shared = set(data['by_check']['policy']) & set(data['by_check'][cid])
        self.assertTrue(any(x.startswith('rule:') for x in shared))
        self.assertTrue(any(x.startswith('workload:') for x in shared))
        for dep in shared:
            self.assertEqual(set(data['by_resource'][dep]), {cid, 'policy'})

    def test_preexisting_dead_service_is_inconclusive(self):
        def mutate(r):
            for row in r['measurements_before']:
                stream = row['streams'][0]
                if stream['stream']['port'] == 443:
                    stream['result']['reachable'] = False

        self.runtime.mutate = mutate
        self.validate(expected='UNKNOWN')

    def test_controlled_drop_when_host_down(self):
        self.source.body['inventory']['hosts'][1]['up'] = False
        self.sid = self.sync()
        report = self.validate(expected='FAIL')['result']
        self.assertEqual(report['selection']['route'], 'graph_stop')
        self.assertFalse(self.runtime.calls)

    def test_disabled_events_keep_manual_observation(self):
        svc = self.app.state.service
        svc.settings = replace(svc.settings, events=False)
        self.constraint(dict(type='reachability', traffic=self.traffic(), expected='reachable'))
        self.assertFalse(svc.monitor.wakeup.is_set())
        self.validate(expected='FAIL')

    def test_graph_rejects_forbidden_select_branch(self):
        self.source.body = fixture.base_fixture(True)
        self.sid = self.sync()
        port = next(p['id'] for p in self.top()['ports'] if p['dpid'] == 701 and p['number'] == 8)
        self.constraint(
            dict(type='forbidden_path', target_kind='port', target=port, traffic=self.traffic(5243, 'udp'))
        )
        r = self.validate(
            fixture.request(self.sid, fixture.group_changes(), fixture.group_expected()), 'FAIL'
        )['result']
        self.assertEqual(r['selection']['route'], 'graph_stop')
        self.assertFalse(self.runtime.calls)
        self.assertEqual(r['checks'][1]['decision']['reason'], 'possible_path_constraint_violation')

    def test_compatible_service_and_warning(self):
        self.constraint(dict(type='reachability', traffic=self.traffic(444), expected='reachable'))
        self.constraint(dict(type='reachability', traffic=self.traffic(), expected='reachable'), 'warning')
        result = self.validate()['result']
        self.assertEqual(
            [x['metadata']['method'] for x in result['checks']], ['emulation', 'emulation', 'explicit']
        )
        self.assertEqual(len(result['selection']['measured']), 2)
        self.assertEqual(result['warning_count'], 1)

    def test_unrelated_drop_is_not_firewall_evidence(self):
        self.source.body['flow']['701'].append(
            fixture.flow({'eth_type': 2048, 'ip_proto': 6, 'tcp_dst': 443}, [], priority=3000)['spec']
        )
        self.sid = self.sync()
        r = self.validate(expected='UNKNOWN')['result']
        self.assertEqual(r['checks'][0]['decision']['reason'], 'drop_not_attributable_to_candidate')
        self.assertFalse(self.runtime.calls)

    def test_path_change_with_higher_priority(self):
        self.validate()
        spec = fixture.flow({'eth_type': 2048, 'ip_proto': 6, 'tcp_dst': 443}, ['OUTPUT:7'], priority=3000)[
            'spec'
        ]
        self.source.body['flow']['701'].append(spec)
        self.sid = self.sync()
        r = self.validate(expected='FAIL')['result']
        self.assertEqual(r['selection']['route'], 'graph_stop')
        self.assertGreater(r['selection']['graph']['reused_classes'], 0)
        self.assertGreater(r['selection']['graph']['computed_classes'], 0)
        self.source.body['flow']['701'].pop()
        self.sid = self.sync()
        self.validate()
        self.assertGreater(self.app.state.service.monitor.stats()['invalidated_classes'], 0)

    def test_conflict_and_full_emulation_agree(self):
        self.constraint(dict(type='reachability', traffic=self.traffic(), expected='reachable'))
        svc = self.app.state.service
        result = self.validate(expected='FAIL')['result']
        self.assertEqual(result['selection']['route'], 'explicit_conflict')
        svc.settings = replace(svc.settings, conflicts=False)
        self.assertEqual(self.validate(expected='FAIL')['result']['selection']['route'], 'graph_stop')
        svc.settings = replace(svc.settings, selective=False, incremental=False, reuse=False)
        result = self.validate(expected='FAIL')['result']
        self.assertEqual(result['selection']['replica_runs'], 1)
        self.assertEqual(result['selection']['graph']['reused_classes'], 0)

    def test_unavailable_telemetry_reruns_measurement(self):
        self.validate()
        self.validate()
        self.assertEqual(len(self.runtime.calls), 2)
        instrument(self)
        self.validate()
        self.counters['701'][0].pop('rx_packets')
        self.validate()
        self.assertEqual(len(self.runtime.calls), 4)

    def test_origin_does_not_move_to_reused_report(self):
        instrument(self)
        first = self.validate()
        for _ in range(2):
            sel = self.validate()['result']['selection']
            self.assertEqual(sel['route'], 'evidence_reuse')
            self.assertEqual({v['report_id'] for v in sel['reused'].values()}, {first['id']})
            self.assertEqual(
                {v['valid_until'] for v in sel['reused'].values()},
                {first['result']['selection']['measured_until']},
            )
        self.assertEqual(len(self.runtime.calls), 1)
        with patch('digital_twin.validation.evidence.current', return_value=False):
            self.assertEqual(self.validate()['result']['selection']['route'], 'emulation')
        self.assertEqual(len(self.runtime.calls), 2)

    def test_missing_origin_reruns_whole_cohort(self):
        instrument(self)
        old = self.validate()
        with self.f.begin() as db:
            db.delete(db.get(m.ValidationRun, old['id']))
        self.assertEqual(len(self.validate()['result']['selection']['measured']), 2)

    def test_new_constraint_selective_measurement(self):
        instrument(self)
        self.validate()
        self.constraint(dict(type='reachability', traffic=self.traffic(8443), expected='reachable'))
        sel = self.validate()['result']['selection']
        self.assertEqual(sel['route'], 'partial_reuse')
        self.assertEqual((len(sel['measured']), len(sel['reused'])), (1, 2))
        self.assertEqual(self.runtime.calls[-1]['request']['workloads'][0]['streams'][0]['port'], 8443)

    def test_short_measurement_window(self):
        def mutate(r):
            r['measurements_after'][0]['window_seconds'] = 0.2

        self.runtime.mutate = mutate
        self.validate(
            fixture.request(self.sid, fixture.meter_changes(), fixture.rate_expected()), 'UNKNOWN'
        )

    def test_mandatory_minimum_on_denied_workload(self):
        self.constraint(
            dict(
                type='minimum_throughput',
                traffic=self.traffic(),
                threshold_mbps=1.0,
                offered_mbps=20.0,
                duration_seconds=3,
            )
        )
        self.assertEqual(
            self.validate(expected='FAIL')['result']['selection']['route'], 'explicit_conflict'
        )
        self.assertFalse(self.runtime.calls)

    def test_stricter_threshold_rechecks_original_receiver_rate(self):
        instrument(self)
        spec = dict(
            type='maximum_throughput',
            traffic=self.traffic(5243, 'udp'),
            threshold_mbps=6.0,
            offered_mbps=20.0,
            duration_seconds=3,
        )
        row = self.constraint(spec)
        exp = fixture.rate_expected()
        exp['workload']['streams'][0]['source_port'] = 49152
        body = fixture.request(self.sid, fixture.meter_changes(), exp)
        self.validate(body)
        spec['threshold_mbps'] = 5.0
        res = self.client.put(
            '/api/v1/constraints/' + row['id'],
            json={**row['definition'], 'spec': spec},
            headers={'If-Match': '1'},
        )
        self.assertEqual(res.status_code, 200)
        result = self.validate(body, 'FAIL')['result']
        self.assertEqual(result['selection']['route'], 'evidence_reuse')
        self.assertEqual(result['checks'][1]['decision']['evidence']['receiver_mbps'], [5.3])
        self.assertEqual(len(self.runtime.calls), 1)

    def test_explicit_rate_conflict_only_for_same_workload(self):
        exp = fixture.rate_expected()
        exp['workload']['streams'][0]['source_port'] = 49152
        body = fixture.request(self.sid, fixture.meter_changes(), exp)
        self.constraint(
            dict(
                type='minimum_throughput',
                traffic=self.traffic(5243, 'udp'),
                threshold_mbps=8.0,
                offered_mbps=20.0,
                duration_seconds=3,
            )
        )
        self.assertEqual(self.validate(body, 'FAIL')['result']['selection']['route'], 'explicit_conflict')
        self.assertFalse(self.runtime.calls)

    def test_load_drift_then_reset(self):
        instrument(self)
        self.validate()
        self.counters['701'][0]['rx_bytes'] += 1
        self.sync()
        self.counters['701'][0]['rx_bytes'] -= 1
        self.validate()
        self.assertEqual(len(self.runtime.calls), 2)

    def test_capture_gap_invalidates_measurements(self):
        instrument(self)
        self.validate()
        self.source.error = True
        self.assertEqual(self.client.post('/api/v1/sync').json()['status'], 'unavailable')
        self.source.error = False
        self.validate()
        self.assertEqual(len(self.runtime.calls), 2)

    def test_event_diagnostics(self):
        self.constraint(dict(type='reachability', traffic=self.traffic(), expected='blocked'))
        result = self.client.get('/api/v1/validation-settings').json()
        self.assertTrue(result['settings']['events'])
        self.assertEqual(result['events']['constraint_events'], 1)
        self.assertTrue(self.app.state.service.monitor.wakeup.is_set())

    def test_unsupported_duration_disabled_recovery(self):
        data = dict(
            network_id='arbitrary',
            name='oversize',
            severity='error',
            spec=dict(
                type='minimum_throughput',
                traffic=self.traffic(5243, 'udp'),
                threshold_mbps=8.0,
                offered_mbps=20.0,
                duration_seconds=30,
            ),
        )
        self.assertEqual(self.client.post('/api/v1/constraints', json=data).status_code, 422)
        self.assertEqual(
            self.client.post('/api/v1/constraints', json={**data, 'enabled': False}).status_code, 201
        )


class ExecutionTests(unittest.TestCase):
    setUp = gate.ExecutionFenceTests.setUp
    tearDown = gate.ExecutionFenceTests.tearDown
    post = gate.ExecutionFenceTests.post
    step = gate.ExecutionFenceTests.step
    validate = gate.ExecutionFenceTests.validate
    acquire = gate.ExecutionFenceTests.acquire

    def test_untrusted_report_is_never_an_origin_for_execution(self):
        instrument(self)
        self.post('/validations', fixture.request(self.sid))
        self.validate()
        self.assertEqual(len(self.runtime.calls), 2)

    def test_observed_config_round_trip_blocks_old_report(self):
        report = self.validate()
        self.source.body['flow']['701'].append(fixture.flow({'eth_type': 2048, 'ip_proto': 1}, [])['spec'])
        self.post('/sync')
        self.source.body['flow']['701'].pop()
        self.acquire(report, 409)

    def test_stale_after_pass(self):
        instrument(self)
        self.validate()
        report = self.validate()
        self.assertEqual(report['result']['selection']['route'], 'evidence_reuse')
        self.counters['701'][0]['tx_bytes'] += 1
        self.acquire(report, 409)

    def test_stale_before_first_write(self):
        instrument(self)
        self.validate()
        report = self.validate()
        token = self.acquire(report)['token']
        self.counters['701'][0]['tx_packets'] += 1
        self.step(token, report['request']['changes'][0], 409)

    def test_fresh_trusted_evidence_new_report(self):
        instrument(self)
        first = self.validate()
        second = self.validate()
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(len(self.runtime.calls), 1)
        self.assertEqual(self.acquire(second)['report_id'], second['id'])

    def test_no_deferred_preview_when_replica_cannot_model_link(self):
        self.source.body['inventory']['links'][0]['reconstruction_supported'] = False
        self.sid = self.post('/sync')['snapshot_id']
        preview = self.validate('preview', 'UNKNOWN')
        self.assertEqual(preview['result']['selection']['route'], 'unsupported_replica')
        self.acquire(preview, 409)

    def test_conditional_review_cannot_hide_unsupported_workload(self):
        top = self.client.get('/api/v1/networks/arbitrary/topology').json()
        self.post(
            '/constraints',
            dict(
                network_id='arbitrary',
                name='Utilization',
                severity='error',
                spec=dict(type='link_utilization', link=top['links'][0]['id'], maximum_percent=75.0),
            ),
            201,
        )
        report = self.validate('preview', 'UNKNOWN')
        self.acquire(report, 409)
        self.assertFalse(self.runtime.calls)


class IndexTests(unittest.TestCase):
    def test_split_merge_and_cold_equivalence(self):
        body = fixture.base_fixture()
        base = normalize(body)
        state = deepcopy(base)
        inv = body['inventory']
        store = ForwardingGraph(limit=30)
        t = Traffic.model_validate(fixture.traffic(port=None))
        rng = random.Random(137)
        active = {}
        for i in range(45):
            port = rng.randrange(8000, 8010)
            item = fixture.flow({'eth_type': 2048, 'ip_proto': 6, 'tcp_dst': port}, [], cookie=port)
            if port in active:
                del active[port]
                item['operation'] = 'delete'
            else:
                active[port] = item
            state, _ = plan_result(state, inv, [item])
            graph = Forwarding(state, inv, GraphSession(store, str(i), 'test'))
            self.assertEqual(len(graph.classes(t)), len(active) + 1)
            self.assertEqual(graph.analyze(t), Forwarding(state, inv).analyze(t))
            for p in range(8000, 8010):
                self.assertEqual(
                    graph.trace('alice', 'bob', 6, 49152, p)[0]['status'],
                    'dropped' if p in active else 'delivered',
                )
        self.assertLessEqual(store.stats()['classes'], 30)

    def test_disjoint_network_does_not_spend_class_budget(self):
        body = fixture.base_fixture()
        body['flow']['701'].extend(
            fixture.flow({'eth_type': 2048, 'ipv4_dst': '10.9.0.0/16', 'ip_proto': 6, 'tcp_dst': n}, [])[
                'spec'
            ]
            for n in range(400)
        )
        f = Forwarding(normalize(body), body['inventory'])
        self.assertEqual(len(f.classes(Traffic.model_validate(fixture.traffic(port=None)))), 1)

    def test_link_listener_version_change(self):
        from digital_twin.lab.link_events import LinkEvents

        events = LinkEvents('a' * 32)
        cursor = events.read('0')['version']
        self.assertEqual(cursor, events.version())
        with events.changed:
            events.seq += 1
            events.changed.notify_all()
        self.assertNotEqual(events.read(cursor)['version'], cursor)

    def test_invalid_flags(self):
        with patch.dict(os.environ, TWIN_REUSE_EVIDENCE='maybe'), self.assertRaises(ValueError):
            Settings.read()
        with patch.dict(os.environ, TWIN_SELECTIVE_VALIDATION='false'):
            s = Settings.read()
            self.assertFalse(s.reuse or s.defer_preview or s.conflicts)
