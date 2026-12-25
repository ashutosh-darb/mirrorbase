"""Keeps the index of one repository in step with its branch head.

A sync asks the remote for the head first and stops if it has not moved. Otherwise
it fetches, works out which files changed since the last indexed commit (or takes
every file, the first time), chunks them, drops anything gitleaks flags, and
replaces those files' chunks in Qdrant. Deleted and renamed-away files lose theirs.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from qdrant_client import models

from mirrorbase import bm25, secret_scan
from mirrorbase.chunker import Chunk, chunk_file
from mirrorbase.config import MAX_FILE_BYTES, RepoConfig, Settings
from mirrorbase.dense import Embedder, document_text
from mirrorbase.git import GitError, Mirror
from mirrorbase.links import Link, LinkIndex, extract
from mirrorbase.paths import is_test_path
from mirrorbase.state import RepoState, StateFile, now
from mirrorbase.store import DENSE, VECTOR, Store, parent_dirs, point_id
from mirrorbase.tokenize import tokenize

log = logging.getLogger(__name__)

# Files read, chunked, scanned and written together.
FILE_BATCH = 500


@dataclass
class SyncResult:
    repo: str
    commit: str | None
    mode: str  # "unchanged", "full" or "incremental"
    files_indexed: int = 0
    files_removed: int = 0
    chunks: int = 0
    chunks_dropped_for_secrets: int = 0
    seconds: float = 0.0


def _decode(blob: bytes) -> str | None:
    if len(blob) > MAX_FILE_BYTES or b"\0" in blob[:8192]:
        return None
    return blob.decode("utf-8", errors="replace")


def _overlaps(chunk: Chunk, findings: list[secret_scan.Finding]) -> bool:
    return any(
        f.path == chunk.path and f.start_line <= chunk.end_line and f.end_line >= chunk.start_line for f in findings
    )


class Indexer:
    def __init__(self, settings: Settings, store: Store, state: StateFile, embedder: Embedder | None = None) -> None:
        self.settings = settings
        self.embedder = embedder
        self.store = store
        self.state = state
        self.links = LinkIndex(Path(settings.data_dir) / "links.json")
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def mirror(self, repo: RepoConfig) -> Mirror:
        directory = Path(self.settings.data_dir) / "mirrors" / f"{repo.name}.git"
        return Mirror(directory, repo.url, repo.branch, self.settings.github_token)

    def _lock(self, name: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(name, threading.Lock())

    def sync(self, repo: RepoConfig, full: bool = False) -> SyncResult:
        with self._lock(repo.name):
            started = time.monotonic()
            previous = self.state.get(repo.name)
            try:
                result = self._sync(repo, previous, full)
            except Exception as error:
                previous.checked_at = now()
                previous.error = f"{type(error).__name__}: {error}"[:500]
                self.state.put(repo.name, previous)
                raise
            result.seconds = round(time.monotonic() - started, 2)
            return result

    def _sync(self, repo: RepoConfig, previous: RepoState, full: bool) -> SyncResult:
        mirror = self.mirror(repo)
        mirror.ensure()
        remote = mirror.remote_head()
        if not full and previous.commit == remote and previous.error is None:
            if not self.links.has(repo.name):
                self._rebuild_links(repo, mirror, remote)
            previous.checked_at = now()
            self.state.put(repo.name, previous)
            return SyncResult(repo.name, remote, "unchanged")

        head = mirror.fetch()
        incremental = not full and previous.commit is not None and mirror.has_commit(previous.commit)

        if incremental:
            assert previous.commit is not None
            to_index: list[str] = []
            to_remove: list[str] = []
            for change in mirror.changes(previous.commit, head):
                if change.old_path:
                    to_remove.append(change.old_path)
                if change.status == "D":
                    to_remove.append(change.path)
                else:
                    to_index.append(change.path)
            to_index = [p for p in to_index if repo.wants(p)]
            average = previous.average_length
        else:
            to_index = [
                e.path for e in mirror.list_files(head) if repo.wants(e.path) and (e.size or 0) <= MAX_FILE_BYTES
            ]
            to_remove = []
            average = previous.average_length if previous.commit else 0.0

        self.store.ensure()
        # Files are processed in batches, so a full index never holds the whole
        # repository in memory. New chunks are written first and the old ones
        # removed after, so searches never see a gap while a repository syncs.
        files_indexed = written = dropped = 0
        lengths = 0
        file_links: dict[str, list[Link]] = {}
        for i in range(0, len(to_index), FILE_BATCH):
            texts: dict[str, str] = {}
            for path, blob in mirror.read_blobs(head, to_index[i : i + FILE_BATCH]).items():
                text = _decode(blob)
                if text is not None and text.strip():
                    texts[path] = text
            for path, text in texts.items():
                file_links[path] = extract(repo.name, path, text)
            chunks = [c for path, text in texts.items() for c in chunk_file(path, text)]
            findings = secret_scan.scan(texts, self.settings.gitleaks_bin)
            kept = [c for c in chunks if not _overlaps(c, findings)]
            dropped += len(chunks) - len(kept)
            if findings:
                log.warning(
                    "secret scan dropped %d chunks in %s: %s",
                    len(chunks) - len(kept),
                    repo.name,
                    sorted({(f.path, f.rule) for f in findings}),
                )
            tokens = [tokenize(f"{c.path} {c.symbol or ''} {c.text}") for c in kept]
            lengths += sum(len(t) for t in tokens)
            if average <= 0:
                # A first index takes the BM25 length norm from its first batch; the
                # repository's true average is saved for the syncs after it.
                average = lengths / len(tokens) if tokens else 100.0
            dense = self._dense_vectors(kept)
            written += self.store.upsert(self._points(repo.name, head, kept, tokens, average, dense))
            files_indexed += len(texts)

        gone = sorted(set(to_remove) | (set(to_index) - set(file_links)))
        self.links.update(repo.name, file_links, gone, replace_all=not incremental)
        if incremental:
            self.store.delete_stale(repo.name, head, sorted(set(to_remove) | set(to_index)))
        else:
            self.store.delete_stale(repo.name, head)
            average = lengths / written if written else 100.0

        total = self.store.count(repo.name)
        self.state.put(
            repo.name,
            RepoState(
                commit=head,
                synced_at=now(),
                checked_at=now(),
                files=self.store.count_files(repo.name),
                chunks=total,
                average_length=average,
                error=None,
            ),
        )
        return SyncResult(
            repo=repo.name,
            commit=head,
            mode="incremental" if incremental else "full",
            files_indexed=files_indexed,
            files_removed=len(set(to_remove) - set(to_index)),
            chunks=written,
            chunks_dropped_for_secrets=dropped,
        )

    def _rebuild_links(self, repo: RepoConfig, mirror: Mirror, commit: str) -> None:
        """Builds the route index from the mirror alone, for an index made before it existed."""
        paths = [e.path for e in mirror.list_files(commit) if repo.wants(e.path) and (e.size or 0) <= MAX_FILE_BYTES]
        file_links: dict[str, list[Link]] = {}
        for i in range(0, len(paths), FILE_BATCH):
            for path, blob in mirror.read_blobs(commit, paths[i : i + FILE_BATCH]).items():
                text = _decode(blob)
                if text is not None:
                    file_links[path] = extract(repo.name, path, text)
        self.links.update(repo.name, file_links, [], replace_all=True)
        log.info("route index for %s: %d links", repo.name, sum(len(v) for v in file_links.values()))

    def _dense_vectors(self, chunks: list[Chunk]) -> list[list[float] | None]:
        """Embeddings for non-test chunks when the live collection has a dense vector."""
        if self.embedder is None or not self.store.live_has_dense():
            return [None] * len(chunks)
        wanted = [i for i, c in enumerate(chunks) if not is_test_path(c.path)]
        vectors = self.embedder.embed_documents(
            [document_text(chunks[i].path, chunks[i].symbol, chunks[i].text) for i in wanted]
        )
        out: list[list[float] | None] = [None] * len(chunks)
        for i, vector in zip(wanted, vectors, strict=True):
            out[i] = vector
        return out

    def _points(
        self,
        repo: str,
        commit: str,
        chunks: list[Chunk],
        tokens: list[list[str]],
        average: float,
        dense: list[list[float] | None],
    ) -> Iterator[models.PointStruct]:
        for chunk, toks, vector in zip(chunks, tokens, dense, strict=True):
            indices, values = bm25.document_vector(toks, average)
            if not indices:
                continue
            vectors: dict[str, Any] = {VECTOR: models.SparseVector(indices=indices, values=values)}
            if vector is not None:
                vectors[DENSE] = vector
            yield models.PointStruct(
                id=point_id(repo, chunk),
                vector=vectors,
                payload={
                    "repo": repo,
                    "commit": commit,
                    "path": chunk.path,
                    "dirs": parent_dirs(chunk.path),
                    "language": chunk.language,
                    "kind": chunk.kind,
                    "symbol": chunk.symbol,
                    "symbol_name": chunk.symbol.rsplit(".", 1)[-1] if chunk.symbol else None,
                    "start_line": chunk.start_line,
                    "end_line": chunk.end_line,
                    "text": chunk.text,
                    "identifiers": chunk.identifiers,
                },
            )


def sync_all(indexer: Indexer, repos: list[RepoConfig]) -> list[SyncResult | Exception]:
    """Syncs each repository in turn; one failure never stops the others."""
    results: list[SyncResult | Exception] = []
    for repo in repos:
        try:
            result = indexer.sync(repo)
            log.info(
                "sync %s: %s at %s, %d files, %d chunks in %.1fs",
                repo.name,
                result.mode,
                (result.commit or "")[:12],
                result.files_indexed,
                result.chunks,
                result.seconds,
            )
            results.append(result)
        except (GitError, secret_scan.SecretScanError, OSError, ValueError) as error:
            log.error("sync %s failed: %s", repo.name, error)
            results.append(error)
        except Exception as error:
            log.exception("sync %s failed", repo.name)
            results.append(error)
    return results
