"""Offline durable lifecycle tests: real ORM/compilers; SQLite and fake Ryu.

PostgreSQL concurrency, Airflow and OpenFlow integration require host smoke.
"""
import copy
from datetime import datetime, timedelta, timezone
import unittest
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import sessionmaker
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from pydantic import ValidationError

from app.capabilities.lab_topology import DPIDS, PORTS, BRIDGES, BASE_PREFIX, baseline
from app.infrastructure.ryu.lab_adapter import flow_signature, action_signature
from app.infrastructure.database.session import Base
from app.policy.domain.policy_contract import parse_policy, compile_definition
from app.policy.lifecycle.submission_service import submit, SubmissionError
from app.policy.lifecycle.execution_service import run_operation, OperationBusy
from app.policy.persistence.models import PolicyRecord, PolicyOperation, PolicyRevision, ScopeReservation, FlowDeployment, OutboxEvent, ReconciliationFinding, ResourceDeployment
from app.policy.reconciliation.resource_observer import observe_resources, stage_resource_repair
from app.policy.reconciliation.recovery import quarantine_expired, recover


@compiles(JSONB, 'sqlite')
def _sqlite_jsonb(_type, _compiler, **_kwargs):
    return 'JSON'


EPOCH = (BASE_PREFIX << 48) | 17


def rate(source='h1', destination='h4', kbps=5000, protocol='udp'):
    return {'schema_version': '1.0', 'policy': {'name': 'rate', 'type': 'rate_limit'},
            'scope': {'network_id': 'diamond', 'switches': ['101']},
            'proposal': {'target_type': 'flow', 'rate_kbps': kbps,
                         'match': {'source': source, 'destination': destination, 'protocol': protocol}}}


def group(source='h2', destination='h3'):
    return {'schema_version': '1.0', 'policy': {'name': 'group', 'type': 'load_profile'},
            'scope': {'network_id': 'diamond', 'switches': ['101']},
            'proposal': {'switch': 's1', 'match': {'source': source, 'destination': destination, 'protocol': 'udp'},
                         'port_weights': [{'port': 2, 'weight': 70}, {'port': 3, 'weight': 30}]}}


def firewall(network='diamond', dpid='101', src='10.6.0.1', dst='10.6.0.4'):
    return {'schema_version': '1.0', 'policy': {'name': 'drop', 'type': 'firewall'},
            'scope': {'network_id': network, 'switches': [dpid]},
            'match': {'source': {'value': src}, 'destination': {'value': dst}, 'protocol': 'udp'},
            'action': {'type': 'deny'}}


