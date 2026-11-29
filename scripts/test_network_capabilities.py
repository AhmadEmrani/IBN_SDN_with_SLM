#!/usr/bin/env python3
"""Console-only durable Policy API / Airflow acceptance tests on Diamond."""
import argparse
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import time
from uuid import uuid4
from urllib.request import Request, urlopen
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
API = "http://127.0.0.1:8000/api/v1"
MININET = ('docker', 'compose', 'exec', '-T', 'mininet-net')
CASES = {'rate': ('rate-flow', 5206), 'switch': ('rate-switch', 5210), 'group': ('load-profile', 5214)}


def run(args, payload=None):
    cp = subprocess.run(args, input=None if payload is None else json.dumps(payload),
                        text=True, capture_output=True, cwd=ROOT, check=False)
    if cp.returncode:
        raise RuntimeError(f'{" ".join(args)}: {cp.stderr.strip()} {cp.stdout.strip()}')
    return cp.stdout


def http(path, method='GET', payload=None, *, key=None, revision=None):
    headers = {'Content-Type': 'application/json', 'X-Client-Id': 'durable-lab-smoke'}
    if key is not None:
        headers['Idempotency-Key'] = key
    if revision is not None:
        headers['If-Match'] = str(revision)
    req = Request(API + path, data=None if payload is None else json.dumps(payload).encode(),
                  headers=headers, method=method)
    try:
        with urlopen(req, timeout=90) as response:
            return json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f'{method} {path}: HTTP {exc.code}: {exc.read().decode()}') from exc


def command(path, method, payload=None, revision=None):
    accepted = http(path, method, payload, key=uuid4().hex, revision=revision)
    pid, opid = accepted['policy_id'], accepted['operation_id']
    print(f'  {method} {path}: policy={pid} operation={opid}', flush=True)
    end = time.monotonic() + 600
    while time.monotonic() < end:
        op = http('/operations/' + opid)
        if op['status'] == 'succeeded' and op.get('airflow_run_id'):
            return pid, opid
        if op['status'] in ('failed', 'rejected', 'unresolved'):
            raise RuntimeError(f'Operation {opid}: {op["status"]} {op.get("error_code")} {op.get("error_message")}')
        time.sleep(2)
    raise RuntimeError(f'Operation {opid} still pending; inspect before manual action')


def epoch():
    session = json.loads(run((*MININET, 'cat', '/tmp/llnet-stage6-session.json')))
    return int(session['epoch'])


def definition(name, *, source=None, destination=None):
    raw = json.loads((ROOT / 'contracts/examples/capabilities' / f'{name}.json').read_text())
    proposal = raw['proposal']
    if source is not None:
        proposal['match'].update(source=source, destination=destination)
    return {'schema_version': '1.0', 'policy': {'name': f'durable smoke {name}', 'type': raw['capability']},
            'scope': {'network_id': 'diamond', 'switches': ['101']}, 'proposal': proposal}


def committed_resource(pid):
    row = http('/policies/' + pid)
    resources = http('/policies/' + pid + '/resources')
    return next(r for r in resources if r['revision_id'] == row['desired_revision_id'])


def counters(resource):
    kind, dpid, rid = resource['kind'], resource['dpid'], resource['resource_id']
    code = """import json, sys
from app.infrastructure.ryu.lab_adapter import LabRyu
kind, dpid, rid = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
a = LabRyu()
try:
    rows = a.rows(kind, dpid)
    print(json.dumps(next(r for r in rows if int(r[kind + '_id']) == rid)))
finally:
    a.close()
"""
    args = ('docker', 'compose', 'exec', '-T', 'policy-api', 'python', '-c', code, kind, str(dpid), str(rid))
    return {'counters': json.loads(run(args))}


def require_sync(pid, desired='enabled'):
    row = http('/policies/' + pid)
    state = http('/policies/' + pid + '/status')
    require(row['desired_state'] == desired and state['in_sync'] is True, f'not verified: {pid} {state}')
    return row


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def throughput(result):
    value = float(result['receiver_mbps'])
    require(math.isfinite(value) and value >= 0, 'invalid receiver throughput')
    return value


def probe(plan, mode, port, label):
    result = json.loads(run((*MININET, 'python3', '/app/labs/traffic_probe.py', '--epoch',
                             str(plan['epoch']), '--mode', mode, '--port', str(port))))
    print(f'  {label}: {throughput(result):.2f} Mbps', flush=True)
    return result


