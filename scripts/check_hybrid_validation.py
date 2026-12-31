"""Check selective validation on a clean Diamond using the deployed compiler and Twin."""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from test_policy_validation import Lab, check, req, traffic


def metrics(label, out, wanted):
    result = out['result']
    sel = result['selection']
    graph = sel.get('graph', {})
    return dict(
        case=label,
        expected=wanted,
        decision=result['decision'],
        report_id=out['id'],
        report_hash=result['report_hash'],
        snapshot_id=out['snapshot_id'],
        validator=result['validator_version'],
        constraint_version=out['context']['constraint_profile_version'],
        route=sel['route'],
        replicas=sel['replica_runs'],
        total_ms=sel['total_ms'],
        screen_ms=sel.get('screen_ms'),
        emulation_ms=sel.get('emulation_ms', 0),
        measured=len(sel.get('measured', [])),
        reused=len(sel.get('reused', {})),
        computed_classes=graph.get('computed_classes', 0),
        reused_classes=graph.get('reused_classes', 0),
        warnings=result['warning_count'],
        system=result['system_check']['reason'],
        checks=[
            dict(
                kind=c['kind'],
                status=c['decision']['status'],
                severity=c['severity'],
                method=c['metadata'].get('method'),
                reason=c['decision']['reason'],
            )
            for c in result['checks']
        ],
    )


class AcceptanceLab(Lab):
    def __init__(self, results):
        super().__init__()
        self.results = results
        self.settings = req('/validation-settings')['settings']
        self.results['settings'] = self.settings

    def run(self, label, definition, expectation, wanted='PASS', workloads=None):
        self.last_report = None
        try:
            result = super().run(label, definition, expectation, wanted, workloads)
        finally:
            if self.last_report:
                self.results['cases'].append(metrics(label, self.last_report, wanted))
        sel = result['selection']
        rows = result['checks']
        check(result['system_check']['status'] == 'PASS', 'evidence context verified')
        check(
            len(rows) == 1 + self.last_report['context']['active_constraint_count'],
            'all active checks reported',
        )
        if wanted == 'PASS':
            check(
                all(c['decision']['status'] == 'PASS' for c in rows if c['severity'] == 'error'),
                'all mandatory checks passed',
            )
            check(rows[0]['metadata']['method'] in ('emulation', 'reuse'), 'policy measurement available')
        elif self.settings['selective']:
            check(
                sel['replica_runs'] == 0 and result['experiment_id'] is None,
                'early refusal without replica',
            )
            expected = (
                'explicit_conflict'
                if self.settings['conflicts'] and expectation['type'] == 'firewall'
                else 'graph_stop'
            )
            check(sel['route'] == expected, 'expected refusal route')
        if not self.settings['selective']:
            check(sel['replica_runs'] == 1, 'full validation ran the replica')
        if not self.settings['reuse']:
            check(not sel['reused'], 'measurement reuse disabled')
        if not self.settings['incremental']:
            check(not sel['graph']['reused_classes'], 'graph reuse disabled')
        return result

    def forbidden_branch(self):
        self.constraint(
            dict(
                type='forbidden_path',
                traffic=self.ids(traffic('h1', 'h4')),
                target_kind='switch',
                target=self.switches['s3']['id'],
            )
        )
        r = self.group(wanted='FAIL')
        check(
            any(x['kind'] == 'forbidden_path' and x['decision']['status'] == 'FAIL' for x in r['checks']),
            'forbidden branch detected',
        )

    def repeat(self):
        target = traffic('h1', 'h4', 'tcp', 443)
        exp = dict(
            type='firewall', traffic=target, expected='blocked', controls=[traffic('h1', 'h4', 'tcp', 444)]
        )
        for label in ('first validation', 'repeat validation'):
            self.run(label, self.definition('firewall'), exp)
        if self.settings['incremental']:
            check(self.results['cases'][-1]['reused_classes'] > 0, 'repeat reused matching graph classes')
        self.constraint(
            dict(
                type='reachability',
                traffic=self.ids(traffic('h1', 'h4', 'tcp', 8443)),
                expected='reachable',
            )
        )
        r = self.run('new service constraint', self.definition('firewall'), exp)
        check(r['checks'][1]['metadata']['method'] == 'emulation', 'new traffic measured')


def exercise(lab, case):
    cases = (
        ('firewall', 'forbidden_branch', 'repeat', 'rate', 'switch', 'group') if case == 'all' else (case,)
    )
    for name in cases:
        try:
            if name == 'firewall':
                lab.firewall(negative=True)
            else:
                getattr(lab, name)()
        finally:
            lab.cleanup()
        check(
            not req('/networks/diamond/constraint-profile')['constraints'], 'temporary constraints disabled'
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        'case',
        choices=['all', 'firewall', 'forbidden_branch', 'repeat', 'rate', 'switch', 'group'],
        default='all',
        nargs='?',
    )
    parser.add_argument('--confirm-isolated-lab', action='store_true')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if not args.confirm_isolated_lab:
        parser.error('confirm the isolated Diamond lab first')
    path = args.output or Path('reports') / f'validation-{uuid4().hex[:12]}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    data = dict(started_at=datetime.now(timezone.utc).isoformat(), cases=[], passed=False)
    with path.open('x', encoding='utf-8') as out:
        try:
            lab = AcceptanceLab(data)
            exercise(lab, args.case)
            data['passed'] = True
        except Exception as exc:
            data['error'] = str(exc)[:500]
            raise
        finally:
            data['finished_at'] = datetime.now(timezone.utc).isoformat()
            json.dump(data, out, indent=2)
            print('Report', path, flush=True)


if __name__ == '__main__':
    main()
