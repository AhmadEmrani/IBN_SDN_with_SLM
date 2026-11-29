#!/usr/bin/env python3
"""Live BGE + Phi + typed preview smoke. No deployment, no reports on disk."""
import argparse
import json
from urllib.request import Request, urlopen
from urllib.error import HTTPError

BASE = 'http://127.0.0.1:8094'


def post(path, payload):
    req = Request(BASE + path, json.dumps(payload).encode(),
                  {'Content-Type': 'application/json'}, method='POST')
    try:
        with urlopen(req, timeout=240) as response:
            return json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f'{path}: HTTP {exc.code}: {exc.read().decode()}') from exc


def check_clarifications():
    for cap, text, reason in [
        ('rate_limit', 'Throttle UDP traffic from h1 to h4.', 'missing_rate'),
        ('load_profile', 'Distribute h1 to h4 traffic on s1 across ports 2 and 3.', 'missing_weights'),
    ]:
        result = post('/v1/intents/dry-run', {'text': text, 'capability': cap, 'network_id': 'diamond'})
        print(json.dumps(result, indent=2), flush=True)
        assert result['status'] == 'needs_clarification' and result['reason_code'] == reason, result
        assert result['preview'] is None and result['policy'] is None and not result['compiled_flows']
        assert result['deployment'] == 'not_requested' and result['context_source'] is None
        source = result.get('result_source')
        if source == 'phi':
            assert result['model_validated'] and result['model_result']['status'] == 'needs_clarification'
        elif source == 'parameter_guard':
            assert not result['model_validated'] and result['model_result'] is None
            assert result['model_rejection_code'] in ('model_contract_violation', 'model_proposal_invalid',
                                                       'missing_parameter_evidence')
        else:
            raise AssertionError(f'Unexpected clarification source: {source}')
        print('PASS: clarification', cap, 'source=', source, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--routing-only', action='store_true', help='Check every route without Phi inference')
    modes.add_argument('--clarification-only', action='store_true', help='Check incomplete requests without ready scenarios')
    args = parser.parse_args()
    if args.clarification_only:
        check_clarifications()
        return
    scenarios = [
        ('firewall', 'lab', 'Block TCP traffic from h1 to h2 on port 443.', None),
        ('rate_limit', 'diamond', 'Limit UDP traffic from h1 to h4 to 5 Mbps.', 5000),
        ('rate_limit', 'diamond', 'Limit incoming IPv4 traffic on switch s1 to 10 Mbps.', 10000),
        ('load_profile', 'diamond', 'On switch s1 distribute UDP traffic from h1 to h4 across ports 2 and 3 with weights 70 and 30.', None),
    ]
    abstentions = [('Block UDP and throttle bandwidth to 5 Mbps.', 'multiple'),
                   ('Generate a synthetic network workload.', 'unknown'),
                   ('Make the network better.', 'ambiguous')]
    routing_failures = []
    routing_cases = [(text, 'selected', cap) for cap, _, text, _ in scenarios]
    routing_cases.extend((text, status, None) for text, status in abstentions)
    for text, expected_status, expected_cap in routing_cases:
        route = post('/v1/intents/route', {'text': text})
        ok = (route['routing_status'] == expected_status and route['capability'] == expected_cap)
        print(f'{"PASS" if ok else "FAIL"}: {text}', flush=True)
        print(f'  expected={expected_status}/{expected_cap} actual={route["routing_status"]}/{route["capability"]}', flush=True)
        print(f'  scores={route.get("scores")} method={route.get("method")} reason={route.get("reason_code")}', flush=True)
        if not ok:
            routing_failures.append(text)
    if routing_failures:
        raise SystemExit(f'FAIL: {len(routing_failures)}/{len(routing_cases)} routing cases failed; no Phi calls')
    if args.routing_only:
        print('PASS: routing only; no Phi calls or network mutation')
        return
    for cap, network, text, rate in scenarios:
        # Auto routing exercises the exact production read-only pipeline.
        result = post('/v1/intents/dry-run', {'text': text, 'network_id': network, 'top_k': 3})
        print(json.dumps(result, indent=2), flush=True)
        assert result['status'] == 'ready' and result['preview_validated'], result
        assert result['deployment'] == 'not_requested' and result['context_source'] == 'lab_fixture'
        p = result['preview']
        assert p['capability'] == cap and p['preview_only'] is True and p['network_id'] == network
        assert p['identifiers'] == 'placeholders' and p['compiled_flows']
        if cap == 'firewall':
            assert p['policy']['match']['destination_ports'] == [443] and p['compiled_flows'][0]['actions'] == []
        elif cap == 'rate_limit':
            assert p['meter']['bands'][0]['rate'] == rate
            assert p['meter']['dpid'] == 101 and p['compiled_flows'][0]['actions'][0]['type'] == 'METER'
            assert result['policy'] is None
            if rate == 5000:
                assert p['spec']['match']['source'] == 'h1' and p['spec']['match']['destination'] == 'h4'
                assert p['spec']['match']['protocol'] == 'udp' and p['spec']['target_type'] == 'flow'
            else:
                assert p['spec']['target_type'] == 'switch' and p['spec']['match'] is None
        else:
            assert p['group']['type'] == 'SELECT' and p['group']['dpid'] == 101
            assert {x['actions'][0]['port']: x['weight'] for x in p['group']['buckets']} == {2: 70, 3: 30}
            assert p['spec']['match']['source'] == 'h1' and p['spec']['match']['destination'] == 'h4'
            assert p['spec']['match']['protocol'] == 'udp' and result['policy'] is None
        print('PASS:', cap, text, flush=True)
    for text, _ in abstentions:
        result = post('/v1/intents/dry-run', {'text': text, 'network_id': 'diamond'})
        assert result['preview'] is None and result['model_result'] is None, result
        print('PASS: abstained', text)
    check_clarifications()
    print('PASS: all capability previews; no network mutation requested')


if __name__ == '__main__':
    main()
