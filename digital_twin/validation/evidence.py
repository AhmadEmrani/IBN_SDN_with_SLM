from collections import OrderedDict
from datetime import datetime, timedelta

from digital_twin import models as m
from digital_twin.canonical import digest
from digital_twin.collector import now
from digital_twin.store import utc
from digital_twin.validation.evaluators import Evidence


def environment(context):
    return digest(
        [
            context[k]
            for k in (
                'validator_version',
                'network_epoch',
                'snapshot_hash',
                'policy_expectation_hash',
                'normalized_plan_hash',
                'baseline_config_hash',
                'hypothetical_config_hash',
                'binding_source',
                'load_signature',
                'service_session',
                'config_generation',
                'load_generation',
            )
        ]
        + [
            context['binding'][k]
            for k in ('definition_hash', 'operation_type', 'plan_hash', 'candidate_hash')
        ]
    )


def reusable_until(at, seconds):
    return (at + timedelta(seconds=seconds)).isoformat()


def current(until):
    return now() < utc(datetime.fromisoformat(until))


class EvidenceIndex:
    # Rows are immutable; the index holds only original measurement references.
    def __init__(self):
        self.origins = OrderedDict()

    def remember(self, rid, context, result):
        if (
            not context.get('load_signature')
            or not result.get('experiment_id')
            or result['system_check']['status'] != 'PASS'
        ):
            return
        env = environment(context)
        incomplete = {
            k
            for check in result['checks']
            if check['decision']['status'] == 'UNKNOWN'
            for k in check['metadata'].get('workload_keys', [])
        }
        for key in result['selection']['measured']:
            if key in incomplete:
                continue
            self.origins[env, key] = rid
            self.origins.move_to_end((env, key))
        while len(self.origins) > 2048:
            self.origins.popitem(last=False)

    def lookup(self, db, context, planned, workloads):
        env = environment(context)
        found = {}
        reports = {}
        for key in workloads:
            rid = self.origins.get((env, key))
            if not rid:
                continue
            if rid not in reports:
                reports[rid] = db.get(m.ValidationRun, rid)
            row = reports[rid]
            if not row or row.status != 'completed' or not row.result:
                continue
            data = row.result
            if (
                environment(row.context) != env
                or row.snapshot_id != context['snapshot_id']
                or data['context_hash'] != digest(row.context)
                or data['report_hash'] != digest({k: v for k, v in data.items() if k != 'report_hash'})
                or data['system_check']['status'] != 'PASS'
                or key not in data['selection']['measured']
            ):
                continue
            until = data['selection']['measured_until']
            if not current(until) or (
                context['purpose'] == 'execution'
                and utc(datetime.fromisoformat(until)) - now() < timedelta(seconds=30)
            ):
                continue
            runtime = data['evidence']['runtime_result']
            try:
                pair = [
                    Evidence(runtime['measurements_' + side], workloads).get(key)
                    for side in ('before', 'after')
                ]
            except (ValueError, KeyError, TypeError):
                continue
            found[key] = (rid, until, pair)
        # A compared target and its controls must always come from one experiment.
        changed = True
        while changed:
            changed = False
            for check in planned:
                keys = set(check.metadata['workload_keys'])
                present = keys & found.keys()
                if present and (present != keys or len({found[k][0] for k in present}) != 1):
                    for k in present:
                        del found[k]
                    changed = True
        return found


def combine_samples(raw, found):
    return {
        'measurements_' + side: list(raw.get('measurements_' + side) or [])
        + [v[2][i] for v in found.values()]
        for i, side in enumerate(('before', 'after'))
    }
