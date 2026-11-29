"""Assemble capability-specific prompts from validated demonstrations."""
import json
from pathlib import Path
from jsonschema import Draft202012Validator
from app.intents.contracts import schema_for
from app.intents.retrieval.corpus import SCHEMA, PROMPTS, REGISTRY, capability_info, asset_path, RetrievalError


def assemble_messages(text: str, retrieval: dict, *, schema_path: Path = SCHEMA,
                      prompts_path: Path = PROMPTS, registry_path: Path = REGISTRY) -> list[dict]:
    capability = retrieval['capability']
    entry = capability_info(capability, registry_path)
    if not isinstance(text, str) or not text.strip():
        raise RetrievalError('missing user text')
    system = (prompts_path / 'system.md').read_text(encoding='utf-8')
    capability_prompt = asset_path(entry['prompt']).read_text(encoding='utf-8')
    schema = schema_for(capability, schema_path)
    validator = Draft202012Validator(schema)
    messages = [{'role': 'system', 'content': system + '\n\n' + capability_prompt +
                '\n\nOutput schema (JSON):\n' + json.dumps(schema, ensure_ascii=False)}]
    for ex in retrieval['examples']:
        result = ex['expected_model_result']
        if result.get('capability') != capability or not validator.is_valid(result):
            raise RetrievalError('cross-capability or invalid demonstration')
        messages.append({'role': 'user', 'content': ex['text']})
        messages.append({'role': 'assistant', 'content': json.dumps(result, ensure_ascii=False)})
    messages.append({'role': 'user', 'content': text})
    return messages
