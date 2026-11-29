"""BGE routing with dedicated prototypes and conservative lexical abstention."""
from __future__ import annotations
import json
import os
from pathlib import Path
from app.intents.retrieval.service import BGE_MODEL, QUERY_INSTRUCTION
from app.intents.retrieval.index import _normalized, _dot, _get_corpus_vectors
from app.intents.guards import guard_labels, abstention, has_network_context, VAGUE
from app.capabilities.registry import enabled_map, KNOWN_CAPABILITIES
from app.paths import REPOSITORY_ROOT

ROOT = REPOSITORY_ROOT
PROTOTYPES = ROOT / 'data/intents/routing/prototypes.jsonl'
REGISTRY = ROOT / 'contracts/intent-v1/capabilities.json'
ROUTING_INDEX = Path(os.getenv('LLNET_ROUTING_INDEX', '/var/cache/llnet/index/routing-v2.json'))


def load_prototypes(path: Path = PROTOTYPES) -> list[dict]:
    records = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
    if not records or any(not isinstance(x, dict) or not isinstance(x.get('id'), str)
            or not isinstance(x.get('text'), str) or not x['text'].strip() for x in records):
        raise ValueError('invalid routing prototypes')
    if len({x['id'] for x in records}) != len(records):
        raise ValueError('duplicate routing prototypes')
    if {x['capability'] for x in records} != KNOWN_CAPABILITIES:
        raise ValueError('routing prototypes must cover all three capabilities')
    return [{'id': r['id'], 'text': r['text'], 'result': {'capability': r['capability']}} for r in records]


def route_intent(text: str, *, encoder, model_id: str = BGE_MODEL,
                 cache_path: Path | None = ROUTING_INDEX, prototype_path: Path = PROTOTYPES,
                 min_score: float = 0.72, min_margin: float = 0.025,
                 guarded_min_score: float = 0.65) -> dict:
    if not isinstance(text, str) or not text.strip() or len(text) > 4000:
        raise ValueError('text must contain 1..4000 characters')
    guard = abstention(text)
    if guard is not None:
        return guard
    labels = guard_labels(text)
    if not labels and VAGUE.search(text):
        return {'routing_status': 'ambiguous', 'capability': None, 'supported': False,
                'reason_code': 'ambiguous_intent', 'scores': {}, 'method': 'vague_guard'}
    if not labels and not has_network_context(text):
        return {'routing_status': 'unknown', 'capability': None, 'supported': False,
                'reason_code': 'out_of_scope', 'scores': {}, 'method': 'domain_guard'}
    rows = load_prototypes(prototype_path)
    vectors, hit, fingerprint = _get_corpus_vectors(rows, encoder=encoder, model_id=model_id,
                                                    capability='routing', cache_path=cache_path)
    query_vectors = list(encoder([QUERY_INSTRUCTION + text]))
    if len(query_vectors) != 1:
        raise ValueError('invalid query embedding count')
    vec = _normalized(query_vectors[0])
    scores = {cap: -1.0 for cap in sorted(KNOWN_CAPABILITIES)}
    for row, vector in zip(rows, vectors):
        cap = row['result']['capability']
        scores[cap] = max(scores[cap], _dot(vec, vector))
    best, runnerup = sorted(scores, key=lambda cap: (-scores[cap], cap))[:2]
    method = 'bge_with_guards'
    if labels:
        signalled = next(iter(labels))
        if best != signalled and scores[best] - scores[signalled] >= min_margin:
            status, chosen, reason = 'ambiguous', None, 'routing_conflict'
        elif scores[signalled] < min_score:
            # A weaker score is only accepted when the explicit lexical signal
            # agrees with the top BGE class AND the class separation is clear.
            # Do not lower the threshold for unlabelled or conflicting queries.
            if (best == signalled and scores[best] >= guarded_min_score
                    and scores[best] - scores[runnerup] >= min_margin):
                status, chosen, reason = 'selected', signalled, None
                method = 'bge_guarded_consensus'
            else:
                status, chosen, reason = 'unknown', None, 'insufficient_semantic_evidence'
        else:
            status, chosen, reason = 'selected', signalled, None
    elif scores[best] < min_score:
        status, chosen, reason = 'unknown', None, 'out_of_scope'
    elif scores[best] - scores[runnerup] < min_margin:
        status, chosen, reason = 'ambiguous', None, 'low_margin'
    elif scores[best] < min_score + 0.08:
        status, chosen, reason = 'ambiguous', None, 'insufficient_semantic_evidence'
    else:
        status, chosen, reason = 'selected', best, None
    if status == 'selected' and not enabled_map().get(chosen, False):
        status, reason = 'unsupported', 'capability_disabled'
    return {'routing_status': status, 'capability': chosen, 'supported': status == 'selected',
            'reason_code': reason, 'scores': {k: round(v, 6) for k, v in scores.items()},
            'method': method, 'index_cache_hit': hit, 'corpus_fingerprint': fingerprint}
