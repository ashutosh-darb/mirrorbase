"""Self-hosted dense embeddings for hybrid search.

The model runs in this process with ONNX Runtime (fastembed); nothing is sent to
a service. Its weights are downloaded once (the Docker image bakes them in), so
the running server needs no internet. Test files are not embedded: they rank low
anyway, and leaving them out cuts indexing time by about a third.
"""

from __future__ import annotations

import threading
from typing import Any

DIMENSIONS = {"jinaai/jina-embeddings-v2-base-code": 768}


class Embedder:
    def __init__(self, model: str, max_tokens: int = 384) -> None:
        if model not in DIMENSIONS:
            raise ValueError(f"unsupported dense model {model}; supported: {', '.join(DIMENSIONS)}")
        self.model = model
        self.dimensions = DIMENSIONS[model]
        self.max_tokens = max_tokens
        self._lock = threading.Lock()
        self._impl: Any = None

    def _load(self) -> Any:
        with self._lock:
            if self._impl is None:
                from fastembed import TextEmbedding

                self._impl = TextEmbedding(self.model, max_length=self.max_tokens)
            return self._impl

    def embed_documents(self, texts: list[str], batch_size: int = 32) -> list[list[float]]:
        if not texts:
            return []
        return [vector.tolist() for vector in self._load().embed(texts, batch_size=batch_size)]

    def embed_query(self, text: str) -> list[float]:
        vector: list[float] = next(iter(self._load().query_embed([text]))).tolist()
        return vector


def document_text(path: str, symbol: str | None, text: str) -> str:
    """What is embedded for a chunk: where it is and what it is called, then its code."""
    return f"{path} {symbol or ''}\n{text[:4000]}"
