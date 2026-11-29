"""Embedding normalization and atomic, fingerprinted disk cache."""
from __future__ import annotations
import hashlib
import json
import math
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Callable
from app.intents.retrieval.corpus import RetrievalError, read_json

INDEX_VERSION = 'capability-v2'


def _normalized(vector: Any) -> list[float]:
    try:
        values = [float(x) for x in vector]
    except (TypeError, ValueError, OverflowError) as exc:
        raise RetrievalError('invalid embedding vector') from exc
    if not values or any(not math.isfinite(x) for x in values):
        raise RetrievalError('empty/nonfinite embedding')
    norm = math.sqrt(sum(x*x for x in values))
    if norm <= 0 or not math.isfinite(norm):
        raise RetrievalError('zero/nonfinite embedding norm')
    return [x / norm for x in values]


def _dot(left: list[float], right: list[float]) -> float:
    if len(left) != len(right):
        raise RetrievalError('embedding dimensions differ')
    return sum(a*b for a, b in zip(left, right))


def _fingerprint(rows: list[dict], model_id: str, capability: str) -> str:
    payload = {'index_version': INDEX_VERSION, 'model': model_id, 'capability': capability,
               'data': [{'id': r['id'], 'text': r['text'], 'result': r['result']} for r in rows]}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _valid_cache(cache: dict, fingerprint: str, count: int) -> list[list[float]] | None:
    if not isinstance(cache, dict) or cache.get('fingerprint') != fingerprint or cache.get('index_version') != INDEX_VERSION:
        return None
    vecs = cache.get('vectors')
    if not isinstance(vecs, list) or len(vecs) != count:
        return None
    try:
        normed = [_normalized(v) for v in vecs]
        return normed if len({len(v) for v in normed}) == 1 else None
    except RetrievalError:
        return None


def _get_corpus_vectors(rows: list[dict], *, encoder: Callable[[list[str]], Any],
                        model_id: str, capability: str, cache_path: Path | None) -> tuple[list[list[float]], bool, str]:
    fingerprint = _fingerprint(rows, model_id, capability)
    if cache_path is not None and cache_path.exists():
        try:
            restored = _valid_cache(read_json(cache_path), fingerprint, len(rows))
            if restored is not None:
                return restored, True, fingerprint
        except (ValueError, OSError, TypeError):
            pass
    vecs = [_normalized(v) for v in encoder([r['text'] for r in rows])]
    if len(vecs) != len(rows) or len({len(v) for v in vecs}) != 1:
        raise RetrievalError('encoder returned invalid corpus dimensions')
    if cache_path is not None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        # Unique same-directory temporary file avoids collisions between API threads.
        tmp = None
        try:
            with NamedTemporaryFile(mode='w', encoding='utf-8', dir=cache_path.parent,
                                    prefix=cache_path.name + '.', delete=False) as f:
                tmp = Path(f.name)
                json.dump({'index_version': INDEX_VERSION, 'fingerprint': fingerprint, 'vectors': vecs}, f)
            tmp.replace(cache_path)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
    return vecs, False, fingerprint


def capability_cache_path(path: Path | None, capability: str) -> Path | None:
    if path is None or capability == 'firewall':
        return path  # preserve existing firewall cache and callers' explicit test paths
    return path.with_name(f'{path.stem}-{capability}{path.suffix}')
