"""Translate only a validated, inert preview. Recompile, never deploy its IDs."""
from copy import deepcopy
from ipaddress import ip_network
from app.capabilities.lab_topology import DPIDS, HOSTS, host
from app.policy.domain.policy_contract import parse_policy, compile_definition


def convert(response: dict, network_id: str, intent_id: str) -> dict:
    if (response.get('status') != 'ready' or response.get('model_validated') is not True
            or response.get('preview_validated') is not True or response.get('deployment') != 'not_requested'
            or response.get('result_source') != 'phi' or response.get('context_source') != 'lab_fixture'):
        raise ValueError('preview_not_validated')
    artifact = response['preview']
    cap = response['capability']
    model = response['model_result']
    if (artifact['network_id'] != network_id or artifact['capability'] != cap
            or artifact['preview_only'] is not True or artifact['identifiers'] != 'placeholders'
            or model['capability'] != cap or model['status'] != 'ready'):
        raise ValueError('preview_identity_mismatch')
    if cap == 'firewall':
        body = deepcopy(artifact['policy'])
        if body != response.get('policy') or body['scope']['network_id'] != network_id:
            raise ValueError('firewall_preview_mismatch')
        expected = ['1'] if network_id == 'lab' else [str(dpid) for dpid in DPIDS.values()]
        if body['scope']['switches'] != expected:
            raise ValueError('firewall_scope_mismatch')
        proposal = model['proposal']
        inventory = ({name: '10.0.0.' + name[1:] for name in ('h1', 'h2', 'h3')}
                     if network_id == 'lab' else {name: value[2] for name, value in HOSTS.items()})
        for field in ('source', 'destination'):
            endpoint = proposal[field]
            address = '0.0.0.0/0' if endpoint == 'any' else inventory.get(endpoint, endpoint)
            if str(ip_network(address, strict=False)) != body['match'][field]['value']:
                raise ValueError('firewall_endpoint_mismatch')
        if (any(body['match'][field] != proposal[field] for field in
                ('direction', 'protocol', 'source_ports', 'destination_ports'))
                or proposal['action'] != 'deny' or body['action']['type'] != 'deny'):
            raise ValueError('firewall_proposal_mismatch')
    elif cap in ('rate_limit', 'load_profile') and network_id == 'diamond':
        spec = artifact['spec']
        if spec != model['proposal']:
            raise ValueError('proposal_preview_mismatch')
        switch = spec['switch'] or host(spec['match']['source'])[0]
        body = {'schema_version': '1.0', 'policy': {'type': cap, 'name': f'Intent {intent_id}'},
                'scope': {'network_id': network_id, 'switches': [str(DPIDS[switch])]},
                'proposal': spec}
    else:
        raise ValueError('unsupported_capability_network')
    body['policy'].update(id=None, name=f'Intent {intent_id}')
    body['metadata'] = {'source': 'intent_converter', 'intent_id': intent_id}
    policy = parse_policy(body)
    if policy.policy.type != cap:
        raise ValueError('capability_mismatch')
    resource, flows = compile_definition(policy, 1)
    if flows != artifact['compiled_flows'] or flows != response['compiled_flows']:
        raise ValueError('preview_compiler_mismatch')
    if resource and resource['spec'] != artifact[resource['kind']]:
        raise ValueError('resource_preview_mismatch')
    return policy.model_dump(mode='json')
