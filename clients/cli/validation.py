"""Render actual persisted validation reports in Rich and Textual."""

def render(term,summary):
    decision=summary.get('decision','UNKNOWN')
    term.log('OK' if decision=='PASS' else 'ERROR' if decision=='FAIL' else 'WARN',
             f"Validation {decision} | {summary.get('purpose','report')} | {summary.get('validation_id','-')}")
    term.log('INFO', 'Validation is evidence; the backend revalidates the reserved execution plan.')
    if summary.get('checks'):
        term.table('Constraint and policy results',['Check','Severity','Before','After','Decision','Reason'],[
            (x.get('metadata',{}).get('name',x['kind']),x['severity'],x['baseline']['status'],x['hypothetical']['status'],x['decision']['status'],x['decision']['reason']) for x in summary['checks']])
    if summary.get('reason'):term.log('WARN',summary['reason'])
    if summary.get('warning_count'):term.log('WARN',f"{summary['warning_count']} non-blocking warning(s)")


def from_report(row):
    r=row.get('result') or {};c=row.get('context') or {}
    return {**r,'validation_id':row.get('id'),'purpose':c.get('purpose','experiment')}
