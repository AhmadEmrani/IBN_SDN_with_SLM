from digital_twin.canonical import digest
from digital_twin.replay import norm_flow
from digital_twin.validation.contracts import Firewall, Rate, RATE_TOLERANCE
from digital_twin.validation.evaluators import (
    failed,
    logical_traffic,
    passed,
    representative,
    safe,
    traffic_overlap,
    unknown,
)
from digital_twin.validation.policy_binding import policy_scope, stream_within
from digital_twin.validation.transition import removal

STRUCTURAL = {'resource_integrity', 'required_path', 'forbidden_path'}
MEASURED = {'minimum_throughput', 'maximum_throughput', 'link_utilization'}


def explicit_conflict(planner, row):
    req = planner.req
    if row['target_status'] != 'current' or req.binding.operation_type in ('disable', 'delete'):
        return None
    spec = row['definition']['spec']
    if spec['type'] not in ('reachability', 'required_path', 'minimum_throughput'):
        return None
    try:
        scope = policy_scope(req, planner.top)
        traffic = logical_traffic(spec['traffic'], planner.top)
        if not scope or not traffic_overlap(scope, traffic):
            return None
        exp = req.expected
        if isinstance(exp, Firewall) and (
            spec['type'] == 'required_path' or spec.get('expected') == 'reachable'
        ):
            return 'deny_conflicts_with_required_delivery'
        if spec['type'] == 'minimum_throughput':
            tests = representative(
                traffic, traffic.protocol + '_rate', spec['offered_mbps'], spec['duration_seconds']
            )
            if isinstance(exp, Firewall) and any(stream_within(scope, w.streams[0]) for w in tests):
                return 'deny_conflicts_with_positive_minimum_for_matching_workload'
            if (
                isinstance(exp, Rate)
                and exp.workload in tests
                and spec['threshold_mbps'] > exp.rate_kbps / 1000 * (1 + RATE_TOLERANCE)
            ):
                return 'same_workload_minimum_exceeds_cap_with_tolerance'
    except (ValueError, TypeError, KeyError):
        return None
    return None


def firewall_attribution(planner):
    req = planner.req
    installed = {
        (c.dpid, digest(norm_flow(c.spec)))
        for c in req.changes
        if c.operation == 'add' and c.resource == 'flow' and not c.spec.get('actions')
    }
    repair = req.binding.operation_type in ('repair', 'reconcile')
    traces = planner.after.analyze(req.expected.traffic)
    for trace in traces:
        if trace['status'] == 'unknown':
            return unknown('deny_path_indeterminate')
        if trace['status'] == 'delivered':
            return failed('denied_traffic_delivered')
        if repair and any(
            n[0] == 'drop' and str(n[1]) in req.definition['scope']['switches'] for n in trace['path']
        ):
            continue
        if not any(n[0] == 'drop' and (n[1], n[3]) in installed for n in trace['path']):
            return unknown('drop_not_attributable_to_candidate', reason_detail=trace['reason'])
    return passed('candidate_drop_verified')


def plan_checks(planner, constraints):
    removal_op = planner.req.binding.operation_type in ('delete', 'disable')
    policy = removal(planner) if removal_op else planner.policy()
    policy.metadata['workload_keys'] = sorted(planner.budget.used)
    result = [policy]
    # Allocate mandatory work before advisory work.
    for row in sorted(constraints, key=lambda r: r['definition']['severity'] != 'error'):
        planner.budget.used.clear()
        check = planner.constraint(row)
        check.metadata['workload_keys'] = (
            sorted(planner.budget.used) if 'planning_error' not in check.metadata else []
        )
        result.append(check)
    return result


def metadata(c):
    return {k: v for k, v in c.metadata.items() if not callable(v)}


def screen(planner, planned, constraints, settings):
    session = planner.after.session
    specs = {r['id']: r for r in constraints}
    conflicts = {}
    if settings.conflicts:
        for cid, row in specs.items():
            reason = explicit_conflict(planner, row)
            if reason:
                conflicts[cid] = reason
    decisive = any(specs[cid]['definition']['severity'] == 'error' for cid in conflicts)
    rows = []
    for c in planned:
        meta = c.metadata
        session.dependencies.clear()
        kind = 'STRUCTURAL' if c.kind in STRUCTURAL else 'MEASUREMENT' if c.kind in MEASURED else 'HYBRID'
        meta['evidence_type'] = kind
        if c.id in conflicts:
            before = safe(c.evaluate, planner.base, None)
            after = failed(conflicts[c.id])
            meta['method'] = 'explicit'
        elif decisive:
            before = after = unknown('stopped_on_explicit_conflict')
            meta['method'] = 'skipped'
        else:
            before = (
                safe(c.evaluate, planner.base, None)
                if 'baseline_fn' not in meta
                else unknown('baseline_measurement_required')
            )
            after = safe(c.evaluate, planner.after, None)
            if (
                c.id == 'policy'
                and isinstance(planner.req.expected, Firewall)
                and planner.req.binding.operation_type not in ('delete', 'disable')
                and after['status'] == 'PASS'
            ):
                after = safe(firewall_attribution, planner)
                if after['status'] == 'PASS' and (
                    before['status'] == 'UNKNOWN'
                    or any(c['status'] != 'PASS' for c in before.get('evidence', {}).get('checks', [])[1:])
                ):
                    after = unknown('target_or_control_baseline_indeterminate')
            meta['method'] = 'graph' if kind != 'MEASUREMENT' else 'workload'
            if c.id != 'policy':
                spec = specs[c.id]['definition']['spec']
                for field in ('target', 'link', 'switch'):
                    if field in spec:
                        session.dependencies.add(f'{field}:{spec[field]}')
                if c.kind == 'resource_integrity':
                    session.dependencies.add(
                        'resources:' + digest([planner.base.state, planner.after.state])
                    )
            session.dependencies.update('workload:' + k for k in meta['workload_keys'])
        session.dependencies.add('inventory:' + planner.base.topology)
        if c.id != 'policy':
            session.dependencies.add('constraint:' + c.id)
        deps = sorted(session.dependencies)
        meta.update(
            dependency_scope='whole_snapshot'
            if len(deps) > 128
            or kind == 'MEASUREMENT'
            or meta['method'] == 'skipped'
            or after['status'] == 'UNKNOWN'
            else 'listed',
            dependency_hash=digest(deps),
            dependencies=deps[:128],
            dependency_count=len(deps),
            structural_status=after['status'],
            structural_reason=after['reason'],
        )
        if kind != 'STRUCTURAL':
            before = unknown('baseline_not_measured', structural=before)
            if after['status'] == 'PASS':
                after = {
                    'status': 'PENDING',
                    'reason': 'measurement_required',
                    'evidence': {'structural': after},
                }
        rows.append(
            dict(
                id=c.id,
                kind=c.kind,
                severity=c.severity,
                metadata=metadata(c),
                baseline=before,
                hypothetical=after,
                decision=after,
            )
        )
    return rows, decisive


def required(rows, status):
    return any(x['severity'] == 'error' and x['decision']['status'] == status for x in rows)


def dependency_index(result):
    by_check = {}
    by_resource = {}
    conservative = []
    for row in result.get('checks', []):
        cid = row['id']
        meta = row.get('metadata', {})
        by_check[cid] = meta.get('dependencies', [])
        if meta.get('dependency_scope') != 'listed':
            conservative.append(cid)
        for key in by_check[cid]:
            by_resource.setdefault(key, []).append(cid)
    return dict(by_check=by_check, by_resource=by_resource, whole_snapshot=conservative)
