"""Read-only BGE retrieval facade. Stable imports for existing tools and tests."""
from __future__ import annotations
from pathlib import Path
from typing import Any, Callable
from app.intents.retrieval.corpus import (ROOT, SEEDS, REGISTRY, SCHEMA, PROMPTS,
    RetrievalError, read_json, capability_info, load_corpus)
from app.intents.retrieval.index import (INDEX_VERSION, _normalized, _dot, _get_corpus_vectors,
    _fingerprint, _valid_cache, capability_cache_path)
from app.intents.retrieval.prompt import assemble_messages

BGE_MODEL = 'BAAI/bge-small-en-v1.5'
QUERY_INSTRUCTION = 'Represent this sentence for searching relevant passages: '


def retrieve(text: str, *, capability: str, encoder: Callable[[list[str]], Any],
             model_id: str, top_k: int = 3, cache_path: Path | None = None,
             corpus_path: Path | None = None, registry_path: Path = REGISTRY,
             query_instruction: str = QUERY_INSTRUCTION) -> dict:
    if not isinstance(text, str) or not text.strip() or len(text) > 4000:
        raise RetrievalError('text must contain 1..4000 characters')
    if type(top_k) is not int or not 1 <= top_k <= 10:
        raise RetrievalError('top_k must be between 1 and 10')
    if not model_id or not isinstance(model_id, str):
        raise RetrievalError('model_id is required')
    rows = load_corpus(corpus_path, capability=capability, registry_path=registry_path)
    vectors, cached, fingerprint = _get_corpus_vectors(rows, encoder=encoder, model_id=model_id,
        capability=capability, cache_path=capability_cache_path(cache_path, capability))
    query_vectors = list(encoder([query_instruction + text]))
    if len(query_vectors) != 1:
        raise RetrievalError('encoder returned invalid query count')
    query_vector = _normalized(query_vectors[0])
    ranked = sorted(((round(_dot(query_vector, vector), 10), row) for vector, row in zip(vectors, rows)),
                    key=lambda pair: (-pair[0], pair[1]['id']))
    return {'index_version': INDEX_VERSION, 'model_id': model_id,
            'corpus_fingerprint': fingerprint, 'index_cache_hit': cached,
            'capability': capability, 'examples': [
                {'id': row['id'], 'score': score, 'text': row['text'],
                 'expected_model_result': row['result']} for score, row in ranked[:top_k]]}


def load_bge_encoder(model_id: str = BGE_MODEL, *, local_files_only: bool = False):
    try:
        from sentence_transformers import SentenceTransformer
    except ImportError as exc:
        raise RetrievalError('install BGE requirements for inference') from exc
    model = SentenceTransformer(model_id, device='cpu', local_files_only=local_files_only)
    def encode(texts: list[str]):
        return model.encode(texts, batch_size=16, normalize_embeddings=True, show_progress_bar=False)
    return encode
