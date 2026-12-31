#!/usr/bin/env python3
"""Final Stage 8 live acceptance (isolated Diamond only).

Extends test_safety_gate.py; never installs via raw OpenFlow. The repair cases
inject exactly one owned classifier deletion and verify the resulting snapshot.
No automatic policy deletion after a failed assertion. No DB state fabrication.
"""
import argparse
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.request import build_opener, ProxyHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_safety_gate import api, operation, direct, remove, TERMINAL
from test_policy_validation import Lab, traffic
from test_digital_twin import req, sync, check
from digital_twin.replay import normalize, norm_flow, plan_result, flow_text
from digital_twin.canonical import digest

ROOT = Path(__file__).resolve().parents[1]


def compose(*args, env=None, timeout=120):
    p = subprocess.run(['docker', 'compose', *args], cwd=ROOT, env=env,
                       text=True, capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f'Compose {args[0]} failed: {p.stderr[-1200:]}')
    return p.stdout.strip()


def until(fn, label, timeout=180, interval=2):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = fn()
        if value:
            return value
        time.sleep(interval)
    raise RuntimeError(label + ' timed out; inspect operation/finding; no blind retry')


def auto_enabled():
    return compose('exec', '-T', 'policy-reconciler', 'printenv', 'LLNET_AUTO_HEAL').lower() in ('true', '1', 'yes', 'on')


def set_auto(enabled):
    compose('up', '-d', '--no-deps', '--no-build', '--pull', 'never', '--force-recreate',
            'policy-reconciler', env={**os.environ, 'LLNET_AUTO_HEAL': 'true' if enabled else 'false'})
    check(auto_enabled() == enabled, 'auto-heal is ' + ('enabled' if enabled else 'disabled'))


def preflight():
    lab = Lab()
    health = api('/workflows/status')
    check(health['safety_mode'] == 'required' and health['digital_twin'] == 'mandatory', 'mandatory gate active')
    check(not auto_enabled(), 'start with auto-heal disabled')
    for suffix in ('experiments', 'validations'):
        check(not any(r['status'] == 'running' for r in req('/networks/diamond/' + suffix)), 'no running Twin ' + suffix)
    for p in api('/policies'):
        busy = [o['id'] for o in api('/policies/' + p['id'] + '/operations') if o['status'] not in TERMINAL or o['status'] == 'unresolved']
        if busy:
            raise RuntimeError(f'Pending/unresolved operations: {busy}')
    return lab


def definition(lab, kind):
    match = traffic('h1', 'h4')
    if kind == 'rate':
        return lab.definition('rate_limit', {'target_type':'flow','switch':'s1','direction':'ingress','rate_kbps':5000,'match':match})
    if kind == 'switch':
        return lab.definition('rate_limit', {'target_type':'switch','switch':'s1','direction':'ingress','rate_kbps':10000,'match':None})
    if kind == 'group':
        return lab.definition('load_profile', {'switch':'s1','match':match,'port_weights':[{'port':2,'weight':70},{'port':3,'weight':30}]})
    if kind == 'firewall':
        return lab.definition('firewall')
    raise ValueError('unsupported case')


def revised(d):
    d = copy.deepcopy(d)
    kind = d['policy']['type']
    if kind == 'firewall':
        d['match']['destination_ports'] = [8443 if d['match']['destination_ports'] == [443] else 9443]
    elif kind == 'rate_limit':
        d['proposal']['rate_kbps'] += 1000
    elif kind == 'load_profile':
        d['proposal']['port_weights'] = [{'port':2,'weight':60},{'port':3,'weight':40}]
    else:
        raise ValueError('unsupported kind')
    return d


def state(pid, desired, revision):
    row = api('/policies/' + pid)
    check(row['desired_state'] == desired and row['revision'] == revision and
          row['applied_state'] == ('installed' if desired == 'enabled' else 'absent'),
          f'{pid}: {desired}, revision {revision}')
    check(api('/policies/' + pid + '/status')['in_sync'] is True, 'committed state matches primary')
    return row