def resource_present(kind, resource_id):
    dump = 'dump-meters' if kind == 'meter' else 'dump-groups'
    field = 'meter' if kind == 'meter' else 'group_id'
    raw = run((*MININET, 'ovs-ofctl', '-O', 'OpenFlow13', dump, 's61'))
    return bool(re.search(rf'\b{field}={resource_id}(?:[,\s]|$)', raw))


def verify_baseline(mode, before):
    minimum = 20 if mode == 'switch' else 12
    require(throughput(before) >= minimum,
            f'INCONCLUSIVE: baseline {throughput(before):.2f} Mbps < {minimum} Mbps; no apply attempted')


def verify_traffic(mode, before, during, after, applied, observed, control=None):
    b, d, a = map(throughput, (before, during, after))
    minimum = 20 if mode == 'switch' else 12
    require(a >= minimum, f'restored throughput {a:.2f} Mbps < {minimum} Mbps')
    require(a >= .75*b, f'restored throughput {a:.2f} Mbps < 75% of baseline {b:.2f} Mbps')
    initial, final = applied.get('counters'), observed.get('counters')
    require(initial is not None and final is not None, 'missing counters')
    if mode in ('rate', 'switch'):
        cap = 5 if mode == 'rate' else 10
        drops = final['band_stats'][0]['packet_band_count'] - initial['band_stats'][0]['packet_band_count']
        print(f'  Meter drops: {drops}; configured cap: {cap} Mbps', flush=True)
        require(.55*cap <= d <= 1.2*cap, 'receiver throughput outside meter tolerance')
        require(d < .85*b and d < .85*a, 'no meaningful reduction/restoration')
        require(drops > 0, 'no meter drops observed')
        if mode == 'rate':
            require(control is not None and throughput(control) >= 12, 'unmatched traffic too low')
        else:
            pairs = during['pairs']
            require(len(pairs) == 2 and all(throughput(p) > 0 for p in pairs), 'both sources must receive traffic')
    else:
        old, new = initial['bucket_stats'], final['bucket_stats']
        require(len(old) == len(new) == 2, 'expected two buckets')
        counts = [n['packet_count'] - o['packet_count'] for o, n in zip(old, new)]
        print(f'  Bucket packet deltas: {counts}', flush=True)
        require(min(counts) > 0, 'both paths must carry traffic')
        share = counts[0] / sum(counts)
        print(f'  Port 2 share: {share:.1%} (target weight share 70%; smoke only)', flush=True)
        require(.30 <= share <= .95, 'distribution too skewed; inspect OVS hashing')
        require(d >= 10, 'insufficient group traffic')


def run_case(mode, baseline_only=False):
    name, port = CASES[mode]
    print(f'== durable {name} ==', flush=True)
    plan = {'epoch': epoch()}
    before = probe(plan, mode, port, 'Before')
    verify_baseline(mode, before)
    if baseline_only:
        print('PASS: baseline only; no network mutation', flush=True)
        return
    body = definition(name)
    pid = None
    try:
        pid, _ = command('/policies', 'POST', body)
        require_sync(pid)
        resource = committed_resource(pid)
        kind, rid = resource['kind'], resource['resource_id']
        require(resource['epoch'] == plan['epoch'], 'resource epoch mismatch')
        require(resource_present(kind, rid), 'OVS resource not present')
        applied = counters(resource)
        during = probe(plan, mode, port + 1, 'During')
        control = probe(plan, 'control', port + 3, 'Unmatched traffic') if mode == 'rate' else None
        observed = counters(resource)
        require_sync(pid)
        # Same-match update: new durable resource, old resource gone.
        if kind == 'meter':
            body['proposal']['rate_kbps'] += 1000
        else:
            body['proposal']['port_weights'][0]['weight'] = 60
            body['proposal']['port_weights'][1]['weight'] = 40
        command('/policies/' + pid, 'PATCH', body, revision=1)
        row = require_sync(pid)
        require(row['revision'] == 2, 'update did not commit revision 2')
        second = committed_resource(pid)
        require(second['resource_id'] != rid and not resource_present(kind, rid), 'old resource not retired')
        command('/policies/' + pid + '/disable', 'POST')
        require_sync(pid, 'disabled')
        require(not resource_present(kind, second['resource_id']), 'disable left resource installed')
        command('/policies/' + pid + '/enable', 'POST')
        require_sync(pid)
        require(committed_resource(pid)['resource_id'] == second['resource_id'], 'enable changed revision identity')
        command('/policies/' + pid, 'DELETE')
        require_sync(pid, 'deleted')
        require(not resource_present(kind, second['resource_id']), 'delete left resource installed')
        print('  Cleanup: verified absent via API and OVS', flush=True)
        after = probe(plan, mode, port + 2, 'After')
        verify_traffic(mode, before, during, after, applied, observed, control)
        print(f'PASS: {name} — create/update/disable/enable/delete + traffic', flush=True)
    except Exception:
        if pid:
            print(f'Inspect policy {pid}; no blind delete or restart after failed operation.', file=sys.stderr)
        raise


