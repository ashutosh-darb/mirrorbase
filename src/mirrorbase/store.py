"""The Qdrant collection of code chunks.

The alias `code` points at the live collection. `code_v1` holds a BM25 sparse
vector per chunk; `code_v2` adds a dense embedding (hybrid search). A new layout
is built beside the live one and the alias switched, with no downtime (see
`mirrorbase migrate-dense`). Each point is one chunk: its vectors, and its text
and location as payload.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from qdrant_client import QdrantClient, models

from mirrorbase.chunker import Chunk

VECTOR = "bm25"
DENSE = "dense"
# Candidates each retriever returns before reciprocal rank fusion.
PREFETCH = 200
_NAMESPACE = uuid.UUID("6f1c7f0e-5d0b-4b8e-9a54-2b9a3f6f0c11")

_KEYWORD_FIELDS = ("repo", "commit", "path", "dirs", "language", "kind", "symbol", "symbol_name", "identifiers")


@dataclass
class Hit:
    score: float
    payload: dict[str, Any]


def point_id(repo: str, chunk: Chunk) -> str:
    digest = hashlib.sha1(chunk.text.encode()).hexdigest()
    return str(uuid.uuid5(_NAMESPACE, f"{repo}\0{chunk.path}\0{chunk.start_line}\0{digest}"))


def parent_dirs(path: str) -> list[str]:
    parts = path.split("/")[:-1]
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


class Store:
    def __init__(self, url: str, prefix: str = "", timeout: int = 60, dense_dimensions: int | None = None) -> None:
        self.client = QdrantClient(url=url, timeout=timeout)
        self.prefix = prefix
        self.alias = f"{prefix}code"
        self.dense_dimensions = dense_dimensions
        self.collection = f"{prefix}code_v2" if dense_dimensions else f"{prefix}code_v1"
        self._live_has_dense: bool | None = None

    def ensure(self) -> None:
        self.create_collection(self.collection)
        aliases = {a.alias_name for a in self.client.get_aliases().aliases}
        if self.alias not in aliases:
            self.client.update_collection_aliases(
                change_aliases_operations=[
                    models.CreateAliasOperation(
                        create_alias=models.CreateAlias(collection_name=self.collection, alias_name=self.alias)
                    )
                ]
            )
        self._live_has_dense = None

    def create_collection(self, name: str) -> None:
        if not self.client.collection_exists(name):
            size = self.dense_dimensions if name.endswith("_v2") else None
            self.client.create_collection(
                name,
                vectors_config=(
                    {DENSE: models.VectorParams(size=size, distance=models.Distance.COSINE, on_disk=True)}
                    if size
                    else {}
                ),
                sparse_vectors_config={
                    VECTOR: models.SparseVectorParams(
                        index=models.SparseIndexParams(on_disk=True), modifier=models.Modifier.IDF
                    )
                },
                on_disk_payload=True,
            )
            for field in _KEYWORD_FIELDS:
                self.client.create_payload_index(name, field, models.PayloadSchemaType.KEYWORD)
            self.client.create_payload_index(name, "start_line", models.PayloadSchemaType.INTEGER)

    def live_collection(self) -> str:
        for alias in self.client.get_aliases().aliases:
            if alias.alias_name == self.alias:
                return alias.collection_name
        return self.collection

    def live_has_dense(self) -> bool:
        """True when the alias points at a collection with a dense vector."""
        if self._live_has_dense is None:
            info = self.client.get_collection(self.live_collection())
            vectors = info.config.params.vectors
            self._live_has_dense = isinstance(vectors, dict) and DENSE in vectors
        return self._live_has_dense

    def switch_alias(self, collection: str) -> None:
        self.client.update_collection_aliases(
            change_aliases_operations=[
                models.DeleteAliasOperation(delete_alias=models.DeleteAlias(alias_name=self.alias)),
                models.CreateAliasOperation(
                    create_alias=models.CreateAlias(collection_name=collection, alias_name=self.alias)
                ),
            ]
        )
        self._live_has_dense = None

    def drop(self) -> None:
        """Removes the alias and collection (tests)."""
        aliases = {a.alias_name for a in self.client.get_aliases().aliases}
        if self.alias in aliases:
            self.client.update_collection_aliases(
                change_aliases_operations=[
                    models.DeleteAliasOperation(delete_alias=models.DeleteAlias(alias_name=self.alias))
                ]
            )
        for name in (f"{self.prefix}code_v1", f"{self.prefix}code_v2"):
            if self.client.collection_exists(name):
                self.client.delete_collection(name)

    def upsert(self, points: Iterable[models.PointStruct], batch: int = 256) -> int:
        buffer: list[models.PointStruct] = []
        count = 0
        for point in points:
            buffer.append(point)
            if len(buffer) >= batch:
                self.client.upsert(self.alias, buffer, wait=True)
                count += len(buffer)
                buffer = []
        if buffer:
            self.client.upsert(self.alias, buffer, wait=True)
            count += len(buffer)
        return count

    def delete_stale(self, repo: str, commit: str, paths: list[str] | None = None, batch: int = 500) -> None:
        """Removes a repository's chunks not written at `commit`, for these paths or all of them."""
        stale: list[models.Condition] = [_match("repo", repo)]
        not_current: list[models.Condition] = [_match("commit", commit)]
        if paths is None:
            self._delete(models.Filter(must=stale, must_not=not_current))
            return
        for i in range(0, len(paths), batch):
            in_paths = models.FieldCondition(key="path", match=models.MatchAny(any=paths[i : i + batch]))
            self._delete(models.Filter(must=[*stale, in_paths], must_not=not_current))

    def _delete(self, flt: models.Filter) -> None:
        self.client.delete(self.alias, points_selector=models.FilterSelector(filter=flt), wait=True)

    def count_files(self, repo: str) -> int:
        paths: set[str] = set()
        offset = None
        flt = models.Filter(must=[_match("repo", repo)])
        while True:
            points, offset = self.client.scroll(
                self.alias, scroll_filter=flt, limit=2000, offset=offset, with_payload=["path"]
            )
            paths.update(str((p.payload or {}).get("path")) for p in points)
            if offset is None:
                return len(paths)

    def delete_repo(self, repo: str) -> None:
        self.client.delete(
            self.alias,
            points_selector=models.FilterSelector(filter=models.Filter(must=[_match("repo", repo)])),
            wait=True,
        )

    def count(self, repo: str | None = None) -> int:
        flt = models.Filter(must=[_match("repo", repo)]) if repo else None
        return self.client.count(self.alias, count_filter=flt, exact=True).count

    def search(
        self,
        indices: list[int],
        values: list[float],
        flt: models.Filter | None,
        limit: int,
        dense: list[float] | None = None,
    ) -> list[Hit]:
        """BM25 search; with a dense query vector, BM25 and dense results fused by RRF."""
        if not indices and dense is None:
            return []
        if dense is not None:
            prefetch = [models.Prefetch(query=dense, using=DENSE, filter=flt, limit=max(PREFETCH, limit))]
            if indices:
                prefetch.append(
                    models.Prefetch(
                        query=models.SparseVector(indices=indices, values=values),
                        using=VECTOR,
                        filter=flt,
                        limit=max(PREFETCH, limit),
                    )
                )
            fused = self.client.query_points(
                self.alias,
                prefetch=prefetch,
                query=models.FusionQuery(fusion=models.Fusion.RRF),
                limit=limit,
                with_payload=True,
            )
            return [Hit(p.score, dict(p.payload or {})) for p in fused.points]
        result = self.client.query_points(
            self.alias,
            query=models.SparseVector(indices=indices, values=values),
            using=VECTOR,
            query_filter=flt,
            limit=limit,
            with_payload=True,
        )
        return [Hit(p.score, dict(p.payload or {})) for p in result.points]

    def scroll(self, flt: models.Filter, limit: int) -> list[dict[str, Any]]:
        points, _ = self.client.scroll(self.alias, scroll_filter=flt, limit=limit, with_payload=True)
        return [dict(p.payload or {}) for p in points]


def _match(key: str, value: str) -> models.FieldCondition:
    return models.FieldCondition(key=key, match=models.MatchValue(value=value))


def build_filter(
    repo: str | None = None, path: str | None = None, language: str | None = None, **exact: str
) -> models.Filter | None:
    must: list[models.Condition] = []
    if repo:
        must.append(_match("repo", repo))
    if language:
        must.append(_match("language", language))
    for key, value in exact.items():
        must.append(_match(key, value))
    if path:
        clean = path.strip("/")
        # A file path, or any folder above the file.
        must.append(models.Filter(should=[_match("path", clean), _match("dirs", clean)]))
    return models.Filter(must=must) if must else None
