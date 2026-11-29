"""Regression for incomplete intents using actual reported Phi output and mock HTTP."""
import copy
import json
import unittest

import httpx
from fastapi import HTTPException

from app.intents.contracts import schema_for
from app.intents.orchestrator.dry_run_service import execute_dry_run
from app.intents.orchestrator.orchestrator_service import translate
from app.intents.orchestrator.requests import DryRunRequest, TranslateRequest
from app.intents.parameter_guard import missing_parameter
from app.paths import REPOSITORY_ROOT


def records(capability):
    path = REPOSITORY_ROOT / 'data/intents/corpora' / f'{capability}.jsonl'
    return [json.loads(line) for line in path.read_text().splitlines()]


RATE_TEXT = 'Throttle UDP traffic from h1 to h4.'
LOAD_TEXT = 'Distribute h1 to h4 traffic on s1 across ports 2 and 3.'
RATE_BAD = {
    'contract_version': '1.0', 'status': 'ready', 'capability': 'rate_limit',
    'proposal': {'target_type': 'flow', 'switch': None, 'direction': 'ingress',
                 'rate_kbps': None, 'match': {'source': 'h1', 'destination': 'h4',
                 'direction': 'unidirectional', 'protocol': 'udp',
                 'source_ports': None, 'destination_ports': None}},
    'clarification': None, 'reason_code': 'missing_rate',
}
LOAD_BAD = {
    'contract_version': '1.0', 'status': 'ready', 'capability': 'load_profile',
    'proposal': {'switch': 's1', 'match': {'source': '*', 'destination': '*',
                 'direction': 'unidirectional', 'protocol': 'any',
                 'source_ports': [2, 3], 'destination_ports': None},
                 'port_weights': [{'port': 2, 'weight': 1}, {'port': 3, 'weight': 1}]},
    'clarification': None, 'reason_code': None,
}


class MissingEvidenceTests(unittest.TestCase):
    def test_bare_rate_requests(self):
        for text in (RATE_TEXT, 'Please cap incoming IPv4 traffic on switch s2.',
                     'Limit TCP from h2 to h3 destination port 443.',
                     'Throttle ICMP from h4 to h1.'):
            with self.subTest(text=text):
                self.assertEqual(missing_parameter(text, 'rate_limit').reason_code, 'missing_rate')

    def test_bare_weight_requests(self):
        for text in (LOAD_TEXT, 'On s4 steer TCP h3 to h2 through ports 3, 2.',
                     'Split UDP from h2 to h4 on s1 via port 2 and port 3.'):
            with self.subTest(text=text):
                self.assertEqual(missing_parameter(text, 'load_profile').reason_code, 'missing_weights')

    def test_numeric_and_word_rates_are_not_assumed_missing(self):
        for text in ('Limit UDP from h1 to h4 to 5 Mbps.', 'Throttle h1 to h4 at five Mbps.',
                     'Cap h1 to h4 at 0.05 Gbps.', 'Set rate on s1 to half the link rate.',
                     'Limit TCP from h1 to h4 destination port 443 at 100 kbps.'):
            with self.subTest(text=text):
                self.assertIsNone(missing_parameter(text, 'rate_limit'))

    def test_explicit_weights_not_missing(self):
        for suffix in (' equally.', ' in a 3:1 ratio.', ' with weights 70 and 30.',
                       ' with weights two and three.', ' 50% each.', ' evenly.'):
            with self.subTest(suffix=suffix):
                self.assertIsNone(missing_parameter(LOAD_TEXT.rstrip('.') + suffix, 'load_profile'))

    def test_complex_or_invalid_requests_left_to_model(self):
        for cap, text in (
            ('rate_limit', 'Limit h1 to h4 every evening.'),
            ('rate_limit', 'Limit IPv6 traffic on s1.'),
            ('rate_limit', 'Throttle outgoing traffic on s1.'),
            ('rate_limit', 'Limit h9 to h4.'),
            ('rate_limit', 'Throttle h1 to h4 on s4.'),
            ('rate_limit', 'Limit h1 to h4 both directions.'),
            ('load_profile', 'Split h1 to h2 on s1 across ports 2 and 3.'),
            ('load_profile', 'Split h1 to h4 on s2 across ports 2 and 3.'),
            ('load_profile', 'Split h1 to h4 on s1 across ports 2 and 2.'),
            ('load_profile', 'Automatically distribute h1 to h4 on s1 across ports 2 and 3.'),
            ('load_profile', 'Split h1 to h4 on s1 across ports 2 and 3 in both directions.'),
            ('firewall', 'Block h1 to h4.'),
        ):
            with self.subTest(text=text):
                self.assertIsNone(missing_parameter(text, cap))

    def test_all_existing_corpus_examples_remain_compatible(self):
        for cap in ('rate_limit', 'load_profile'):
            for row in records(cap):
                text = row['request']['text']
                result = row['expected_model_result']
                missing = missing_parameter(text, cap)
                with self.subTest(id=row['example_id']):
                    if missing is not None:
                        self.assertEqual(result['status'], 'needs_clarification')
                        self.assertEqual(result['reason_code'], missing.reason_code)


class ClarificationIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def run_case(self, cap, text, output, *, status=200, finish='stop', auto=False):
        rows = records(cap)
        chosen = [rows[10], rows[0], rows[1]]
        messages = [{'role': 'system', 'content': 'Rules.\n\nOutput schema (JSON):\n' + json.dumps(schema_for(cap))}]
        for row in chosen:
            messages.extend([{'role': 'user', 'content': row['request']['text']},
                             {'role': 'assistant', 'content': json.dumps(row['expected_model_result'])}])
        messages.append({'role': 'user', 'content': text})
        calls = []

        def handler(request):
            calls.append(request.url.path)
            if request.url.path == '/v1/route-candidates':
                return httpx.Response(200, json={'routing_status': 'selected', 'capability': cap, 'supported': True})
            if request.url.path == '/v1/prepare':
                return httpx.Response(200, json={'capability': cap, 'messages': messages,
                                               'retrieved_example_ids': [r['example_id'] for r in chosen]})
            if request.url.path == '/v1/chat/completions':
                prompt = json.loads(request.content)['messages']
                self.assertEqual(prompt[-1]['content'], text)
                self.assertEqual(prompt[-3]['content'], chosen[0]['request']['text'])
                self.assertEqual(json.loads(prompt[-2]['content']), chosen[0]['expected_model_result'])
                return httpx.Response(status, json={'choices': [{'message': {'content': output if isinstance(output, str) else json.dumps(output)}, 'finish_reason': finish}]})
            self.fail(f'Unexpected request {request.url}')

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await execute_dry_run(
                DryRunRequest(text=text, capability=None if auto else cap, network_id='diamond'), client,
                translate_fn=translate, context_fn=lambda _: self.fail('non-ready must not read context'))
        self.assertEqual(calls, (['/v1/route-candidates'] if auto else []) + ['/v1/prepare', '/v1/chat/completions'])
        self.assertEqual(result['retrieved_example_ids'], [r['example_id'] for r in reversed(chosen)])
        self.assertFalse(result['preview_validated'])
        self.assertIsNone(result['preview'])
        self.assertIsNone(result['policy'])
        self.assertEqual(result['compiled_flows'], [])
        self.assertEqual(result['deployment'], 'not_requested')
        return result

    async def test_reported_rate_failure(self):
        result = await self.run_case('rate_limit', RATE_TEXT, RATE_BAD, auto=True)
        self.assertEqual(result['reason_code'], 'missing_rate')
        self.assertEqual(result['status'], 'needs_clarification')
        self.assertEqual(result['result_source'], 'parameter_guard')
        self.assertEqual(result['model_rejection_code'], 'model_contract_violation')
        self.assertFalse(result['model_validated'])
        self.assertIsNone(result['model_result'])

    async def test_reported_group_failure(self):
        result = await self.run_case('load_profile', LOAD_TEXT, LOAD_BAD)
        self.assertEqual(result['reason_code'], 'missing_weights')
        self.assertEqual(result['result_source'], 'parameter_guard')
        self.assertEqual(result['model_rejection_code'], 'model_contract_violation')
        self.assertFalse(result['model_validated'])
        self.assertIsNone(result['model_result'])

    async def test_schema_valid_invented_rate_is_refused(self):
        output = records('rate_limit')[0]['expected_model_result']
        result = await self.run_case('rate_limit', RATE_TEXT, output)
        self.assertEqual(result['model_rejection_code'], 'missing_parameter_evidence')
        self.assertEqual(result['reason_code'], 'missing_rate')
        self.assertFalse(result['model_validated'])

    async def test_schema_valid_invented_weights_are_refused(self):
        output = copy.deepcopy(records('load_profile')[0]['expected_model_result'])
        output['proposal']['port_weights'] = [{'port': 2, 'weight': 1}, {'port': 3, 'weight': 1}]
        result = await self.run_case('load_profile', LOAD_TEXT, output)
        self.assertEqual(result['model_rejection_code'], 'missing_parameter_evidence')
        self.assertEqual(result['reason_code'], 'missing_weights')

    async def test_valid_model_clarification_keeps_provenance(self):
        output = records('rate_limit')[10]['expected_model_result']
        result = await self.run_case('rate_limit', RATE_TEXT, output)
        self.assertEqual(result['result_source'], 'phi')
        self.assertTrue(result['model_validated'])
        self.assertEqual(result['model_result'], output)
        self.assertNotIn('model_rejection_code', result)

    async def test_bad_ready_with_supplied_value_still_rejected(self):
        with self.assertRaises(HTTPException) as caught:
            await self.run_case('rate_limit', 'Limit UDP from h1 to h4 to 5 Mbps.', RATE_BAD)
        self.assertEqual(caught.exception.detail['code'], 'model_contract_violation')

    async def test_wrong_capability_not_recovered(self):
        with self.assertRaises(HTTPException) as caught:
            await self.run_case('rate_limit', RATE_TEXT, records('load_profile')[0]['expected_model_result'])
        self.assertEqual(caught.exception.detail['code'], 'capability_mismatch')

    async def test_malformed_json_not_recovered(self):
        with self.assertRaises(HTTPException) as caught:
            await self.run_case('rate_limit', RATE_TEXT, '{not json')
        self.assertEqual(caught.exception.detail['code'], 'invalid_model_json')

    async def test_truncated_generation_not_recovered(self):
        with self.assertRaises(HTTPException) as caught:
            await self.run_case('rate_limit', RATE_TEXT, RATE_BAD, finish='length')
        self.assertEqual(caught.exception.detail['code'], 'phi_output_truncated')

    async def test_downstream_failure_not_recovered(self):
        with self.assertRaises(HTTPException) as caught:
            await self.run_case('rate_limit', RATE_TEXT, RATE_BAD, status=503)
        self.assertEqual(caught.exception.detail['code'], 'phi_unavailable_or_invalid')

    async def test_invalid_nonready_not_recovered(self):
        output = copy.deepcopy(records('rate_limit')[10]['expected_model_result'])
        output['clarification'] = None
        with self.assertRaises(HTTPException) as caught:
            await self.run_case('rate_limit', RATE_TEXT, output)
        self.assertEqual(caught.exception.detail['code'], 'model_contract_violation')
