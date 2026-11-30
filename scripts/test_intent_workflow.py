#!/usr/bin/env python3
"""Live Stage 6G: language -> real Phi -> approval -> API/Airflow -> OVS -> traffic.

Never deploy a candidate whose expected intent semantics disagree. Requires the
isolated Diamond lab; stops on ambiguous state instead of blind cleanup.
"""
import argparse
import json
import time
from uuid import uuid4
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from test_network_capabilities import (epoch, probe, verify_baseline, verify_traffic,
    throughput, command, require, require_sync, committed_resource, resource_present, counters, run, MININET)

BASE = 'http://127.0.0.1:8000/api/v1'
REQUESTER = 'intent-workflow-smoke'
PROMPTS = {
    'firewall': 'Block TCP traffic from h1 to h2 on port 443.',
    'rate': 'Limit UDP traffic from h1 to h4 to 5 Mbps.',
    'switch': 'Limit incoming IPv4 traffic on switch s1 to 10 Mbps.',
    'group': 'On switch s1 distribute UDP traffic from h1 to h4 across ports 2 and 3 with weights 70 and 30.',
    'group_disjoint': 'On switch s1 distribute UDP traffic from h2 to h3 across ports 2 and 3 with weights 70 and 30.',
}


def http(path, method='GET', body=None, *, key=None, expected=None, requester=REQUESTER, timeout=330):
    headers = {'Content-Type': 'application/json', 'X-Client-Id': requester}
    if key:
        headers['Idempotency-Key'] = key
    req = Request(BASE + path, method=method, headers=headers,
                  data=json.dumps(body).encode() if body is not None else None)
    try:
        with urlopen(req, timeout=timeout) as response:
            result = json.load(response)
            if expected is not None:
                require(response.status == expected, f'expected HTTP {expected}, received {response.status}')
            return result
    except HTTPError as exc:
        text = exc.read().decode()
        if expected == exc.code:
            return json.loads(text)
        raise RuntimeError(f'{method} {path}: HTTP {exc.code}: {text}') from exc


def workflow(row, suffix='', method='GET', body=None, **kw):
    return http('/workflows/intents/' + row['intent_id'] + suffix, method, body, **kw)


def prepare(text, mode='human_approval'):
    print(f'\n[INPUT] {text}', flush=True)
    key = uuid4().hex
    body = {'text': text, 'network_id': 'diamond', 'execution_mode': mode}
    row = http('/workflows/intents', 'POST', body, key=key, expected=201)
    repeat = http('/workflows/intents', 'POST', body, key=key, expected=201)
    require(repeat['intent_id'] == row['intent_id'], 'workflow create not idempotent')
    print(f'[OK] Intent registered: {row["intent_id"]}', flush=True)
    row = workflow(row, '/prepare', 'POST')
    print(f'[INFO] {row["status"]} {row.get("capability")} {row.get("error_code")}', flush=True)
    return row


def exact_candidate(row, case):
    require(row['status'] == 'awaiting_approval', f'candidate not ready: {row}')
    c = workflow(row, '/candidate')
    p = c['definition']
    require(p['metadata']['intent_id'] == row['intent_id'] and p['policy']['id'] is None, 'invalid candidate identity')
    require(p['scope']['network_id'] == 'diamond', 'wrong network')
    require(c['candidate_hash'] == row['candidate_hash'], 'candidate hash disagreement')
    if case == 'firewall':
        m = p['match']
        require(p['policy']['type'] == 'firewall' and p['scope']['switches'] == ['101','102','103','104'] and
            m['source']['value'] == '10.6.0.1/32' and m['destination']['value'] == '10.6.0.2/32' and
            m['direction'] == 'unidirectional' and m['protocol'] == 'tcp' and m['source_ports'] is None and
            m['destination_ports'] == [443] and p['action']['type'] == 'deny', 'unexpected firewall semantics')
    elif case == 'switch':
        require(p['policy']['type'] == 'rate_limit' and p['proposal']['target_type'] == 'switch' and
                p['proposal']['switch'] == 's1' and p['proposal']['rate_kbps'] == 10000 and p['proposal']['match'] is None,
                'unexpected switch meter semantics')
    else:
        spec = p['proposal']; m = spec['match']
        expected_hosts = ('h2','h3') if case == 'group_disjoint' else ('h1','h4')
        require((m['source'],m['destination']) == expected_hosts and m['direction'] == 'unidirectional' and
                m['protocol'] == 'udp' and m['source_ports'] is None and m['destination_ports'] is None and
                p['scope']['switches'] == ['101'], 'unexpected flow semantics')
        if case == 'rate':
            require(p['policy']['type'] == 'rate_limit' and spec['target_type'] == 'flow' and spec['rate_kbps'] == 5000,
                    'unexpected flow rate')
        else:
            require(p['policy']['type'] == 'load_profile' and spec['switch'] == 's1' and
                    spec['port_weights'] == [{'port':2,'weight':70},{'port':3,'weight':30}], 'unexpected weights')
    print('[OK] Candidate exact semantics and metadata verified', flush=True)
    return c


