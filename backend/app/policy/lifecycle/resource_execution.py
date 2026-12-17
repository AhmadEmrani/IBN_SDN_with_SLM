"""Observed convergence for Diamond policies. No ORM, Airflow or HTTP routes.

Every write is restricted to a persisted, typed revision. No broad deletes,
foreign slot replacement, or automatic repair of modified resources.
"""
from dataclasses import dataclass
from time import sleep
from app.capabilities.lab_topology import baseline
from app.infrastructure.ryu.lab_adapter import flow_signature, resource_signature
from app.policy.lab.service import LabService
from app.policy.lifecycle.deployment_service import DeploymentResult


class UnsafeState(RuntimeError):
    pass


EMPTY = {'flows': [], 'resources': []}


def _flow_key(flow):
    return (int(flow['dpid']), flow_signature(flow))


def _resource_key(resource):
    return (resource['kind'], int(resource['spec']['dpid']), resource_signature(resource['kind'], resource['spec']))


@dataclass
class Reading:
    epoch: int
    flows: list
    resources: list

    def contains_flow(self, flow):
        return _flow_key(flow) in [_flow_key(f) for f in self.flows]

    def contains_resource(self, resource):
        return _resource_key(resource) in [_resource_key(r) for r in self.resources]

    def complete(self, bundle):
        return all(self.contains_flow(f) for f in bundle['flows']) and all(self.contains_resource(r) for r in bundle['resources'])

    def absent(self, bundle):
        return not any(self.contains_flow(f) for f in bundle['flows']) and not any(self.contains_resource(r) for r in bundle['resources'])


