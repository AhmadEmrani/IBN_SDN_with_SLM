"""Conservative missing-quantity evidence for simple, supported lab requests.

Not a natural-language translator. Unrecognized/complex phrasing is left to Phi
and the existing validator. No default rate, weights or executable spec is made.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from app.capabilities.lab_topology import DPIDS, HOSTS, host


@dataclass(frozen=True)
class MissingParameter:
    reason_code: str
    question: str


_HOST = re.compile(r'\bh\d+\b', re.I)
_SWITCH = re.compile(r'\bs\d+\b', re.I)
_PAIR = re.compile(r'\b(h\d+)\s+to\s+(h\d+)\b', re.I)
_RATE_ACTION = re.compile(r'\b(?:limit|throttle|cap|police|policing|rate limit)\b', re.I)
_LOAD_ACTION = re.compile(r'\b(?:distribute|split|steer|load balance|load profile)\b', re.I)
_TRANSPORT_PORT = re.compile(
    r'\b(?:source|destination)\s+ports?\s+\d+(?:(?:\s*,\s*|\s+and\s+)\d+)*\b', re.I)
_EGRESS_PAIR = re.compile(r'\bports?\s+(2|3)\s*(?:,|\band\b|&)\s*(?:port\s+)?(2|3)\b', re.I)
# These are only neutral words in a bare request. Anything else (numbers,
# amount references, conditions, constraints, unsupported modes, extra clauses)
# makes the absence check inconclusive rather than guessing its meaning.
_COMMON = frozenset('please the a all ipv4 tcp udp icmp traffic packets flow flows from to on at for of between and incoming ingress switch host hosts'.split())
_RATE_WORDS = _COMMON | frozenset('limit rate bandwidth throttle cap police policing set apply restrict aggregate both directions'.split())
_LOAD_WORDS = _COMMON | frozenset('distribute split steer load balance profile across through via over paths parallel egress ports port weights weight weighted use using with'.split())


def _only_words(text: str, allowed: frozenset[str]) -> bool:
    # Do not erase arbitrary punctuation, digits, percentages or expressions.
    if not re.fullmatch(r'[a-z\s.,!?-]*', text):
        return False
    return set(re.findall(r'[a-z]+', text)).issubset(allowed)


def missing_parameter(text: str, capability: str) -> MissingParameter | None:
    """Return missing evidence only for a recognized bare request; else None.

    None means unknown/not proven missing, not that all required fields exist.
    The caller still validates the complete model result for every other request.
    """
    if capability not in ('rate_limit', 'load_profile'):
        return None
    text = text.lower()
    hosts = _HOST.findall(text)
    switches = _SWITCH.findall(text)
    if any(h not in HOSTS for h in hosts) or any(s not in DPIDS for s in switches):
        return None
    if len(switches) > 1:
        return None
    pairs = _PAIR.findall(text)
    flow = (len(hosts) == 2 and len(pairs) == 1 and pairs[0][0] != pairs[0][1])
    if flow and switches and switches[0] != host(pairs[0][0])[0]:
        return None
    if capability == 'rate_limit':
        if not _RATE_ACTION.search(text) or not (flow or (not hosts and len(switches) == 1)):
            return None
        if flow and 'both directions' in text and host(pairs[0][0])[0] != host(pairs[0][1])[0]:
            return None
        remainder = _TRANSPORT_PORT.sub(' ', text)
        allowed = _RATE_WORDS
        missing = MissingParameter('missing_rate', 'What rate limit should be applied (for example, in Mbps)?')
    else:
        if not _LOAD_ACTION.search(text) or not flow or len(switches) != 1:
            return None
        if host(pairs[0][0])[0] == host(pairs[0][1])[0]:
            return None
        egress = list(_EGRESS_PAIR.finditer(text))
        if len(egress) != 1 or set(egress[0].groups()) != {'2', '3'}:
            return None
        remainder = _TRANSPORT_PORT.sub(' ', _EGRESS_PAIR.sub(' ', text))
        allowed = _LOAD_WORDS
        missing = MissingParameter('missing_weights', 'What weights should be assigned to ports 2 and 3?')
    remainder = _HOST.sub(' ', _SWITCH.sub(' ', remainder))
    remainder = re.sub(r'\bipv4\b', ' ', remainder)
    return missing if _only_words(remainder, allowed) else None
