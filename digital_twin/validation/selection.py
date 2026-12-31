from time import perf_counter

from digital_twin.canonical import digest
from digital_twin.collector import now
from digital_twin.experiment_contract import ExperimentRequest
from digital_twin.validation.evaluators import Planner, Evidence, safe, passed, unknown
from digital_twin.validation.evidence import combine_samples, current, reusable_until
from digital_twin.validation.forwarding_graph import GraphSession
from digital_twin.validation.screening import plan_checks, screen, required


def runtime_integrity(exp, body, base, final, req, context, workloads):
    import re

    r = exp.get('result') or {}
    if exp.get('status') != 'completed' or r.get('status') != 'completed':
        return unknown('replica_inconclusive', error=r.get('error'))
    if r.get('structural_fidelity') is not True or r.get('configuration_fidelity') is not True:
        return unknown('replica_fidelity_not_verified')
    if (
        r.get('snapshot_hash') != context['snapshot_hash']
        or r.get('baseline_hash') != digest(base)
        or r.get('hypothetical_hash') != digest(final)
    ):
        return unknown('replica_hash_mismatch')
    if (
        type(r.get('verified_steps')) is not int
        or r['verified_steps'] != len(req.changes)
        or r.get('change_count') != len(req.changes)
    ):
        return unknown('incomplete_change_readback')
    ns = r.get('replica_namespace')
    if (
        not isinstance(ns, str)
        or not re.fullmatch(r'net:\[\d+\]', ns)
        or ns == body['inventory']['namespace']
    ):
        return unknown('replica_namespace_unverified')
    if exp.get('request', {}).get('workloads') != [w.model_dump(mode='json') for w in workloads.values()]:
        return unknown('workload_binding_mismatch')
    return passed(
        'exact_replica_state_and_changes_verified', verified_steps=r['verified_steps'], replica_namespace=ns
    )


def evaluate(planned, rows, planner, samples, found):
    before = Evidence(samples['measurements_before'], planner.budget.workloads)
    after = Evidence(samples['measurements_after'], planner.budget.workloads)
    for check, row in zip(planned, rows):
        if row['decision']['status'] != 'PENDING':
            continue
        keys = check.metadata['workload_keys']
        if not keys:
            row['decision'] = unknown('no_measurable_workload')
            continue
        origin = found.get(keys[0])
        row['metadata'].update(
            method='reuse' if origin else 'emulation', source_report=origin[0] if origin else None
        )
        baseline = check.metadata.get('baseline_fn', check.evaluate)
        compare = check.metadata.get('compare_fn')
        a = safe(baseline, planner.base, before)
        b = safe(check.evaluate, planner.after, after)
        row.update(baseline=a, hypothetical=b, decision=safe(compare, a, b) if compare else b)
    return rows


def select_checks(svc, req, body, top, base, final, profile, context, rid, selection):
    settings = svc.settings
    start = perf_counter()
    namespace = (
        req.network_id,
        context['network_epoch'],
        digest(body['portdesc']),
        context['validator_version'],
        context['binding_source'],
    )
    graph = GraphSession(svc.graph if settings.incremental else None, rid, namespace)
    planner = Planner(base, final, body['inventory'], top, req, graph)
    planned = plan_checks(planner, profile['constraints'])
    rows, conflict = screen(planner, planned, profile['constraints'], settings)
    workloads = planner.budget.workloads
    context['workloads'] = [w.model_dump(mode='json') for w in workloads.values()]
    context['workload_profile_hash'] = digest(context['workloads'])
    selection.update(
        graph=graph.summary(),
        screen_ms=round((perf_counter() - start) * 1000, 3),
        planned=list(workloads),
        measured=[],
        reused={},
        replica_runs=0,
    )
    system = passed('validated_structural_context')
    bad = required(rows, 'FAIL') or required(rows, 'UNKNOWN')
    selection['pending_checks'] = [r['id'] for r in rows if r['decision']['status'] == 'PENDING']
    if settings.selective and bad:
        selection['route'] = 'explicit_conflict' if conflict else 'graph_stop'
        for row in rows:
            if row['decision']['status'] == 'PENDING':
                row['decision'] = row['hypothetical'] = unknown(
                    'skipped_after_mandatory_stop', structural=row['decision']['evidence']['structural']
                )
                row['metadata']['method'] = 'skipped'
        selection['pending_checks'] = []
        return rows, system, None, None
    if selection['pending_checks'] and any(
        not link['reconstruction_supported'] for link in body['inventory']['links']
    ):
        selection['route'] = 'unsupported_replica'
        for row in rows:
            if row['decision']['status'] == 'PENDING':
                row['decision'] = row['hypothetical'] = unknown('unsupported_link_tc_profile')
        selection['pending_checks'] = []
        return rows, unknown('unsupported_link_tc_profile'), None, None
    if not bad and settings.defer_preview and context['purpose'] == 'preview' and required(rows, 'PENDING'):
        selection['route'] = 'deferred_preview'
        return rows, system, None, None
    needed = {
        k
        for row in rows
        if row['decision']['status'] == 'PENDING'
        for k in row['metadata']['workload_keys']
    }
    todo = {k: w for k, w in workloads.items() if not settings.selective or k in needed}
    found = {}
    if settings.reuse and context['load_signature'] and context['purpose'] != 'preview':
        with svc.factory() as db:
            found = svc.origins.lookup(db, context, planned, todo)
    todo = {k: w for k, w in todo.items() if k not in found}
    selection['reused'] = {k: dict(report_id=v[0], valid_until=v[1]) for k, v in found.items()}
    raw = {}
    eid = None
    evidence = None
    if todo or not settings.selective:
        selection.update(route='partial_reuse' if found else 'emulation', replica_runs=1)
        started = now()
        clock = perf_counter()
        exp = svc.experiment(
            ExperimentRequest(
                network_id=req.network_id,
                snapshot_id=req.snapshot_id,
                changes=req.changes,
                workloads=list(todo.values()),
                confirm_isolated_lab=True,
            )
        )
        eid = exp['id']
        raw = exp.get('result') or {}
        evidence = dict(experiment_id=eid, runtime_result=raw)
        system = runtime_integrity(exp, body, base, final, req, context, todo)
        selection.update(
            measured=list(todo),
            measurement_started=started.isoformat(),
            measured_until=reusable_until(started, settings.evidence_seconds),
            emulation_ms=round((perf_counter() - clock) * 1000, 3),
        )
    else:
        selection['route'] = 'evidence_reuse' if found else 'structural'
        if found:
            system = passed('verified_prior_measurements')
    if system['status'] == 'PASS':
        if found and any(
            sample.get('workload_hash') in found
            for side in ('before', 'after')
            for sample in raw.get('measurements_' + side, [])
            if isinstance(sample, dict)
        ):
            raise ValueError('duplicate_measurement_origin')
        samples = combine_samples(raw, found)
        evaluate(planned, rows, planner, samples, found)
        if found:
            evidence = {**(evidence or {}), 'prior_samples': combine_samples({}, found)}
    else:
        for row in rows:
            if row['decision']['status'] == 'PENDING':
                row['decision'] = row['hypothetical'] = unknown('replica_evidence_not_verified')
    selection['pending_checks'] = []
    return rows, system, eid, evidence


def fresh_evidence(selection):
    deadlines = [v['valid_until'] for v in selection.get('reused', {}).values()]
    if selection.get('measured'):
        deadlines.append(selection['measured_until'])
    return all(current(d) for d in deadlines)