class DiamondExecution:
    def __init__(self, adapter, *, pause=sleep, attempts=5):
        self.adapter = adapter
        self.pause = pause
        self.attempts = attempts
        self.epoch = None

    def read(self, *, old, new, neighbors, require_neighbors=True):
        snap = LabService(self.adapter)._snapshot()
        if self.epoch is not None and snap.epoch != self.epoch:
            raise UnsafeState('topology epoch changed during operation')
        self.epoch = snap.epoch
        allowed_flows = baseline(snap.epoch) + old['flows'] + new['flows'] + neighbors['flows']
        allowed_resources = old['resources'] + new['resources'] + neighbors['resources']
        for resource in allowed_resources:
            if resource['epoch'] is not None and resource['epoch'] != snap.epoch:
                raise UnsafeState('persisted revision belongs to a different topology epoch')
        actual_flows, actual_resources = [], []
        for dpid, rows in snap.flows.items():
            for row in rows:
                if LabService._is_controller_miss(row):
                    continue
                actual = {**row, 'dpid': dpid}
                if not any(_flow_key(actual) == _flow_key(f) for f in allowed_flows):
                    raise UnsafeState(f'foreign or modified flow on {dpid}')
                if any(_flow_key(actual) == _flow_key(f) for f in actual_flows):
                    raise UnsafeState('duplicate flow observation')
                actual_flows.append(actual)
        for dpid, kinds in snap.resources.items():
            for kind, rows in kinds.items():
                for row in rows:
                    actual = {'kind': kind, 'spec': {**row, 'dpid': dpid}}
                    if not any(_resource_key(actual) == _resource_key(r) for r in allowed_resources):
                        raise UnsafeState(f'foreign or modified {kind} on {dpid}')
                    if any(_resource_key(actual) == _resource_key(r) for r in actual_resources):
                        raise UnsafeState('duplicate resource observation')
                    actual_resources.append(actual)
        reading = Reading(snap.epoch, actual_flows, actual_resources)
        if require_neighbors and not reading.complete(neighbors):
            raise UnsafeState('another committed Diamond policy is missing')
        return reading

    def wait(self, predicate, **kwargs):
        streak = 0
        for attempt in range(self.attempts):
            reading = self.read(**kwargs)
            if predicate(reading):
                streak += 1
                if streak == 2:
                    return reading
            else:
                streak = 0
            if attempt + 1 < self.attempts:
                self.pause(0.25)
        raise UnsafeState('required state not confirmed twice')

    def change(self, *, old, new, neighbors, bind_epoch, on_verifying, repair=False):
        if not old['flows'] and not new['flows']:
            return DeploymentResult('succeeded')
        args = dict(old=old, new=new, neighbors=neighbors, require_neighbors=not repair)
        changed = False
        preflight_complete = False
        def slot(flow):
            sig = _flow_key(flow)
            return (sig[0], *sig[1][1:4])
        if any(slot(a) == slot(b) for a in new['flows'] + old['flows'] for b in neighbors['flows']):
            return DeploymentResult('unresolved' if old['flows'] else 'failed',
                                    'RESOURCE_SLOT_CONFLICT', 'Persisted neighbor occupies a candidate slot', False)
        if any((r['kind'], r['spec']['dpid'], r['spec'][r['kind'] + '_id']) ==
               (n['kind'], n['spec']['dpid'], n['spec'][n['kind'] + '_id'])
               for r in old['resources'] + new['resources'] for n in neighbors['resources']):
            return DeploymentResult('unresolved' if old['flows'] else 'failed',
                                    'RESOURCE_ID_CONFLICT', 'Persisted neighbor owns resource ID', False)
        def mark():
            nonlocal changed
            # Refresh/check the worker token before a mutation. An expired worker
            # cannot be auto-replayed. Operators must quiesce it before recovery.
            on_verifying()
            changed = True
        def add(bundle):
            if not bundle['flows'] and not bundle['resources']:
                return
            reading = self.read(**args)
            for resource in bundle['resources']:
                if not reading.contains_resource(resource):
                    mark()
                    self.adapter.add_resource(resource['kind'], resource['spec'])
            self.wait(lambda r: all(r.contains_resource(x) for x in bundle['resources']), **args)
            reading = self.read(**args)
            for flow in bundle['flows']:
                if not reading.contains_flow(flow):
                    mark()
                    self.adapter.add_flow(flow)
            self.wait(lambda r: r.complete(bundle), **args)
        def remove(bundle):
            if not bundle['flows'] and not bundle['resources']:
                return
            reading = self.read(**args)
            for flow in bundle['flows']:
                if reading.contains_flow(flow):
                    mark()
                    self.adapter.delete_flow(flow)
            self.wait(lambda r: not any(r.contains_flow(f) for f in bundle['flows']), **args)
            reading = self.read(**args)
            for resource in bundle['resources']:
                if reading.contains_resource(resource):
                    mark()
                    self.adapter.delete_resource(resource['kind'], resource['spec'])
            self.wait(lambda r: r.absent(bundle), **args)
        try:
            if repair:
                # Only additive repair of the same revision. A modified or
                # unexpected entry is refused by read(), never overwritten.
                reading = self.wait(lambda _: True, **args)
                if any(r['epoch'] is None for r in new['resources']):
                    raise UnsafeState('repair requires a committed topology epoch')
                bind_epoch(reading.epoch)
                add(new)
            else:
                reading = self.wait(lambda r: r.complete(old) and r.absent(new), **args)
                if any(r['epoch'] is None for r in old['resources']):
                    raise UnsafeState('active revision has no epoch')
                bind_epoch(reading.epoch)
                preflight_complete = True
                # Old-first prevents OF ADD from replacing an occupied slot,
                # including an update with identical match and different cookie.
                # This is not atomic; a temporary enforcement gap is possible.
                remove(old)
                add(new)
                self.wait(lambda r: r.absent(old) and r.complete(new), **args)
            return DeploymentResult('succeeded', attempted_network_change=changed)
        except Exception as exc:
            detail = str(exc)[:1000]
            if not changed:
                return DeploymentResult('unresolved' if (old['flows'] and not repair) else 'failed',
                                        'RESOURCE_PREFLIGHT_REFUSED', detail, False)
            if repair or not preflight_complete:
                return DeploymentResult('unresolved', 'RESOURCE_REPAIR_UNCERTAIN', detail, False, True)
            try:
                if hasattr(self.adapter,"rollback_validated"):
                    self.adapter.rollback_validated()
                else:
                    remove(new)
                    add(old)
                self.wait(lambda r: r.absent(new) and r.complete(old), **args)
                return DeploymentResult('failed', 'RESOURCE_COMPENSATED', detail, True, True)
            except Exception as cleanup:
                return DeploymentResult('unresolved', 'RESOURCE_COMPENSATION_UNVERIFIED',
                                        f'{detail}; rollback: {cleanup}'[:1200], False, True)