class FakeDiamond:
    def __init__(self, epoch=EPOCH):
        self.flow_rows = {d: [] for d in DPIDS.values()}
        self.resource_rows = {(k, d): [] for k in ('meter', 'group') for d in DPIDS.values()}
        self.calls = []
        self.fail_once = None
        self.fail_always = set()
        self.connected = set(DPIDS.values())
        for f in baseline(epoch):
            self._store(f)
        for d in self.connected:
            self.flow_rows[d].append({'cookie': 0, 'table_id': 0, 'priority': 0, 'match': {}, 'actions': ['OUTPUT:CONTROLLER']})

    def _store(self, f):
        row = copy.deepcopy(f)
        row['actions'] = action_signature(f['actions'])
        slot = flow_signature(row)[1:4]
        self.flow_rows[f['dpid']] = [r for r in self.flow_rows[f['dpid']] if flow_signature(r)[1:4] != slot]
        self.flow_rows[f['dpid']].append(row)

    def switches(self):
        return self.connected

    def flows(self, dpid):
        return copy.deepcopy(self.flow_rows[dpid])

    def resources(self, kind, dpid):
        return copy.deepcopy(self.resource_rows[kind, dpid])

    def rows(self, kind, dpid):
        name = next(k for k, v in DPIDS.items() if v == dpid)
        return [{'port_no': 'LOCAL'}] + [{'port_no': p, 'name': f'{BRIDGES[name]}-eth{p}', 'config': 0, 'state': 4}
                                         for p in PORTS[name]]

    def _check(self, name, phase='before'):
        label = (name, phase)
        if self.fail_once == label:
            self.fail_once = None
            raise RuntimeError('injected failure ' + name + ' ' + phase)
        if label in self.fail_always:
            raise RuntimeError('persistent failure ' + name + ' ' + phase)

    def add_resource(self, kind, spec):
        self.calls.append('add_' + kind)
        self._check('add_' + kind)
        row = copy.deepcopy(spec)
        if kind == 'group':
            for b in row['buckets']:
                b['actions'] = action_signature(b['actions'])
        self.resource_rows[kind, spec['dpid']].append(row)
        self._check('add_' + kind, 'after')

    def delete_resource(self, kind, spec):
        self.calls.append('delete_' + kind)
        self._check('delete_' + kind)
        key = kind + '_id'
        self.resource_rows[kind, spec['dpid']] = [r for r in self.resource_rows[kind, spec['dpid']] if r[key] != spec[key]]

    def add_flow(self, flow):
        self.calls.append('add_flow')
        self._check('add_flow')
        self._store(flow)
        self._check('add_flow', 'after')

    def delete_flow(self, flow):
        self.calls.append('delete_flow')
        self._check('delete_flow')
        self.flow_rows[flow['dpid']] = [r for r in self.flow_rows[flow['dpid']] if flow_signature(r) != flow_signature(flow)]