def deploy(row, case):
    c = exact_candidate(row, case)
    require(row['policy_id'] is None and row['operation_id'] is None, 'preapproval write occurred')
    body = {'candidate_hash': c['candidate_hash']}
    accepted = workflow(row, '/approve', 'POST', body)
    require(accepted['operation_id'], f'submission not accepted: {accepted}')
    again = workflow(row, '/approve', 'POST', body)
    require(again['operation_id'] == accepted['operation_id'], 'approval replay duplicated operation')
    print(f'[OK] Approved: policy={accepted["policy_id"]} operation={accepted["operation_id"]}', flush=True)
    end = time.monotonic() + 600
    seen, last = set(), None
    while time.monotonic() < end:
        for e in workflow(row, '/events'):
            if e['id'] not in seen:
                print(f'[{e["level"]}] {e["code"]}', flush=True); seen.add(e['id'])
        current = workflow(row)
        if current['status'] != last:
            last = current['status']; print(f'[INFO] {last}', flush=True)
        if last == 'succeeded' and current.get('airflow_run_id'):
            p = require_sync(current['policy_id'])
            expected = {**c['definition'], 'policy': {**c['definition']['policy'], 'id': p['id']}}
            require(p['definition'] == expected and p['desired_revision_id'] == current['revision_id'], 'deployed definition differs from approval')
            return current['policy_id']
        if last in ('failed','blocked','rejected','unresolved'):
            raise RuntimeError(f'Workflow {row["intent_id"]}: {current}; inspect, do not replay')
        time.sleep(2)
    raise RuntimeError(f'Workflow {row["intent_id"]} still running; inspect before manual action')


def cleanup(pid):
    command('/policies/' + pid, 'DELETE')
    require_sync(pid, 'deleted')
    print('[OK] Cleanup verified: ' + pid, flush=True)


# Test TCP on the exact matched port; separate control port must remain reachable.
TCP_PROBE = r'''
import sys, subprocess, json, select
sys.path.insert(0, '/app')
from labs.traffic_probe import validate_session
s=validate_session(int(sys.argv[1])); port=int(sys.argv[2])
server_code="import socket,sys;s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('10.6.0.2',int(sys.argv[1])));s.listen(1);print('READY',flush=True);s.settimeout(8);c,a=s.accept();c.sendall(b'LLNET');c.close();s.close()"
client_code="import socket,sys;s=socket.socket();s.settimeout(2);s.connect(('10.6.0.2',int(sys.argv[1])));assert s.makefile('rb').read(5)==b'LLNET';s.close()"
server=subprocess.Popen(['mnexec','-a',str(s['hosts']['h2']['pid']),'python3','-c',server_code,str(port)],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
try:
    if not select.select([server.stdout],[],[],4)[0] or server.stdout.readline().strip()!='READY': raise RuntimeError('TCP test server not ready')
    cp=subprocess.run(['mnexec','-a',str(s['hosts']['h1']['pid']),'python3','-c',client_code,str(port)],capture_output=True,text=True,timeout=5)
    if cp.returncode and 'TimeoutError' not in cp.stderr: raise RuntimeError(cp.stderr)
    print(json.dumps({'reachable':cp.returncode==0}))
finally:
    if server.poll() is None: server.terminate()
    try: server.wait(timeout=3)
    except subprocess.TimeoutExpired: server.kill(); server.wait()
'''


def tcp(plan, port, expected):
    result = json.loads(run((*MININET, 'python3', '-c', TCP_PROBE, str(plan['epoch']), str(port))))
    require(result['reachable'] is expected, f'TCP port {port} expected reachable={expected}, got {result}')
    print(f'[OK] TCP {port}: reachable={expected}', flush=True)


