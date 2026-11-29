"""Bind preview compilation to the exact topology supported by current compilers."""
from app.capabilities.lab_topology import DPIDS, HOSTS, PORTS, LINKS, LINK_RATE_KBPS

NETWORK_ID = 'diamond'


def expected_context() -> dict:
    return {'network_id': NETWORK_ID, 'fixture_only': True,
            'hosts': {name: value[2] + '/32' for name, value in HOSTS.items()},
            'switches': dict(DPIDS), 'ports': {name: list(value) for name, value in PORTS.items()},
            'host_attachments': {name: list(value[:2]) for name, value in HOSTS.items()},
            'links': [list(link) for link in LINKS], 'link_rate_kbps': LINK_RATE_KBPS}


def require_diamond(context: dict, network_id: str, allow_fixture: bool) -> None:
    if network_id != NETWORK_ID or allow_fixture is not True or context != expected_context():
        raise ValueError('diamond_fixture_mismatch')
