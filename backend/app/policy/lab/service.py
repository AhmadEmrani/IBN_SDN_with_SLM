"""Manual, isolated Stage 6 execution. No DB/Airflow/SLM entrypoints.

One experiment at a time. Every plan is bound to the current topology epoch.
Refuse unknown/foreign state; no broad flow clears or blind deletion.
"""
from dataclasses import dataclass
from time import sleep
from app.capabilities.lab_topology import DPIDS, PORTS, BRIDGES, BASE_PREFIX, BASE_PRIORITY, baseline
from app.capabilities.lab_plan import new_plan
from app.infrastructure.ryu.lab_adapter import flow_signature, resource_signature


class LabError(RuntimeError):
    pass


@dataclass
class Snapshot:
    epoch: int
    flows: dict
    resources: dict


class LabService:
    def __init__(self, adapter, *, pause=sleep, attempts=12):
        self.adapter = adapter
        self.pause = pause
        self.attempts = attempts

    def _snapshot(self, *, check_ports=True):
        if self.adapter.switches() != set(DPIDS.values()):
            raise LabError('only the four isolated diamond DPIDs may be connected')
        flows, resources, epochs = {}, {}, set()
        for name, dpid in DPIDS.items():
            flows[dpid] = self.adapter.flows(dpid)
            for f in flows[dpid]:
                if int(f['table_id']) == 0 and int(f['priority']) == BASE_PRIORITY and f['match'] == {}:
                    epoch = int(f['cookie'])
                    if epoch >> 48 != BASE_PREFIX:
                        raise LabError('foreign baseline cookie')
                    epochs.add(epoch)
            resources[dpid] = {k: self.adapter.resources(k, dpid) for k in ('meter', 'group')}
            if check_ports:
                self._check_ports(name, self.adapter.rows('portdesc', dpid))
        if len(epochs) != 1:
            raise LabError('missing or inconsistent lab epoch')
        snap = Snapshot(epochs.pop(), flows, resources)
        self._check_baseline(snap)
        return snap

    @staticmethod
    def _check_ports(name, rows):
        observed = {}
        for r in rows:
            if r['port_no'] == 'LOCAL':
                continue
            p = int(r['port_no'])
            if p == 4294967294:  # OFPP_LOCAL
                continue
            if p in observed:
                raise LabError('duplicate observed port')
            observed[p] = r
        if set(observed) != set(PORTS[name]):
            raise LabError(f'wrong port inventory on {name}')
        for p, r in observed.items():
            if r['name'] != f'{BRIDGES[name]}-eth{p}' or int(r['config']) & 0x65 or int(r['state']) & 3:
                raise LabError(f'port down/blocked or miswired: {name}:{p}')

    @staticmethod
    def _check_baseline(snap):
        for rule in baseline(snap.epoch):
            wanted = flow_signature(rule)
            if sum(flow_signature(f) == wanted for f in snap.flows[rule['dpid']]) != 1:
                raise LabError(f'baseline missing/modified on DPID {rule["dpid"]}')

    @staticmethod
    def _is_controller_miss(f):
        # Lower than the mandatory table-0 catch-all; cannot steer lab packets.
        return (int(f['cookie']) == 0 and int(f['table_id']) == 0 and
                int(f['priority']) == 0 and f['match'] == {})

    def _classify(self, snap, plan=None):
        if plan is not None and snap.epoch != plan.epoch:
            raise LabError('stale plan: topology was restarted')
        resource, flows = plan.compile() if plan is not None else (None, [])
        owned = []
        expected = baseline(snap.epoch)
        for dpid, rows in snap.flows.items():
            for row in rows:
                sig = flow_signature(row)
                if self._is_controller_miss(row) or any(r['dpid'] == dpid and flow_signature(r) == sig for r in expected):
                    continue
                candidates = [r for r in flows if r['dpid'] == dpid and flow_signature(r) == sig]
                if len(candidates) != 1 or candidates[0] in owned:
                    raise LabError(f'foreign or modified flow on DPID {dpid}; refusing mutation')
                owned.append(candidates[0])
        found = False
        for dpid, kinds in snap.resources.items():
            for kind, rows in kinds.items():
                for row in rows:
                    if (plan is None or kind != plan.kind or dpid != resource['dpid'] or found or
                            resource_signature(kind, row) != resource_signature(kind, resource)):
                        raise LabError(f'foreign or modified {kind} on DPID {dpid}; refusing mutation')
                    found = True
        return found, owned

    def plan(self, request):
        snap = self._snapshot()
        self._classify(snap)  # clean lab only
        return new_plan(request, snap.epoch)

    def _state(self, plan, *, check_ports=True):
        return self._classify(self._snapshot(check_ports=check_ports), plan)

    def _wait(self, plan, predicate, *, check_ports=True):
        last = None
        consecutive = 0
        for _ in range(self.attempts):
            try:
                state = self._state(plan, check_ports=check_ports)
                if predicate(*state):
                    consecutive += 1
                    if consecutive >= 2:
                        return state
                else:
                    consecutive = 0
                last = 'expected state not observed'
            except Exception as exc:
                consecutive = 0
                last = str(exc)
            self.pause(0.35)
        raise LabError(f'verification timeout: {last}')

    def status(self, plan):
        resource, expected = plan.compile()
        found, flows = self._state(plan, check_ports=False)
        state = 'installed' if found and len(flows) == len(expected) else 'absent' if not found and not flows else 'partial'
        result = {'state': state, 'kind': plan.kind, 'dpid': resource['dpid'],
                  'resource_id': plan.resource_id, 'observed_flows': len(flows), 'expected_flows': len(expected)}
        if found:
            try:
                rows = self.adapter.rows(plan.kind, resource['dpid'])
                result['counters'] = next((r for r in rows if int(r[f'{plan.kind}_id']) == plan.resource_id), None)
            except Exception as exc:
                result['counters'] = None
                result['counter_error'] = str(exc)
        return result

    def apply(self, plan):
        found, owned = self._state(plan)
        resource, flows = plan.compile()
        if found and len(owned) == len(flows):
            return self._require_state(plan, 'installed')  # idempotent readback
        if found or owned:
            raise LabError('partial previous installation; use remove/recover first')
        try:
            self.adapter.add_resource(plan.kind, resource)
            self._wait(plan, lambda r, f: r and not f)
            for flow in flows:
                self.adapter.add_flow(flow)
            self._wait(plan, lambda r, f: r and len(f) == len(flows))
        except Exception as exc:
            try:
                self._cleanup(plan, allow_orphan=True)
            except Exception as cleanup:
                raise LabError(f'apply failed; cleanup UNRESOLVED: {exc}; {cleanup}') from exc
            raise LabError(f'apply failed; compensation verified absent: {exc}') from exc
        return self._require_state(plan, 'installed')

    def _require_state(self, plan, expected):
        result = self.status(plan)
        if result['state'] != expected:
            raise LabError(f'final observation not {expected}: {result["state"]}')
        return result

    def _cleanup(self, plan, *, allow_orphan):
        resource, _ = plan.compile()
        found, owned = self._state(plan, check_ports=False)
        if found and not owned and not allow_orphan:
            raise LabError('orphan resource; inspect and explicitly confirm recovery')
        for flow in owned:
            self.adapter.delete_flow(flow)
        self._wait(plan, lambda r, f: not f, check_ports=False)
        found, _ = self._state(plan, check_ports=False)
        if found:
            self.adapter.delete_resource(plan.kind, resource)
        self._wait(plan, lambda r, f: not r and not f, check_ports=False)

    def remove(self, plan, *, allow_orphan=False):
        self._cleanup(plan, allow_orphan=allow_orphan)
        return self._require_state(plan, 'absent')
