# ADR-0002: Hybrid search with a self-hosted embedding model

**Status**: Accepted · **Date**: 2026-12-26 · **Amends**: [ADR-0001](0001-mirrorbase.md) decision 2

## Context

ADR-0001 chose BM25 only, so no code would leave Darb's network. Keyword search misses
questions phrased in product words that never appear in the code ("stop a card from
spending" vs `setCardFrozen`). An embedding model can run in-process with open weights,
which keeps ADR-0001's reason intact.

## Decision

Add a dense vector beside BM25 and fuse the two with reciprocal rank fusion in Qdrant.

- Model: `jinaai/jina-embeddings-v2-base-code` (768 dimensions, Apache 2.0), run by
  fastembed on ONNX Runtime inside the Mirrorbase process. The weights are downloaded
  once at image build; the running server makes no network calls for embeddings.
- Test files are not embedded. Chunks are cut to 384 tokens.
- The new layout is `code_v2`, reached through the same alias. `mirrorbase migrate-dense`
  builds it beside `code_v1` and switches the alias; v1 stays for rollback.

## Results

Same 24 questions as before (10 #product-support, 10 asked of Darb Agent, 4 cross-repo),
one run each, BM25 → hybrid:

| Set | Median time | Correct / partly / wrong |
|---|---|---|
| #product-support | 13.9 s → 12.4 s | 8/1/1 → 8/1/1 |
| Darb Agent | 17.8 s → 16.1 s | 9/1/0 → 9/1/0 |
| Cross-repo | 14.6 s → 10.6 s | 4/0/0 → 4/0/0 |

No question got worse, and every set answered faster.

## Consequences

- The first embedding of the index takes about an hour on a laptop CPU; incremental syncs
  embed only changed files. A GPU or more CPU shortens the first build.
- The server needs ~1 GB of memory instead of ~280 MB; the image is ~2.3 GB.
- Rollback: point the alias back at `code_v1` and set `MIRRORBASE_DENSE_MODEL` empty.
