"""The Qdrant collection of code chunks.

One collection, `code_v1`, reached through the alias `code`. A later index (for
example with an embedding vector added) is built as `code_v2` beside it and the
alias switched, with no downtime. Each point is one chunk: a BM25 sparse vector
and the chunk's text and location as payload.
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
VERSION = 1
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
    def __init__(self, url: str, prefix: str = "", timeout: int = 60) -> None:
        self.client = QdrantClient(url=url, timeout=timeout)
        self.alias = f"{prefix}code"
        self.collection = f"{prefix}code_v{VERSION}"

    def ensure(self) -> None:
        if not self.client.collection_exists(self.collection):
            self.client.create_collection(
                self.collection,
                vectors_config={},
                sparse_vectors_config={
                    VECTOR: models.SparseVectorParams(
                        index=models.SparseIndexParams(on_disk=True), modifier=models.Modifier.IDF
                    )
                },
                on_disk_payload=True,
            )
            for name in _KEYWORD_FIELDS:
                self.client.create_payload_index(self.collection, name, models.PayloadSchemaType.KEYWORD)
            self.client.create_payload_index(self.collection, "start_line", models.PayloadSchemaType.INTEGER)
        aliases = {a.alias_name for a in self.client.get_aliases().aliases}
        if self.alias not in aliases:
            self.client.update_collection_aliases(
                change_aliases_operations=[
                    models.CreateAliasOperation(
                        create_alias=models.CreateAlias(collection_name=self.collection, alias_name=self.alias)
                    )
                ]
            )

    def drop(self) -> None:
        """Removes the alias and collection (tests)."""
        aliases = {a.alias_name for a in self.client.get_aliases().aliases}
        if self.alias in aliases:
            self.client.update_collection_aliases(
                change_aliases_operations=[
                    models.DeleteAliasOperation(delete_alias=models.DeleteAlias(alias_name=self.alias))
                ]
            )
        if self.client.collection_exists(self.collection):
            self.client.delete_collection(self.collection)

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

    def search(self, indices: list[int], values: list[float], flt: models.Filter | None, limit: int) -> list[Hit]:
        if not indices:
            return []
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
