"""Conservative lexical guardrails shared by explicit and semantic routing."""
import re

FIREWALL = re.compile(r'\b(block|deny|drop|reject|disallow|prevent|firewall|acl)\b', re.I)
RATE = re.compile(r'\b(throttl\w*|bandwidth|rate.limit\w*|qos|polic(?:e|er|ing)|shap\w*|throughput|\d+\s*(?:m|k|g)bps|bit\s*rate|cap)\b', re.I)
LOAD = re.compile(r'\b(load.profil\w*|load.balanc\w*|distribut\w*|split|steer\w*|multipath|weighted|weights?|select.group|traffic.splitting)\b', re.I)
VAGUE = re.compile(r'\b(optimi[sz]\w*|improv\w*|better|faster|performance)\b', re.I)
WORKLOAD = re.compile(r'\b(simulat\w*|emulat\w*|synthetic|workload|stress.test|load.test|traffic.generation|benchmark\w*|replay\w*|generate\s+traffic)\b', re.I)


# Domain evidence is a conservative prerequisite only for unlabelled semantic
# routing. It is not a classifier and never selects a capability by itself.
NETWORK_CONTEXT = re.compile(
    r"\b(?:networks?|traffic|packets?|flows?|switch(?:es)?|routers?|hosts?|"
    r"ports?|subnets?|links?|uplinks?|connections?|routes?|paths?|"
    r"tcp|udp|icmp|ipv[46]|sdn|openflow|ingress|egress|h[0-9]+|s[0-9]+)\b"
    r"|\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b", re.I)


def has_network_context(text: str) -> bool:
    return bool(NETWORK_CONTEXT.search(text))


def guard_labels(text: str) -> set[str]:
    return {name for name, pattern in (('firewall', FIREWALL), ('rate_limit', RATE),
                                       ('load_profile', LOAD)) if pattern.search(text)}


def abstention(text: str, capability: str | None = None) -> dict | None:
    labels = guard_labels(text)
    workload = bool(WORKLOAD.search(text))
    if len(labels) > 1 or (workload and labels):
        status, reason = 'multiple', 'multiple_intents'
    elif workload:
        status, reason = 'unknown', 'unsupported_workload'
    elif capability is not None and labels and capability not in labels:
        status, reason = 'ambiguous', 'routing_conflict'
    else:
        return None
    return {'routing_status': status, 'capability': None, 'supported': False,
            'reason_code': reason, 'scores': {}, 'method': 'explicit_guard'}
