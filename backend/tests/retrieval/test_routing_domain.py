"""Out-of-domain routing regression; no model download."""
import math
import unittest
from unittest.mock import patch

from app.intents.guards import guard_labels, has_network_context
from app.intents.retrieval.service import QUERY_INSTRUCTION
from app.intents.routing.service import load_prototypes, route_intent


class RoutingDomainTests(unittest.TestCase):
    def legacy_encoder(self, texts):
        # Reproduce the historical test double's vectors, including the
        # identical vector for unlabelled queries and unlabelled prototypes.
        output = []
        for text in texts:
            labels = guard_labels(text)
            if 'firewall' in labels:
                output.append([1., 0., 0.])
            elif 'rate_limit' in labels:
                output.append([0., 1., 0.])
            elif 'load_profile' in labels:
                output.append([0., 0., 1.])
            else:
                output.append([.4, .4, .4])
        return output

    def test_legacy_unknown_regression(self):
        result = route_intent('What is the weather tomorrow?', encoder=self.legacy_encoder,
                              cache_path=None, min_score=.7, min_margin=.02)
        self.assertEqual(result['routing_status'], 'unknown')
        self.assertIsNone(result['capability'])
        self.assertFalse(result['supported'])

    def test_no_network_context_does_not_call_bge(self):
        for text in ('Tell me a joke', 'What time is it?', 'Translate this sentence'):
            with self.subTest(text=text):
                result = route_intent(text, encoder=lambda _: self.fail('encoder called'), cache_path=None)
                self.assertEqual(result['method'], 'domain_guard')
                self.assertEqual(result['reason_code'], 'out_of_scope')

    def test_context_is_not_itself_a_capability(self):
        self.assertTrue(has_network_context('Packets sent from h1 to h4'))
        self.assertFalse(guard_labels('Packets sent from h1 to h4'))
        self.assertTrue(has_network_context('Inspect 10.6.0.1'))
        self.assertFalse(has_network_context('A sunny day tomorrow'))

    def test_unlabelled_network_text_can_still_use_bge(self):
        lookup = {row['text']: row['result']['capability'] for row in load_prototypes()}
        scores = {'firewall': .55, 'rate_limit': .60, 'load_profile': .86}

        def encode(texts):
            return [[1., 0.] if t.startswith(QUERY_INSTRUCTION) else
                    [scores[lookup[t]], math.sqrt(1 - scores[lookup[t]] ** 2)] for t in texts]

        with patch('app.intents.routing.service.enabled_map', return_value=dict.fromkeys(scores, True)):
            result = route_intent('Use both uplinks for packets', encoder=encode, cache_path=None)
        self.assertEqual(result['capability'], 'load_profile')
        self.assertEqual(result['method'], 'bge_with_guards')

    def test_vague_and_multi_abstentions_unchanged(self):
        for text, expected in [('Make the network better', 'ambiguous'),
                               ('Deny TCP and throttle bandwidth', 'multiple'),
                               ('Generate a synthetic workload', 'unknown')]:
            with self.subTest(text=text):
                result = route_intent(text, encoder=lambda _: self.fail('encoder called'), cache_path=None)
                self.assertEqual(result['routing_status'], expected)