def submit(pid, suffix, method, body=None, revision=None):
    before = sync()['snapshot_id']
    accepted = api('/policies/' + pid + suffix, method, body, expected=202, revision=revision)
    check(accepted['policy_id'] == pid, 'operation belongs to selected policy')
    return operation(accepted['operation_id'], before)


def terminal(oid):
    def poll():
        row = api('/operations/' + oid, timeout=20)
        return row if row['status'] in TERMINAL else None
    return until(poll, 'operation ' + oid, timeout=1800)


def assert_no_write(oid, error=None, success=False):
    row = terminal(oid)
    events = api('/operations/' + oid + '/events')
    check(row['status'] == ('succeeded' if success else 'failed'), 'expected no-write operation status')
    if error is not None:
        check(row['error_code'] == error, 'expected fail-closed error: ' + error)
    kinds = {e['event_type'] for e in events}
    check('safety.execution_fence_acquired' not in kinds and 'safety.post_deployment_verified' not in kinds,
          'no execution fence or deployment event')
    final = [e for e in events if e['step_name'] == 'finalize' and e['event_type'] == 'operation.' + row['status']]
    check(len(final) == 1 and final[0]['details']['attempted_network_change'] is False, 'durable no-write evidence')
    if success:
        check('safety.no_network_change' in kinds, 'verified empty transition')
    return row


def lifecycle(kind):
    lab = preflight()
    d = definition(lab, kind)
    pid, _ = direct(lab, d)
    state(pid, 'enabled', 1)
    d = revised(d)
    submit(pid, '', 'PATCH', d, revision=1)
    state(pid, 'enabled', 2)
    submit(pid, '/disable', 'POST')
    state(pid, 'disabled', 2)
    check(sync()['snapshot_id'] == lab.sid, 'disable restores original snapshot')
    revision = 2
    if kind == 'rate':
        d = revised(d)
        accepted = api('/policies/' + pid, 'PATCH', d, expected=202, revision=2)
        assert_no_write(accepted['operation_id'], success=True)
        revision = 3
        state(pid, 'disabled', revision)
        check(sync()['snapshot_id'] == lab.sid, 'disabled update has no primary effect')
    submit(pid, '/enable', 'POST')
    state(pid, 'enabled', revision)
    remove(pid, lab.sid)
    state(pid, 'deleted', revision)
    print('PASS: lifecycle ' + kind, flush=True)


def inject_missing_classifier(pid, original):
    row = api('/policies/' + pid)
    rows = [r for r in api('/policies/' + pid + '/deployments') if r['revision_id'] == row['applied_revision_id']]
    check(len(rows) == 1, 'fault injection requires exactly one current owned classifier')
    r = rows[0]; spec = norm_flow(r['flow_spec']); dpid = r['dpid']
    body = req('/snapshots/' + original)
    check(sync()['snapshot_id'] == original, 'primary snapshot still matches installed policy')
    check(dpid == 101 and spec['cookie'] != 0 and spec['priority'] == 800 and
          any(a['type'] in ('GROUP','METER') for a in spec['actions']), 'only owned resource classifier can be removed')
    bridge = next(s['bridge'] for s in body['inventory']['switches'] if s['dpid'] == dpid)
    check(bridge == 's61', 'expected isolated Diamond bridge')
    change = {'operation':'delete','resource':'flow','dpid':dpid,'spec':spec}
    expected, _ = plan_result(normalize(body), body['inventory'], [change])
    print('[FAULT]', pid, 'strict-delete owned classifier', flush=True)
    compose('exec','-T','mininet-net','ovs-ofctl','-O','OpenFlow13','--strict','del-flows',bridge,flow_text(spec,delete=True))
    missing = sync()['snapshot_id']
    check(digest(normalize(req('/snapshots/' + missing))) == digest(expected), 'only the exact classifier is missing; resources preserved')
    return missing, {**change, 'operation':'add'}


