"""Versioned model contracts. No model, inventory or actuation dependencies."""
import json
from pathlib import Path
from jsonschema import Draft202012Validator
from app.paths import REPOSITORY_ROOT

SCHEMA = REPOSITORY_ROOT / 'contracts/intent-v1/model-result.schema.json'


def schema_for(capability: str, path: Path = SCHEMA) -> dict:
    schema = json.loads(path.read_text(encoding='utf-8'))
    branches = []
    for branch in schema['oneOf']:
        props = branch['properties']
        if props['status'].get('const') == 'ready':
            if props['capability'].get('const') == capability:
                branches.append(branch)
        else:
            props['capability'] = {'enum': [capability, None]}
            branches.append(branch)
    if len(branches) != 3:
        raise ValueError('invalid capability schema')
    schema['oneOf'] = branches
    return schema


def validate_result(result: dict, capability: str, path: Path = SCHEMA) -> None:
    # Validate the full envelope first, then assert the selected capability.
    schema = json.loads(path.read_text(encoding='utf-8'))
    if not Draft202012Validator(schema).is_valid(result):
        raise ValueError('model_contract_violation')
    if result['capability'] != capability and not (
        result['status'] != 'ready' and result['capability'] is None
    ):
        raise ValueError('capability_mismatch')
