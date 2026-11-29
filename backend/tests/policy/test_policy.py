import unittest

from pydantic import ValidationError

from app.capabilities.firewall.schema import PolicyInput
from app.capabilities.firewall.compiler import compile_policy
from app.policy.lifecycle.conflict_detector import potential_conflict


BASE = {
    "schema_version": "1.0",
    "policy": {
        "name": "block-1",
        "type": "firewall",
    },
    "scope": {
        "network_id": "mininet-lab",
        "switches": ["1"],
    },
    "match": {
        "source": {
            "type": "ipv4",
            "value": "10.0.0.1/32",
        },
        "destination": {
            "type": "ipv4",
            "value": "10.0.0.3/32",
        },
        "direction": "bidirectional",
        "protocol": "any",
    },
    "action": {"type": "deny"},
}


class PolicyTests(unittest.TestCase):

    def test_compile_bidirectional(self):
        flows = compile_policy(
            PolicyInput.model_validate(BASE),
            100,
        )

        self.assertEqual(len(flows), 2)

        for flow in flows:
            self.assertEqual(flow["actions"], [])
            self.assertEqual(flow["cookie"], 100)

    def test_reject_invalid_port_protocol(self):
        payload = {
            **BASE,
            "match": {
                **BASE["match"],
                "destination_ports": [80],
            },
        }

        with self.assertRaises(ValidationError):
            PolicyInput.model_validate(payload)

    def test_conflict_overlap(self):
        original = PolicyInput.model_validate(BASE)

        payload = {
            **BASE,
            "match": {
                **BASE["match"],
                "source": {
                    "type": "ipv4",
                    "value": "10.0.0.0/24",
                },
            },
        }

        candidate = PolicyInput.model_validate(payload)

        self.assertTrue(
            potential_conflict(original, candidate)
        )


if __name__ == "__main__":
    unittest.main()