def repair(automatic):
    lab = preflight()
    pid, _ = direct(lab, definition(lab, 'rate' if automatic else 'group'))
    installed = state(pid, 'enabled', 1)
    original = sync()['snapshot_id']
    missing, expected = inject_missing_classifier(pid, original)
    def confirmed():
        return next((f for f in api('/policies/' + pid + '/findings') if f['kind'] == 'resource_missing' and f['confirmed_at'] and not f['resolved_at'] and f['consecutive_count'] >= 2), None)
    finding = until(confirmed, 'two confirmed missing-only observations')
    print('[FINDING]', finding['id'], flush=True)
    try:
        if automatic:
            set_auto(True)
        else:
            compose('exec','-T','policy-api','python','-m','app.policy.cli.repair_resource',finding['id'])
        def repair_id():
            repairs = [o for o in api('/policies/' + pid + '/operations') if o['operation_type'] == 'reconcile']
            if len(repairs) > 1:
                raise RuntimeError('multiple repair attempts')
            return repairs[0]['id'] if repairs else None
        oid = until(repair_id, 'staged repair')
        operation(oid, missing)
        e = api('/operations/' + oid + '/events')
        vid = next(x['details']['validation_id'] for x in e if x['event_type'] == 'safety.validation_result')
        changes = req('/validations/' + vid)['request']['changes']
        check(len(changes) == 1 and changes[0]['operation'] == 'add' and changes[0]['resource'] == 'flow' and changes[0]['dpid'] == expected['dpid'] and norm_flow(changes[0]['spec']) == expected['spec'], 'repair authorized exactly the missing classifier')
        row = state(pid, 'enabled', 1)
        check(row['applied_revision_id'] == installed['applied_revision_id'], 'repair preserved committed revision')
        check(sync()['snapshot_id'] == original, 'repair restored exact pre-fault snapshot')
        check(len([o for o in api('/policies/' + pid + '/operations') if o['operation_type'] == 'reconcile']) == 1, 'one repair operation')
    finally:
        if automatic:
            set_auto(False)
    remove(pid, lab.sid)
    print('PASS: ' + ('auto-heal' if automatic else 'manual repair'), flush=True)


def twin_health():
    try:
        with build_opener(ProxyHandler({})).open('http://127.0.0.1:8070/health', timeout=3) as r:
            data = json.load(r)
            return data if r.status == 200 and data.get('status') == 'ok' else None
    except (OSError, ValueError):
        return None


def outage():
    lab = preflight()
    # No in-flight experiments or operations: this is an outage before writes,
    # not a destructive kill of an unverified primary operation.
    try:
        compose('stop', 'digital-twin')
        check(twin_health() is None, 'Twin actually unavailable')
        accepted = api('/policies', 'POST', definition(lab, 'firewall'), expected=202)
        print('[OPERATION]', accepted['operation_id'], 'expected TWIN_UNAVAILABLE', flush=True)
        assert_no_write(accepted['operation_id'], 'TWIN_UNAVAILABLE')
    finally:
        compose('up','-d','--no-deps','--no-build','--pull','never','digital-twin')
    until(twin_health, 'Twin restart health')
    check(sync()['snapshot_id'] == lab.sid, 'outage refusal left primary unchanged')
    # A new request, never retry the failed operation.
    pid, _ = direct(lab, definition(lab, 'firewall'))
    remove(pid, lab.sid)
    print('PASS: Twin outage, restart and fresh operation', flush=True)


