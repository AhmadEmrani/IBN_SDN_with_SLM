"""Trusted catalog and per-capability corpus loading."""
from __future__ import annotations
import json
from pathlib import Path
from jsonschema import Draft202012Validator
from app.capabilities.registry import require_enabled, CapabilityUnavailable, CapabilityConfigurationError
from app.intents.contracts import schema_for
from app.paths import REPOSITORY_ROOT
ROOT = REPOSITORY_ROOT
SEEDS = ROOT / 'data/intents/stage5a/firewall-contract-seed.jsonl'
REGISTRY = ROOT / 'contracts/intent-v1/capabilities.json'
SCHEMA = ROOT / 'contracts/intent-v1/model-result.schema.json'
PROMPTS = ROOT / 'prompts/intents/v1'


class RetrievalError(ValueError):
    pass


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def capability_info(capability: str, registry_path: Path = REGISTRY) -> dict:
    try:
        return require_enabled(capability, path=registry_path)
    except (CapabilityUnavailable, CapabilityConfigurationError) as exc:
        raise RetrievalError(str(exc)) from exc


def asset_path(relative: str) -> Path:
    path = (ROOT / relative).resolve()
    if not path.is_relative_to(ROOT.resolve()):
        raise RetrievalError('invalid catalog asset path')
    return path


def load_corpus(path: Path | None = None, *, capability: str = 'firewall',
                registry_path: Path = REGISTRY) -> list[dict]:
    entry = capability_info(capability, registry_path)
    path = path if path is not None else asset_path(entry['corpus'])
    validator = Draft202012Validator(schema_for(capability))
    records = []
    seen = set()
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get('split') != 'contract_seed' or row.get('retrieval_eligible') is not True:
                continue
            response = row.get('expected_model_result', {})
            if response.get('capability') != capability or response.get('contract_version') != entry['backend_schema_version'] or row.get('language') != 'en':
                continue
            identifier = row.get('example_id')
            request = row.get('request', {})
            if not isinstance(identifier, str) or identifier in seen:
                raise RetrievalError(f'duplicate/invalid example ID at line {number}')
            if not isinstance(request.get('text'), str) or not request['text'].strip():
                raise RetrievalError(f'missing request.text at line {number}')
            if not validator.is_valid(response):
                raise RetrievalError(f'invalid example result at line {number}')
            seen.add(identifier)
            records.append({'id': identifier, 'text': request['text'], 'result': response})
    except (OSError, TypeError, AttributeError, KeyError, json.JSONDecodeError) as exc:
        raise RetrievalError('invalid corpus or unavailable assets') from exc
    if not records:
        raise RetrievalError('no eligible examples for ' + capability)
    return records
