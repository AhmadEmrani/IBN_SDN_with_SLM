"""Regression of guarded routing decisions using controlled cosine scores."""
import math
import unittest
from unittest.mock import patch

from app.intents.routing.service import route_intent, load_prototypes
from app.intents.retrieval.service import QUERY_INSTRUCTION


class GuardedRoutingTests(unittest.TestCase):
    def route(self, text, *, firewall, rate, load, enabled=None):
        scores = {'firewall': firewall, 'rate_limit': rate, 'load_profile': load}
        lookup = {row['text']: row['result']['capability'] for row in load_prototypes()}

        def encode(texts):
            vectors = []
            for value in texts:
                if value.startswith(QUERY_INSTRUCTION):
                    vectors.append([1., 0.])
                else:
                    score = scores[lookup[value]]
                    vectors.append([score, math.sqrt(1. - score ** 2)])
            return vectors

        with patch('app.intents.routing.service.enabled_map',
                   return_value=enabled if enabled is not None else dict.fromkeys(scores, True)):
            return route_intent(text, encoder=encode, cache_path=None)

    def test_observed_firewall_scores(self):
        result = self.route('Block TCP traffic from h1 to h2 on port 443.',
                            firewall=.690916, rate=.66112, load=.630864)
        self.assertEqual(result['routing_status'], 'selected')
        self.assertEqual(result['capability'], 'firewall')
        self.assertEqual(result['method'], 'bge_guarded_consensus')

    def test_same_rule_for_other_capabilities(self):
        for text, capability, scores in [
            ('Throttle UDP to 8 Mbps', 'rate_limit', (.60, .69, .64)),
            ('Distribute traffic by weights', 'load_profile', (.62, .61, .68)),
        ]:
            with self.subTest(capability=capability):
                result = self.route(text, firewall=scores[0], rate=scores[1], load=scores[2])
                self.assertEqual(result['capability'], capability)
                self.assertTrue(result['supported'])

    def test_low_score_still_abstains(self):
        result = self.route('Block traffic', firewall=.64, rate=.50, load=.48)
        self.assertEqual(result['routing_status'], 'unknown')

    def test_low_margin_still_abstains(self):
        result = self.route('Block traffic', firewall=.69, rate=.68, load=.50)
        self.assertEqual(result['routing_status'], 'unknown')

    def test_lexical_conflict_still_abstains(self):
        result = self.route('Block traffic', firewall=.68, rate=.72, load=.50)
        self.assertEqual(result['routing_status'], 'ambiguous')

    def test_no_lexical_signal_does_not_get_lower_floor(self):
        result = self.route('Some request', firewall=.69, rate=.55, load=.50)
        self.assertEqual(result['routing_status'], 'unknown')

    def test_disabled_capability_still_refused(self):
        result = self.route('Throttle traffic', firewall=.60, rate=.69, load=.50,
                            enabled={'firewall': True, 'rate_limit': False, 'load_profile': True})
        self.assertEqual(result['routing_status'], 'unsupported')
        self.assertFalse(result['supported'])

    def test_high_score_path_unchanged(self):
        result = self.route('Block traffic', firewall=.83, rate=.70, load=.50)
        self.assertEqual(result['method'], 'bge_with_guards')
        self.assertTrue(result['supported'])

    def test_mixed_and_workload_remain_rejected(self):
        for text, status in [('Block traffic and throttle bandwidth', 'multiple'),
                             ('Generate a synthetic workload', 'unknown')]:
            result = self.route(text, firewall=.90, rate=.90, load=.90)
            self.assertEqual(result['routing_status'], status)
            self.assertIsNone(result['capability'])