def restart_preview():
    lab = preflight()
    row = api('/workflows/intents','POST',{'text':'Block TCP traffic from h1 to h2 on port 443.','network_id':'diamond','execution_mode':'human_approval'},expected=201)
    path = '/workflows/intents/' + row['intent_id']
    row = api(path+'/prepare','POST')
    candidate = api(path+'/candidate'); d = candidate['definition']; m = d['match']
    check(d['policy']['type']=='firewall' and d['scope']['network_id']=='diamond' and m['source']['value']=='10.6.0.1/32' and m['destination']['value']=='10.6.0.2/32' and m['protocol']=='tcp' and m['destination_ports']==[443] and m['direction']=='unidirectional' and d['action']['type']=='deny', 'actual Phi candidate matches test intent')
    preview = candidate['preview']['validation']
    check(row['status']=='awaiting_approval' and row['operation_id'] is None and preview['decision'] in ('PASS','READY_FOR_REVIEW') and preview['deployment_authorized'] is False, 'pre-restart preview is not an execution permit')
    compose('restart','digital-twin')
    until(twin_health, 'Twin restart health')
    check(sync()['snapshot_id']==lab.sid, 'restart preserves snapshot and primary state')
    check(req('/validations/'+preview['validation_id'])['result']['decision']==preview['decision'], 'preview evidence persisted across restart')
    row=api(path+'/approve','POST',{'candidate_hash':candidate['candidate_hash']})
    operation(row['operation_id'],lab.sid)
    events=api('/operations/'+row['operation_id']+'/events')
    vid=next(e['details']['validation_id'] for e in events if e['event_type']=='safety.validation_result')
    check(vid!=preview['validation_id'], 'post-restart execution requires a new report')
    remove(row['policy_id'],lab.sid)
    print('PASS: persistent preview, restart, fresh execution authorization',flush=True)


def writer_lock():
    preflight()
    # Separate Python processes, real PostgreSQL, bounded advisory-lock test.
    # No operation is staged and no switch is contacted.
    code = """import subprocess, sys
from app.infrastructure.database.session import SessionLocal
from app.policy.safety.gate import execution_lock
child = '''import sys
from app.infrastructure.database.session import SessionLocal
from app.policy.safety.gate import execution_lock
from app.policy.safety.transport import SafetyRefused
try:
    with execution_lock(SessionLocal):
        print("LOCK_ACQUIRED")
except SafetyRefused as exc:
    if exc.code != "MANAGED_WRITER_BUSY": raise
    print("WRITER_BUSY")
'''
def attempt():
    p = subprocess.run([sys.executable, '-c', child], capture_output=True, text=True, timeout=15, check=True)
    return p.stdout.strip()
with SessionLocal() as db:
    assert db.get_bind().dialect.name == 'postgresql', 'real PostgreSQL required'
with execution_lock(SessionLocal):
    assert attempt() == 'WRITER_BUSY', 'concurrent writer unexpectedly acquired lock'
assert attempt() == 'LOCK_ACQUIRED', 'lock not released'
print('PASS: real PostgreSQL interprocess advisory lock')
"""
    print(compose('exec','-T','policy-api','python','-c',code,timeout=60),flush=True)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('case',choices=('lifecycle-firewall','lifecycle-rate','lifecycle-switch','lifecycle-group','repair','autoheal','outage','restart-preview','writer-lock','all'))
    p.add_argument('--confirm-isolated-lab',action='store_true')
    a=p.parse_args()
    if not a.confirm_isolated_lab:p.error('explicit isolated lab confirmation required')
    cases={'lifecycle-'+k:lambda k=k:lifecycle(k) for k in ('firewall','rate','switch','group')}
    cases.update(repair=lambda:repair(False),autoheal=lambda:repair(True),outage=outage,**{'restart-preview':restart_preview,'writer-lock':writer_lock})
    for name in cases if a.case=='all' else [a.case]:
        print('[CASE]',name,flush=True);cases[name]()
    print('PASS: selected Stage 8 final acceptance',flush=True)


if __name__=='__main__':
    try:main()
    except Exception as exc:
        print('[ERROR]',exc,'— stop; inspect primary state and operation IDs, no blind cleanup',file=sys.stderr)
        raise SystemExit(1)
