"""BM25 as Qdrant sparse vectors.

A document vector holds the term-frequency half of BM25 for each token; Qdrant
multiplies in the inverse document frequency at query time (the collection's
sparse vector has `modifier: idf`). A query vector is each query token with
weight 1, so the score of a chunk is the BM25 sum over the query's tokens.
"""

from __future__ import annotations

from collections import Counter
from hashlib import blake2b

K1 = 1.2
B = 0.75


def token_id(token: str) -> int:
    """A stable 32-bit id for a token. Collisions are rare and only blur a score."""
    return int.from_bytes(blake2b(token.encode(), digest_size=4).digest(), "big")


def _merge(weights: dict[int, float]) -> tuple[list[int], list[float]]:
    indices = sorted(weights)
    return indices, [weights[i] for i in indices]


def document_vector(tokens: list[str], average_length: float) -> tuple[list[int], list[float]]:
    if not tokens:
        return [], []
    length = len(tokens)
    norm = K1 * (1 - B + B * length / max(average_length, 1.0))
    weights: dict[int, float] = {}
    for token, tf in Counter(tokens).items():
        tid = token_id(token)
        weights[tid] = weights.get(tid, 0.0) + tf * (K1 + 1) / (tf + norm)
    return _merge(weights)


def query_vector(tokens: list[str]) -> tuple[list[int], list[float]]:
    return _merge({token_id(t): 1.0 for t in set(tokens)})
