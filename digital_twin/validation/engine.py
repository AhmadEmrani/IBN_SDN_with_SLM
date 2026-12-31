"""Persist decisions independently of authorization."""

from uuid import uuid4
from time import perf_counter
from digital_twin import models as m
from digital_twin.canonical import digest, canonical
from digital_twin.collector import now
from digital_twin.constraints import profile
from digital_twin.store import status, snapshot_body, get_topology
from digital_twin.replay import normalize, plan_result
from digital_twin.validation.selection import select_checks, fresh_evidence
from digital_twin.validation.evaluators import unknown, failed

MAX_REPORT_BYTES = 8 * 1024 * 1024
MAX_ACTIVE_CONSTRAINTS = 128
VALIDATOR_VERSION = 'hybrid.1'


def view(row):
    return {
        'id': row.id,
        'network_id': row.network_id,
        'snapshot_id': row.snapshot_id,
        'status': row.status,
        'created_at': row.created_at,
        'completed_at': row.completed_at,
        'request': row.request,
        'context': row.context,
        'result': row.result,
    }


def decision(checks, system):
    if system['status'] != 'PASS':
        return system['status']
    mandatory = [c['decision']['status'] for c in checks if c['severity'] == 'error']
    if not mandatory:
        return 'UNKNOWN'
    if 'FAIL' in mandatory:
        return 'FAIL'
    if set(mandatory) - {'PASS', 'PENDING'}:
        return 'UNKNOWN'
    return 'PENDING' if 'PENDING' in mandatory else 'PASS'


def missing_checks(req, p, reason):
    def entry(cid, kind, severity, meta):
        return {
            'id': cid,
            'kind': kind,
            'severity': severity,
            'metadata': meta,
            'baseline': unknown(reason),
            'hypothetical': unknown(reason),
            'decision': unknown(reason),
        }

    return [entry('policy', req.expected.type, 'error', {})] + [
        entry(
            r['id'],
            r['definition']['spec']['type'],
            r['definition']['severity'],
            {
                'revision_id': r['revision_id'],
                'revision': r['revision'],
                'definition_hash': r['definition_hash'],
            },
        )
        for r in p['constraints'][:MAX_ACTIVE_CONSTRAINTS]
    ]


def validate(svc, req, *, purpose=None):
    # The same reentrant lock excludes manual experiments throughout validation.
    if not svc.experiment_lock.acquire(blocking=False):
        raise RuntimeError('experiment_busy')
    try:
        return _validate(svc, req, purpose=purpose)
    finally:
        svc.experiment_lock.release()