class ContractTests(unittest.TestCase):
    def test_legacy_and_new_definitions(self):
        for value, kind in [(rate(), 'meter'), (group(), 'group'), (firewall(), None)]:
            resource, flows = compile_definition(parse_policy(value), 1)
            self.assertEqual(kind, resource['kind'] if resource else None)
            self.assertEqual(1, len(flows))

    def test_wrong_physical_scope(self):
        value = rate(); value['scope']['switches'] = ['102']
        with self.assertRaises(ValidationError): parse_policy(value)

    def test_resource_identity_is_server_owned(self):
        value = rate(); value['proposal']['meter_id'] = 100
        with self.assertRaises(ValidationError): parse_policy(value)

    def test_kind_mismatch(self):
        value = rate(); value['policy']['type'] = 'load_profile'
        with self.assertRaises(ValidationError): parse_policy(value)

    def test_maximum_flow_expansion(self):
        value = rate(); value['proposal']['match'].update(source_ports=list(range(1, 6)), destination_ports=list(range(1, 6)))
        with self.assertRaises(ValidationError): parse_policy(value)

    def test_switch_aggregate(self):
        value = rate(); value['proposal'] = {'target_type': 'switch', 'switch': 's1', 'rate_kbps': 10000}
        resource, flows = compile_definition(parse_policy(value), 1)
        self.assertEqual(10000, resource['spec']['bands'][0]['rate'])
        self.assertEqual({'eth_type': 2048}, flows[0]['match'])


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite+pysqlite:///:memory:', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.factory = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.ryu = FakeDiamond()
        self.now = datetime.now(timezone.utc)
        self.seq = 0

    def tearDown(self): self.engine.dispose()

    def request(self, kind, value=None, pid=None, rev=None, key=None):
        self.seq += 1
        return submit(kind, requester='test', key=key or f'key{self.seq}', policy_id=pid,
                      policy=parse_policy(value) if value else None, expected_revision=rev, session_factory=self.factory)

    def execute(self, op):
        return run_operation(op.operation_id, session_factory=self.factory, adapter=self.ryu, sleep=lambda _: None)

    def create(self, value=None):
        op = self.request('create', value or rate()); self.assertEqual('succeeded', self.execute(op)); return op

    def count(self, model):
        with self.factory() as db: return db.scalar(select(func.count()).select_from(model))

    def record(self, pid):
        with self.factory() as db: return db.get(PolicyRecord, pid)

    def resource(self, pid):
        with self.factory() as db:
            p = db.get(PolicyRecord, pid)
            return db.scalar(select(ResourceDeployment).where(ResourceDeployment.revision_id == p.desired_revision_id))

    def scan(self, seconds=0):
        return observe_resources(session_factory=self.factory, adapter=self.ryu, now=self.now + timedelta(seconds=seconds))

    def stage(self, seconds=0):
        return stage_resource_repair(session_factory=self.factory, now=self.now + timedelta(seconds=seconds))

    def test_stage_atomic_and_replay(self):
        op = self.request('create', rate(), key='same')
        self.assertEqual('pending', op.status); self.assertEqual([], self.ryu.calls)
        self.assertEqual(4, self.count(ScopeReservation)); self.assertEqual(1, self.count(ResourceDeployment))
        self.assertEqual(1, self.count(OutboxEvent)); self.assertEqual(1, self.count(FlowDeployment))
        again = self.request('create', rate(), key='same'); self.assertEqual(op.operation_id, again.operation_id)
        self.assertFalse(again.created)
        with self.assertRaises(SubmissionError): self.request('create', rate(kbps=7000), key='same')

    def test_rate_full_lifecycle_same_match_update(self):
        op = self.create(); pid = op.policy_id; first = self.resource(pid)
        self.assertEqual(EPOCH, first.epoch); self.assertEqual('installed', first.deployment_status)
        self.assertEqual(['add_meter', 'add_flow'], self.ryu.calls)
        update = self.request('update', rate(kbps=7000), pid, 1)
        self.assertEqual('succeeded', self.execute(update))
        second = self.resource(pid)
        self.assertNotEqual(first.resource_id, second.resource_id)
        self.assertEqual(7000, second.resource_spec['bands'][0]['rate'])
        self.assertEqual(['delete_flow', 'delete_meter', 'add_meter', 'add_flow'], self.ryu.calls[-4:])
        self.assertEqual(2, self.record(pid).revision)
        self.assertEqual('succeeded', self.execute(self.request('disable', pid=pid)))
        self.assertEqual('absent', self.resource(pid).deployment_status)
        self.assertEqual('succeeded', self.execute(self.request('enable', pid=pid)))
        self.assertEqual(second.resource_id, self.resource(pid).resource_id)
        self.assertEqual('succeeded', self.execute(self.request('delete', pid=pid)))
        self.assertEqual('deleted', self.record(pid).desired_state); self.assertEqual([], self.ryu.resource_rows['meter', 101])
        self.assertEqual(0, self.count(ScopeReservation))

    def test_group_full_lifecycle(self):
        op = self.create(group()); self.assertEqual('group', self.resource(op.policy_id).kind)
        self.assertEqual('succeeded', self.execute(self.request('delete', pid=op.policy_id)))
        self.assertEqual(['add_group', 'add_flow', 'delete_flow', 'delete_group'], self.ryu.calls)

    def test_two_nonoverlapping_meters_keep_separate_ids(self):
        a = self.create(); b = self.create(rate('h2', 'h3'))
        self.assertNotEqual(self.resource(a.policy_id).resource_id, self.resource(b.policy_id).resource_id)
        self.assertEqual('succeeded', self.execute(self.request('delete', pid=a.policy_id)))
        self.assertEqual(1, len(self.ryu.resource_rows['meter', 101]))
        self.assertEqual(self.resource(b.policy_id).resource_id, self.ryu.resource_rows['meter', 101][0]['meter_id'])

    def test_distinct_meter_group_and_firewall_coexist(self):
        a = self.create(); b = self.create(group()); c = self.create(firewall(src='10.6.0.2', dst='10.6.0.1'))
        for op in (c, a, b): self.assertEqual('succeeded', self.execute(self.request('delete', pid=op.policy_id)))
        self.assertEqual(0, self.count(ScopeReservation))

    def test_overlap_across_capability_refused(self):
        self.create()
        with self.assertRaises(SubmissionError): self.request('create', group('h1', 'h4'))
        with self.assertRaises(SubmissionError): self.request('create', firewall(dpid='102'))
        self.assertEqual(1, self.count(PolicyRecord))

    def test_pending_whole_diamond_reserved(self):
        self.request('create', rate())
        with self.assertRaises(SubmissionError): self.request('create', group())
        self.assertEqual(1, self.count(PolicyRecord))

    def test_physical_dpid_alias_reservation(self):
        self.request('create', firewall(network='first', dpid='1'))
        with self.assertRaises(SubmissionError): self.request('create', firewall(network='second', dpid='1'))

    def test_update_disabled_has_no_network_write(self):
        op = self.create(); pid = op.policy_id
        self.execute(self.request('disable', pid=pid)); before = list(self.ryu.calls)
        self.assertEqual('succeeded', self.execute(self.request('update', rate(kbps=9000), pid, 1)))
        self.assertEqual(before, self.ryu.calls); self.assertEqual('absent', self.resource(pid).deployment_status)
        self.assertEqual('succeeded', self.execute(self.request('enable', pid=pid)))
        self.assertEqual(9000, self.resource(pid).resource_spec['bands'][0]['rate'])

    def test_failed_create_after_resource_write_compensates(self):
        op = self.request('create', rate()); self.ryu.fail_once = ('add_meter', 'after')
        self.assertEqual('failed', self.execute(op)); self.assertEqual([], self.ryu.resource_rows['meter', 101])
        self.assertEqual(0, self.count(ScopeReservation))

    def test_failed_update_restores_old_bundle(self):
        a = self.create(); old = self.resource(a.policy_id); self.ryu.fail_once = ('add_flow', 'after')
        op = self.request('update', rate(kbps=9000), a.policy_id, 1)
        self.assertEqual('failed', self.execute(op)); self.assertEqual(old.resource_id, self.resource(a.policy_id).resource_id)
        self.assertEqual(1, self.record(a.policy_id).revision)
        self.assertEqual(1, len(self.ryu.resource_rows['meter', 101]))
        self.assertEqual(old.resource_id, self.ryu.resource_rows['meter', 101][0]['meter_id'])

    def test_ambiguous_cleanup_holds_reservations_and_recovery(self):
        op = self.request('create', group()); self.ryu.fail_once = ('add_flow', 'before')
        self.ryu.fail_always.add(('delete_group', 'before'))
        self.assertEqual('unresolved', self.execute(op)); self.assertEqual(4, self.count(ScopeReservation))
        with self.assertRaises(OperationBusy): self.execute(op)
        with self.assertRaises(OperationBusy): recover(op.operation_id, session_factory=self.factory, adapter=self.ryu)
        with self.assertRaises(OperationBusy): recover(op.operation_id, confirm_worker_stopped=True, session_factory=self.factory, adapter=self.ryu, sleep=lambda _: None)
        self.ryu.resource_rows['group', 101] = []  # simulate separately verified operator cleanup
        self.assertEqual('failed', recover(op.operation_id, confirm_worker_stopped=True, session_factory=self.factory, adapter=self.ryu, sleep=lambda _: None))
        self.assertEqual(0, self.count(ScopeReservation))

    def test_foreign_flow_rejected_before_mutation(self):
        op = self.request('create', rate())
        _, flows = compile_definition(parse_policy(rate()), 123, 123)
        self.ryu._store(flows[0]); self.assertEqual('failed', self.execute(op)); self.assertEqual([], self.ryu.calls)

    def test_foreign_meter_rejected_before_mutation(self):
        op = self.request('create', rate())
        self.ryu.resource_rows['meter', 101].append({'meter_id': 100, 'flags': ['KBPS', 'STATS'], 'bands': [{'type': 'DROP', 'rate': 1}]})
        self.assertEqual('failed', self.execute(op)); self.assertEqual([], self.ryu.calls)

    def test_missing_meter_confirm_and_heal_via_outbox(self):
        a = self.create(); self.ryu.resource_rows['meter', 101] = []; before = len(self.ryu.calls)
        self.assertEqual('resource_missing', self.scan()[0]['state']); self.assertIsNone(self.stage())
        self.scan(1); staged = self.stage(1); self.assertIsNotNone(staged)
        self.assertEqual(2, self.count(OutboxEvent)); self.assertEqual(4, self.count(ScopeReservation))
        self.assertEqual('succeeded', run_operation(staged['operation_id'], session_factory=self.factory, adapter=self.ryu, sleep=lambda _: None))
        self.assertEqual(['add_meter'], self.ryu.calls[before:]); self.assertEqual(1, self.record(a.policy_id).revision)
        self.assertEqual('healthy', self.scan(2)[0]['state']); self.assertIsNone(self.stage(2))

    def test_missing_group_and_flow_heal_in_dependency_order(self):
        a = self.create(group()); self.ryu.resource_rows['group', 101] = []
        cookie = self.record(a.policy_id).cookie; self.ryu.flow_rows[101] = [r for r in self.ryu.flow_rows[101] if r['cookie'] != cookie]
        before = len(self.ryu.calls); self.scan(); self.scan(1); staged = self.stage(1)
        self.assertEqual('succeeded', run_operation(staged['operation_id'], session_factory=self.factory, adapter=self.ryu, sleep=lambda _: None))
        self.assertEqual(['add_group', 'add_flow'], self.ryu.calls[before:])

    def test_modified_resource_never_healed(self):
        self.create(); self.ryu.resource_rows['meter', 101][0]['bands'][0]['rate'] = 123
        self.assertEqual('resource_unknown', self.scan()[0]['state']); self.scan(1); self.assertIsNone(self.stage(1))

    def test_stale_epoch_never_auto_healed(self):
        self.create(); self.ryu = FakeDiamond(EPOCH + 1)
        self.assertEqual('resource_unknown', self.scan()[0]['state']); self.scan(1); self.assertIsNone(self.stage(1))

    def test_disabled_explicit_enable_on_clean_new_epoch(self):
        a = self.create(); self.execute(self.request('disable', pid=a.policy_id)); self.ryu = FakeDiamond(EPOCH + 1)
        self.assertEqual('succeeded', self.execute(self.request('enable', pid=a.policy_id)))
        self.assertEqual(EPOCH + 1, self.resource(a.policy_id).epoch)

    def test_unknown_breaks_consecutive_missing_evidence(self):
        self.create(); self.ryu.resource_rows['meter', 101] = []; self.scan(); self.ryu.connected = set(); self.scan(1)
        self.ryu.connected = set(DPIDS.values()); self.scan(2); self.assertIsNone(self.stage(2))
        self.scan(3); self.assertIsNotNone(self.stage(3))

    def test_stale_evidence_is_not_healed(self):
        self.create(); self.ryu.resource_rows['meter', 101] = []; self.scan(); self.scan(1)
        self.assertIsNone(self.stage(100))

    def test_expired_worker_quarantined(self):
        op = self.request('create', rate())
        with self.factory.begin() as db:
            row = db.get(PolicyOperation, op.operation_id); row.status = 'running'; row.runner_token = 'dead'
            row.lease_until = self.now - timedelta(seconds=1)
        self.assertEqual(1, quarantine_expired(session_factory=self.factory, now=self.now))
        self.assertEqual(4, self.count(ScopeReservation)); self.assertEqual([], self.ryu.calls)
        with self.assertRaises(OperationBusy): self.execute(op)

    def test_terminal_operation_replay_no_write(self):
        a = self.create(); before = self.ryu.calls[:]
        self.assertEqual('succeeded', self.execute(a)); self.assertEqual(before, self.ryu.calls)

    def test_failed_group_delete_compensates(self):
        a = self.create(group()); self.ryu.fail_once = ('delete_group', 'before')
        self.assertEqual('failed', self.execute(self.request('delete', pid=a.policy_id)))
        self.assertEqual('enabled', self.record(a.policy_id).desired_state)
        self.assertEqual('installed', self.resource(a.policy_id).deployment_status)


if __name__ == '__main__':
    unittest.main()