def coexist():
    """Explicit mixed-policy and conflict check, no traffic injection."""
    rate, _ = command('/policies', 'POST', definition('rate-flow'))
    group_body = definition('load-profile', source='h2', destination='h3')
    group, _ = command('/policies', 'POST', group_body)
    drop_body = {'schema_version': '1.0', 'policy': {'name': 'disjoint firewall', 'type': 'firewall'},
                 'scope': {'network_id': 'diamond', 'switches': ['101']},
                 'match': {'source': {'value': '10.6.0.2'}, 'destination': {'value': '10.6.0.1'}, 'protocol': 'udp'},
                 'action': {'type': 'deny'}}
    firewall, _ = command('/policies', 'POST', drop_body)
    for pid in (rate, group, firewall): require_sync(pid)
    # An exact overlap should be refused in the submission transaction.
    try:
        http('/policies', 'POST', definition('load-profile'), key=uuid4().hex)
    except RuntimeError as exc:
        require('HTTP 409' in str(exc), str(exc))
    else:
        raise RuntimeError('unexpected overlap accepted; inspect policies, do not restart')
    for pid in (firewall, rate, group):
        command('/policies/' + pid, 'DELETE'); require_sync(pid, 'deleted')
    print('PASS: coexistence and conservative conflict detection', flush=True)


def repair_smoke():
    """Explicit fault injection on resources created by this test, never broad deletes."""
    enabled = run(('docker', 'compose', 'exec', '-T', 'policy-reconciler', 'printenv', 'LLNET_AUTO_HEAL')).strip().lower()
    require(enabled in ('true', '1', 'yes', 'on'), 'Set LLNET_AUTO_HEAL=true for the reconciler first')
    for name in ('rate-flow', 'load-profile'):
        pid, _ = command('/policies', 'POST', definition(name))
        require_sync(pid)
        res = committed_resource(pid)
        kind, rid = res['kind'], res['resource_id']
        require(res['dpid'] == 101 and resource_present(kind, rid), 'expected owned resource on s61')
        cmd = 'del-meters' if kind == 'meter' else 'del-groups'
        selector = f'meter={rid}' if kind == 'meter' else f'group_id={rid}'
        print(f'  Inject missing {kind} {rid} for test policy {pid}', flush=True)
        run((*MININET, 'ovs-ofctl', '-O', 'OpenFlow13', cmd, 's61', selector))
        end = time.monotonic() + 600
        while time.monotonic() < end:
            ops = http('/policies/' + pid + '/operations')
            repairs = [op for op in ops if op['operation_type'] == 'reconcile']
            if any(op['status'] in ('failed', 'unresolved', 'rejected') for op in repairs):
                raise RuntimeError(f'Auto repair failed for {pid}: {repairs}')
            if any(op['status'] == 'succeeded' and op.get('airflow_run_id') for op in repairs):
                require_sync(pid)
                require(resource_present(kind, rid), 'resource not restored in OVS')
                require(http('/policies/' + pid)['revision'] == 1, 'repair changed committed revision')
                break
            time.sleep(3)
        else:
            raise RuntimeError(f'No verified auto repair for {pid}; inspect findings and operation history')
        command('/policies/' + pid, 'DELETE')
        require_sync(pid, 'deleted')
        print(f'PASS: missing {kind} repaired through Airflow; cleanup verified', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=(*CASES, 'all', 'coexist', 'repair'), nargs='?', default='all')
    parser.add_argument('--baseline-only', action='store_true')
    args = parser.parse_args()
    try:
        if args.mode in ('coexist', 'repair'):
            require(not args.baseline_only, 'mode cannot be combined with baseline-only')
            (coexist if args.mode == 'coexist' else repair_smoke)()
            return 0
        for mode in CASES if args.mode == 'all' else (args.mode,):
            run_case(mode, args.baseline_only)
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f'FAIL: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