def _validate(svc, req, *, purpose=None):
    clock = perf_counter()
    selection = {'route': 'unavailable', 'replica_runs': 0}
    rid = str(uuid4())
    data = req.model_dump(mode='json')
    # A fresh double-read is required before planning, not merely a timestamp.
    sync = svc.sync(wait=True)
    with svc.write_lock, svc.factory.begin() as db:
        n = db.get(m.Network, req.network_id)
        snap = db.get(m.Snapshot, req.snapshot_id)
        if not n or not snap or snap.network_id != n.id:
            raise KeyError('snapshot_not_found')
        prof = profile(db, n.id)
        top = get_topology(db, n.id)
        body = snapshot_body(db, snap.id)
        context = {
            'schema_version': '1.0',
            'validator_version': VALIDATOR_VERSION,
            'request_hash': digest(data),
            'snapshot_hash': snap.state_hash,
            'network_epoch': snap.epoch,
            'snapshot_captured_at': snap.captured_at.isoformat(),
            'snapshot_last_seen': snap.last_seen.isoformat(),
            'constraint_profile_version': prof['version'],
            'constraint_profile_hash': prof['hash'],
            'active_constraint_count': len(prof['constraints']),
            'constraints': prof['constraints'][:MAX_ACTIVE_CONSTRAINTS],
            'binding': data['binding'],
            'policy_expectation_hash': digest(data['expected']),
            'binding_source': 'trusted_policy_backend'
            if purpose
            else 'caller_supplied_unverified_by_policy_backend',
            'purpose': purpose or 'experiment',
        }
        context.update(
            snapshot_id=req.snapshot_id,
            service_session=svc.session_id,
            settings=svc.settings.public(),
            load_signature=sync.get('load_signature'),
            config_generation=sync.get('config_generation'),
            load_generation=sync.get('load_generation'),
        )
        fresh = (
            sync.get('status') == 'synchronized'
            and sync.get('snapshot_id') == snap.id
            and n.head_id == snap.id
            and status(n)['status'] == 'synchronized'
            and n.epoch == snap.epoch
        )
        db.add(
            m.ValidationRun(
                id=rid,
                network_id=n.id,
                snapshot_id=snap.id,
                created_at=now(),
                status='running',
                request=data,
                context=context,
                result=None,
                completed_at=None,
            )
        )
    checks = missing_checks(req, prof, 'validation_not_executed')
    system = unknown('snapshot_not_current')
    evidence = None
    experiment_id = None
    try:
        if fresh and len(prof['constraints']) > MAX_ACTIVE_CONSTRAINTS:
            system = unknown(
                'active_constraint_budget_exceeded',
                active_count=len(prof['constraints']),
                limit=MAX_ACTIVE_CONSTRAINTS,
            )
        elif (
            fresh
            and req.binding.operation_type not in ('create', 'update', 'enable')
            and not (purpose and req.binding.operation_type in ('delete', 'disable', 'repair', 'reconcile'))
        ):
            system = unknown('transition_validation_deferred_to_execution_gate')
        elif fresh:
            try:
                base = normalize(body)
            except (ValueError, KeyError, TypeError) as exc:
                system = unknown('unsupported_or_invalid_baseline', error=str(exc)[:240])
            else:
                try:
                    final, normalized = plan_result(base, body['inventory'], data['changes'])
                except (ValueError, KeyError, TypeError) as exc:
                    selection['route'] = (
                        'resource_conflict'
                        if str(exc) in ('change_slot_conflict', 'strict_delete_mismatch')
                        else 'invalid_plan'
                    )
                    system = failed('strict_change_plan_rejected', error=str(exc)[:240])
                else:
                    context.update(
                        baseline_config_hash=digest(base),
                        hypothetical_config_hash=digest(final),
                        normalized_plan_hash=digest(normalized),
                    )
                    checks, system, experiment_id, evidence = select_checks(
                        svc, req, body, top, base, final, prof, context, rid, selection
                    )
                    sync_after = svc.sync(wait=True)
                    if (
                        selection.get('reused')
                        and sync_after.get('load_generation') != context['load_generation']
                    ):
                        system = unknown('load_changed_during_reuse')
                    if sync_after.get('load_generation') != context['load_generation']:
                        context['load_signature'] = None
                    with svc.write_lock, svc.factory() as db:
                        n = db.get(m.Network, req.network_id)
                        current = profile(db, n.id)
                        if (
                            sync_after.get('status') != 'synchronized'
                            or sync_after.get('snapshot_id') != req.snapshot_id
                            or n.head_id != req.snapshot_id
                            or status(n)['status'] != 'synchronized'
                            or n.epoch != context['network_epoch']
                            or current['version'] != prof['version']
                            or current['hash'] != prof['hash']
                        ):
                            system = unknown(
                                'network_or_constraint_profile_changed_during_validation',
                                prior_system=system,
                            )
    except Exception as exc:
        system = unknown('validation_execution_error', error=type(exc).__name__ + ': ' + str(exc)[:240])
    # The execution fence checks primary state again after this local commit.
    with svc.write_lock, svc.factory.begin() as db:
        n = db.get(m.Network, req.network_id)
        p = profile(db, n.id)
        if system['status'] == 'PASS' and (
            svc.config_generation != context['config_generation']
            or n.head_id != req.snapshot_id
            or status(n)['status'] != 'synchronized'
            or n.epoch != context['network_epoch']
            or p['version'] != prof['version']
            or p['hash'] != prof['hash']
        ):
            system = unknown('validation_context_no_longer_current')
        if selection.get('reused') and svc.load_generation != context['load_generation']:
            system = unknown('load_changed_during_reuse')
        if system['status'] == 'PASS' and not fresh_evidence(selection):
            system = unknown('measurement_expired')
        summary = decision(checks, system)
        if summary == 'PENDING':
            summary = (
                'READY_FOR_REVIEW'
                if purpose == 'preview' and selection['route'] == 'deferred_preview'
                else 'UNKNOWN'
            )
        selection['total_ms'] = round((perf_counter() - clock) * 1000, 3)
        report = {
            'selection': selection,
            'schema_version': '1.0',
            'validator_version': VALIDATOR_VERSION,
            'decision': summary,
            'system_check': system,
            'checks': checks,
            'warning_count': sum(
                c['severity'] == 'warning' and c['decision']['status'] in ('FAIL', 'UNKNOWN')
                for c in checks
            ),
            'experiment_id': experiment_id,
            'evidence': evidence,
            'context_hash': digest(context),
            'unassessed_constraints': max(0, len(prof['constraints']) - MAX_ACTIVE_CONSTRAINTS),
            'deployment_authorized': False,
            'valid_until': None,
            'scope': 'bounded_lab_validation_only_not_execution_authority',
        }
        if len(canonical(report).encode()) > MAX_REPORT_BYTES:
            report = {
                **report,
                'decision': 'UNKNOWN',
                'system_check': unknown('report_evidence_budget_exceeded'),
                'checks': missing_checks(req, prof, 'report_evidence_budget_exceeded'),
                'evidence': None,
            }
        report['report_hash'] = digest(report)
        row = db.get(m.ValidationRun, rid)
        row.context = context
        row.result = report
        row.status = 'completed'
        row.completed_at = now()
        result = view(row)
    if svc.settings.reuse:
        svc.origins.remember(rid, context, report)
    return result
