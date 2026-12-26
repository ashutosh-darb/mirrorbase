# ADR-0002: Hybrid search with a self-hosted embedding model

**Status**: Rejected (built, tested, switched off) · **Date**: 2026-12-26 · **Relates to**: [ADR-0001](0001-mirrorbase.md) decision 2

## Context

ADR-0001 chose BM25 only, so no code would leave Darb's network. Keyword search misses
questions phrased in product words that never appear in the code ("stop a card from
spending" vs `setCardFrozen`). An embedding model can run in-process with open weights,
which keeps ADR-0001's reason intact.

## What was tried

A dense vector beside BM25, the two fused with reciprocal rank fusion in Qdrant.

- Model: `jinaai/jina-embeddings-v2-base-code` (768 dimensions, Apache 2.0), run by
  fastembed on ONNX Runtime inside the Mirrorbase process. The weights are downloaded
  once at image build; the running server makes no network calls for embeddings.
- Test files are not embedded. Chunks are cut to 384 tokens.
- The new layout is `code_v2`, reached through the same alias. `mirrorbase migrate-dense`
  builds it beside `code_v1` and switches the alias; v1 stays for rollback.

## Results

Same 24 questions (10 #product-support, 10 asked of Darb Agent, 4 cross-repo), one run
each. Median time · correct / partly / wrong:

| Set | BM25 | Hybrid | BM25 again |
|---|---|---|---|
| #product-support | 13.9 s · 8/1/1 | 12.4 s · 8/1/1 | 13.9 s · 8/1/1 |
| Darb Agent | 17.8 s · 9/1/0 | 16.1 s · 9/1/0 | 15.4 s · 9/1/0 |
| Cross-repo | 14.6 s · 4/0/0 | 10.6 s · 4/0/0 | 10.5 s · 4/0/0 |

No answer changed grade, and the second BM25 run was as fast as hybrid, so the time
differences are run-to-run variation. The answers still wrong or partial had found the
right files and drew an incomplete conclusion, which better retrieval does not fix.

## Decision

Keep BM25 only (`code_v1`). The hybrid code stays, off by default
(`MIRRORBASE_DENSE_MODEL` empty), in case a larger test set shows a gain.

## Cost that decided it

| | BM25 only | Hybrid |
|---|---|---|
| Memory, app + Qdrant | ~0.8–1.1 GB | ~2.5 GB |
| Docker image | ~1.2 GB | ~2.3 GB |
| First index | ~1.5 min | + ~1 hour of embedding on a laptop CPU |

## Turning it on later

Build with `--build-arg DENSE_MODEL=jinaai/jina-embeddings-v2-base-code` (bakes the weights
into the image and sets `MIRRORBASE_DENSE_MODEL`), run `mirrorbase migrate-dense` once to
build `code_v2` beside `code_v1` and switch the alias, and re-run the eval. To undo, switch
the alias back to `code_v1` and rebuild without the argument.