def run_case(case):
    plan = {'epoch': epoch()}
    pid = None
    try:
        if case == 'firewall':
            tcp(plan, 443, True); tcp(plan, 444, True)
        else:
            port = {'rate':5206,'switch':5210,'group':5214}[case]
            before = probe(plan, case, port, 'Before')
            verify_baseline(case, before)
        row = prepare(PROMPTS[case]); pid = deploy(row, case)
        if case == 'firewall':
            tcp(plan, 443, False); tcp(plan, 444, True)
        else:
            res = committed_resource(pid)
            require(resource_present(res['kind'], res['resource_id']), 'owned resource absent in OVS')
            initial = counters(res)
            during = probe(plan, case, port + 1, 'During')
            control = probe(plan, 'control', port + 3, 'Unmatched traffic') if case == 'rate' else None
            final = counters(res)
        cleanup(pid)
        if case == 'firewall':
            tcp(plan, 443, True)
        else:
            require(not resource_present(res['kind'], res['resource_id']), 'resource remains after delete')
            after = probe(plan, case, port + 2, 'After')
            verify_traffic(case, before, during, after, initial, final, control)
        print('PASS: language-to-network ' + case, flush=True)
    except Exception:
        if pid:
            print(f'Inspect policy {pid}; no blind cleanup after failed assertion.', flush=True)
        raise


def negative():
    before = {p['id'] for p in http('/policies')}
    for text, expected in [('Block UDP and throttle bandwidth to 5 Mbps.', 'unsupported'),
                           ('Generate a synthetic network workload.', 'unsupported'),
                           ('Make the network better.', 'needs_clarification'),
                           ('Throttle UDP traffic from h1 to h4.', 'needs_clarification'),
                           ('Distribute h1 to h4 traffic on s1 across ports 2 and 3.', 'needs_clarification')]:
        row = prepare(text)
        require(row['status'] == expected and not row['candidate_id'] and not row['operation_id'], f'nonready mismatch: {row}')
    auto = prepare(PROMPTS['rate'], 'full_automation')
    require(auto['status'] == 'blocked' and auto['error_code'] == 'DIGITAL_TWIN_REQUIRED' and not auto['operation_id'], 'automation was not fail-closed')
    workflow(auto, '/approve', 'POST', {'candidate_hash': auto['candidate_hash']}, expected=409)
    row = prepare(PROMPTS['rate']); c = exact_candidate(row, 'rate')
    wrong = '0' * 64 if c['candidate_hash'] != '0' * 64 else '1' * 64
    workflow(row, '/approve', 'POST', {'candidate_hash': wrong}, expected=409)
    workflow(row, '/approve', 'POST', {'candidate_hash': c['candidate_hash']}, requester='unrelated-smoke', expected=404)
    cancelled = workflow(row, '/reject', 'POST', {'candidate_hash': c['candidate_hash']})
    require(cancelled['status'] == 'cancelled' and not cancelled['operation_id'], 'rejected candidate deployed')
    workflow(row, '/approve', 'POST', {'candidate_hash': c['candidate_hash']}, expected=409)
    require({p['id'] for p in http('/policies')} == before, 'nonready/rejected workflow created policy rows')
    print('PASS: no policy rows for negative, cancelled and autonomous-blocked requests', flush=True)


def coexist():
    pids = []
    for case in ('rate','group_disjoint','firewall'):
        row = prepare(PROMPTS[case]); pids.append(deploy(row, case))
    for pid in pids:
        require_sync(pid)
    overlapping = prepare(PROMPTS['rate']); c = exact_candidate(overlapping, 'rate')
    blocked = workflow(overlapping, '/approve', 'POST', {'candidate_hash':c['candidate_hash']})
    require(blocked['status'] == 'blocked' and blocked['error_code'] == 'POLICY_SUBMISSION_REJECTED' and not blocked['operation_id'], 'overlap not rejected')
    for pid in reversed(pids):
        cleanup(pid)
    print('PASS: coexisting independent intents and conflict rejection', flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('case', choices=('firewall','rate','switch','group','negative','coexist','all'), default='all', nargs='?')
    p.add_argument('--confirm-isolated-lab', action='store_true')
    args = p.parse_args()
    if not args.confirm_isolated_lab:
        p.error('explicit isolated-lab confirmation required')
    status = http('/workflows/status')
    require(status['safety_mode'] == 'lab' and status['switches'] == [101,102,103,104], 'expected isolated Diamond and lab mode')
    active = [r['id'] for r in http('/policies') if r['desired_state'] == 'enabled' or r['applied_state'] == 'unknown' and r['status'] not in ('failed','deleted')]
    require(not active, 'lab not clean; inspect policies: ' + str(active))
    try:
        for case in ('firewall','rate','switch','group','negative','coexist') if args.case == 'all' else (args.case,):
            if case == 'negative': negative()
            elif case == 'coexist': coexist()
            else: run_case(case)
    except (RuntimeError, ValueError, KeyError, OSError) as exc:
        print('FAIL: ' + str(exc), flush=True)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
