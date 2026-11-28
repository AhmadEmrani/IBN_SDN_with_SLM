#!/usr/bin/env python3
"""Console-only acceptance checks for isolated Diamond lab capabilities."""
import argparse
import json
import math
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
CLI = ('docker', 'compose', 'exec', '-T', 'policy-api', 'python', '-m', 'app.policy.cli.lab_capabilities')
MININET = ('docker', 'compose', 'exec', '-T', 'mininet-net')
CASES = {'rate': ('rate-flow', 5206), 'switch': ('rate-switch', 5210), 'group': ('load-profile', 5214)}


def run(args, payload=None):
    cp = subprocess.run(args, input=None if payload is None else json.dumps(payload),
                        text=True, capture_output=True, cwd=ROOT, check=False)
    if cp.returncode:
        raise RuntimeError(f'{" ".join(args)}: {cp.stderr.strip()} {cp.stdout.strip()}')
    return cp.stdout


def cli(command, payload, *flags):
    return json.loads(run((*CLI, command, *flags), payload))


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
    print(f'== {name} ==', flush=True)
    request = json.loads((ROOT / 'contracts/examples/capabilities' / f'{name}.json').read_text())
    plan = cli('plan', request)
    before = probe(plan, mode, port, 'Before')
    verify_baseline(mode, before)
    if baseline_only:
        print('PASS: baseline only; no network mutation', flush=True)
        return
    compiled = cli('compile', plan)
    kind = compiled['kind']
    rid = compiled['resource'][f'{kind}_id']
    require(not resource_present(kind, rid), 'resource already present before apply')
    # A plan is intentionally held only in memory. Print it if recovery is needed.
    applied = observed = during = control = None
    try:
        applied = cli('apply', plan, '--confirm-isolated-lab')
        require(applied['state'] == 'installed', 'apply not installed')
        require(resource_present(kind, rid), 'OVS resource not present after apply')
        during = probe(plan, mode, port+1, 'During')
        if mode == 'rate':
            control = probe(plan, 'control', port+3, 'Unmatched traffic')
        observed = cli('status', plan)
        require(observed['state'] == 'installed', 'resource drifted during test')
    finally:
        try:
            state = cli('status', plan)
            if state['state'] != 'absent':
                removed = cli('remove', plan, '--confirm-isolated-lab')
                require(removed['state'] == 'absent', 'remove not verified')
            require(not resource_present(kind, rid), 'OVS resource still present after remove')
            print('  Cleanup: verified absent', flush=True)
        except Exception:
            print('RECOVERY REQUIRED; inspect current topology; do not force-delete. Plan:', file=sys.stderr)
            print(json.dumps(plan), file=sys.stderr)
            raise
    after = probe(plan, mode, port+2, 'After')
    verify_traffic(mode, before, during, after, applied, observed, control)
    print(f'PASS: {name}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=(*CASES, 'all'), nargs='?', default='all')
    parser.add_argument('--baseline-only', action='store_true')
    args = parser.parse_args()
    try:
        for mode in CASES if args.mode == 'all' else (args.mode,):
            run_case(mode, args.baseline_only)
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f'FAIL: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
