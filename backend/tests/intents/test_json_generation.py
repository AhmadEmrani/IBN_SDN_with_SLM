"""Stop-delimited transport and strict output-validation regression tests."""
import json
import unittest

import httpx
from fastapi import HTTPException

from app.intents.orchestrator.orchestrator_service import (
    _generate, _parse_model_json, _validate_result,
)
from app.paths import REPOSITORY_ROOT


RATE = {
    'contract_version': '1.0', 'status': 'ready', 'capability': 'rate_limit',
    'proposal': {'target_type': 'flow', 'switch': None, 'direction': 'ingress',
                 'rate_kbps': 5000, 'match': {'source': 'h1', 'destination': 'h4',
                 'direction': 'unidirectional', 'protocol': 'udp',
                 'source_ports': None, 'destination_ports': None}},
    'clarification': None, 'reason_code': None,
}


class JsonGenerationTests(unittest.IsolatedAsyncioTestCase):
    async def generate(self, raw, *, status=200, finish='stop', emulate_stop=False):
        calls = []
        messages = [{'role': 'system', 'content': 'Return one JSON object.'},
                    {'role': 'user', 'content': 'Limit UDP from h1 to h4 to 5 Mbps.'}]

        def handler(request):
            calls.append(request)
            self.assertEqual(request.url.path, '/v1/chat/completions')
            payload = json.loads(request.content)
            self.assertNotIn('response_format', payload)
            self.assertEqual(payload['stop'], ['\nNote:'])
            self.assertEqual(payload['messages'], messages)
            self.assertEqual(payload['temperature'], 0)
            self.assertEqual(payload['max_tokens'], 1024)
            self.assertFalse(payload['stream'])
            # Only tests the expected server-side stop behavior; no real model here.
            content = raw.split(payload['stop'][0], 1)[0] if emulate_stop else raw
            return httpx.Response(status, json={'choices': [
                {'message': {'content': content}, 'finish_reason': finish}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            try:
                return await _generate(messages, client)
            finally:
                self.assertEqual(len(calls), 1, 'No hidden retry')

    async def test_reported_rate_json_without_note(self):
        result = _parse_model_json(await self.generate(json.dumps(RATE)))
        _validate_result(result, 'rate_limit')
        self.assertEqual(result, RATE)

    async def test_reported_note_is_still_rejected(self):
        raw = json.dumps(RATE) + '\n\n\nNote: In the proposal, "switch" is set to null.'
        with self.assertRaises(HTTPException) as caught:
            _parse_model_json(await self.generate(raw))
        self.assertEqual(caught.exception.detail['code'], 'invalid_model_json')

    async def test_observed_note_stopped_by_server(self):
        raw = json.dumps(RATE) + '\n\n\nNote: In the proposal, "switch" is set to null.'
        result = _parse_model_json(await self.generate(raw, emulate_stop=True))
        _validate_result(result, 'rate_limit')
        self.assertEqual(result, RATE)

    async def test_second_object_before_note_still_rejected(self):
        raw = json.dumps(RATE) + '\n{}\nNote: explanation'
        with self.assertRaises(HTTPException) as caught:
            _parse_model_json(await self.generate(raw, emulate_stop=True))
        self.assertEqual(caught.exception.detail['code'], 'invalid_model_json')

    async def test_incomplete_object_before_note_still_rejected(self):
        raw = json.dumps(RATE)[:-1] + '\nNote: explanation'
        with self.assertRaises(HTTPException) as caught:
            _parse_model_json(await self.generate(raw, emulate_stop=True))
        self.assertEqual(caught.exception.detail['code'], 'invalid_model_json')

    async def test_escaped_note_in_json_string_is_not_a_stop(self):
        expected = dict(RATE, status='needs_clarification', proposal=None,
                        clarification='Which rate?\nNote: specify kbps.', reason_code='missing_rate')
        result = _parse_model_json(await self.generate(json.dumps(expected), emulate_stop=True))
        _validate_result(result, 'rate_limit')
        self.assertEqual(result, expected)

    async def test_pretty_printed_json_is_not_cut(self):
        result = _parse_model_json(await self.generate(json.dumps(RATE, indent=2)))
        self.assertEqual(result, RATE)

    async def test_multiple_objects_still_rejected(self):
        with self.assertRaises(HTTPException) as caught:
            _parse_model_json(await self.generate(json.dumps(RATE) + '\n{}'))
        self.assertEqual(caught.exception.detail['code'], 'invalid_model_json')

    async def test_server_rejection_does_not_fall_back(self):
        with self.assertRaises(HTTPException) as caught:
            await self.generate('', status=400)
        self.assertEqual(caught.exception.detail['code'], 'phi_unavailable_or_invalid')

    async def test_truncation_still_rejected(self):
        with self.assertRaises(HTTPException) as caught:
            await self.generate(json.dumps(RATE), finish='length')
        self.assertEqual(caught.exception.detail['code'], 'phi_output_truncated')

    async def test_duplicate_keys_and_nonstandard_constants_still_rejected(self):
        for raw in ('{"x":1,"x":2}', '{"x":NaN}', '{"x":Infinity}'):
            with self.subTest(raw=raw), self.assertRaises(HTTPException) as caught:
                _parse_model_json(await self.generate(raw))
            self.assertEqual(caught.exception.detail['code'], 'invalid_model_json')

    async def test_syntax_valid_wrong_schema_still_rejected(self):
        result = _parse_model_json(await self.generate('{"status":"ready"}'))
        with self.assertRaises(HTTPException) as caught:
            _validate_result(result, 'rate_limit')
        self.assertEqual(caught.exception.detail['code'], 'model_contract_violation')

    async def test_contract_examples_preserve_ready_and_clarification(self):
        for capability in ('rate_limit', 'load_profile'):
            path = REPOSITORY_ROOT / 'data/intents/corpora' / f'{capability}.jsonl'
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            for row in rows:
                expected = row['expected_model_result']
                with self.subTest(example=row['example_id']):
                    result = _parse_model_json(await self.generate(json.dumps(expected)))
                    _validate_result(result, capability)
                    self.assertEqual(result, expected)
