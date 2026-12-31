"""Render actual persisted validation reports in Rich and Textual."""


def render(term, summary):
    decision = summary.get('decision', 'UNKNOWN')
    term.log(
        'OK' if decision == 'PASS' else 'ERROR' if decision == 'FAIL' else 'WARN',
        f'Validation {decision} | {summary.get("purpose", "report")} | {summary.get("validation_id", "-")}',
    )
    if decision == 'READY_FOR_REVIEW':
        term.log('WARN', 'Measurements pending. Approval accepts the proposed policy only.')
    term.log('INFO', 'Deployment requires a fresh execution check of the reserved plan.')
    sel = summary.get('selection') or {}
    if sel.get('route'):
        graph = sel.get('graph', {})
        term.log(
            'INFO',
            f'{sel["route"]} | replica runs {sel.get("replica_runs", 0)} | measured {len(sel.get("measured", []))} | reused {len(sel.get("reused", {}))} | {sel.get("total_ms", "–")} ms',
        )
        if graph:
            term.log(
                'INFO',
                f'Packet classes  computed {graph["computed_classes"]} · reused {graph["reused_classes"]} · edges {graph["edge_count"]}',
            )
    system = summary.get('system_check') or {}
    if system.get('status') in ('UNKNOWN', 'FAIL'):
        term.log('WARN', system.get('reason', 'Incomplete validation'))
    if summary.get('checks'):
        term.table(
            'Constraint and policy results',
            ['Check', 'Severity', 'Before', 'After', 'Decision', 'Reason'],
            [
                (
                    x.get('metadata', {}).get('name', x['kind']),
                    x['severity'],
                    x['baseline']['status'],
                    x['hypothetical']['status'],
                    x['decision']['status'],
                    x['decision']['reason'],
                )
                for x in summary['checks']
            ],
        )
    methods = []
    for check in summary.get('checks', []):
        meta = check.get('metadata', {})
        if meta.get('method'):
            methods.append(
                (
                    meta.get('name', check['kind']),
                    meta['method'],
                    meta['evidence_type'],
                    meta.get('dependency_count', 0),
                    len(meta.get('workload_keys', [])),
                )
            )
    if methods:
        term.table('Validation evidence', ['Check', 'Method', 'Type', 'Dependencies', 'Workloads'], methods)
    if sel.get('reused'):
        term.table(
            'Original measurements',
            ['Workload', 'Report ID', 'Expires (UTC)'],
            [(k[:12], v['report_id'], v['valid_until']) for k, v in sel['reused'].items()],
        )
    if summary.get('reason'):
        term.log('WARN', summary['reason'])
    if summary.get('warning_count'):
        term.log('WARN', f'{summary["warning_count"]} non-blocking warning(s)')


def from_report(row):
    r = row.get('result') or {}
    c = row.get('context') or {}
    return {**r, 'validation_id': row.get('id'), 'purpose': c.get('purpose', 'experiment')}
