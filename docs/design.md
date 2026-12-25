# Mirrorbase: design

## What it does

Keeps a search index (BM25 keywords plus self-hosted embeddings) of every repository in `repos.yaml` and serves it over MCP.
A client (Claude Code, Claude Desktop, a Darb agent) searches, follows symbols and
reads exact lines, then explains in its own words. Mirrorbase never writes an
answer and never calls a model.

## Components

```
repos.yaml ─► Scheduler ─► Indexer ─► Qdrant (alias "code" → code_v2)
 (every hour)    │  git ls-remote / fetch --depth 1         ▲
                 ▼                                          │
              Git mirrors (one bare repo per repository) ◄──┤
                                                            │
              MCP server  ── search_code, find_symbol ──────┘
               (/mcp)     ── read_file, list_dir ─► mirrors
                          ── list_repos ─► state.json
```

All of it runs in one process (`mirrorbase serve`): the MCP server in the main
thread, the sync in a background thread. Qdrant runs beside it (`compose.yaml`).

| Module | Job |
|---|---|
| `config.py` | Settings from the environment; `repos.yaml`; default excludes and secret paths |
| `git.py` | Bare, shallow mirror per repository: `ls-remote`, `fetch --depth 1`, diff, `ls-tree`, `cat-file --batch` |
| `chunker.py`, `languages.py` | tree-sitter chunks (TypeScript, TSX, JavaScript, Java, Python, Kotlin); Markdown by heading; Prisma by model; other text by line windows |
| `tokenize.py` | Code-aware tokens: whole identifiers plus their camelCase/snake_case words; paths split into words |
| `bm25.py` | BM25 term weights as Qdrant sparse vectors; Qdrant applies IDF |
| `secret_scan.py` | gitleaks over each batch before anything is stored; redaction for `read_file` |
| `store.py` | The Qdrant collection, payload indexes, upsert, stale-chunk removal, search |
| `indexer.py` | One repository's sync: full or incremental, batched |
| `server.py` | The eight MCP tools, caps, re-ranking, answer-length and accuracy guidance |
| `links.py` | The route index: what each file serves (Next.js route handlers, Spring controllers) and calls (`/api/...` literals) |
| `scheduler.py`, `cli.py` | The hourly loop; `serve`, `sync`, `search`, `repos` |

## A sync

1. `git ls-remote` the branch. Same commit as last time and no error: record the check, stop.
2. `git fetch --depth 1` the branch into the mirror. Older heads stay in the object store,
   so the diff to the last indexed commit is a tree comparison with no history needed.
3. Files to index: every wanted file (first time, `--full`, or the old commit missing), or
   the diff's added, modified, renamed and copied files. Removed: deleted and renamed-away files.
4. In batches of 500 files: read blobs (`cat-file --batch`), chunk, run gitleaks, drop
   chunks that overlap a finding, tokenize, write points.
5. Delete the repository's chunks that were not written at the new commit (all of them for a
   full index, the changed paths for an incremental one). New chunks land before old ones go,
   so a search never sees a gap.
6. Save the commit, counts and BM25 average length in `state.json`.

## Index

One point per chunk. Sparse vector `bm25` (IDF modifier, index on disk) and, for non-test
chunks, a dense vector `dense` (768 dimensions, cosine, on disk); payload on disk:

| Field | |
|---|---|
| `repo`, `path`, `dirs` | Location; `dirs` holds every parent folder, so `path` filters work for folders |
| `language`, `kind`, `symbol`, `symbol_name` | `symbol` is `Class.method`; `symbol_name` is `method` |
| `start_line`, `end_line`, `text` | 1-based, inclusive |
| `identifiers` | Distinct identifiers in the chunk, for `find_symbol` references |
| `commit` | Commit the chunk was written at (results report the repository's current commit) |

Point ids are `uuid5(repo, path, start line, text hash)`, so an unchanged chunk is
rewritten in place. The collection is reached through the alias `code`. `code_v1` was
BM25 only; `code_v2` adds the dense vector. `mirrorbase migrate-dense` copies v1 into v2
with embeddings, switches the alias and keeps v1 for rollback.

## Code paths and cross-repository links

Two failure modes showed up in testing: answers that found one code path but missed a
second (a webhook that also changes the state), and questions that cross apps (mobile
calls a portal API, the portal calls the ledger). Three tools address them; none adds
a model or a new store.

- `trace_symbol` reads the chunks that mention a name and reports the ones that call it
  (`name(`, `<Name`, `new Name`), the files that import it, and the functions its
  definition calls (same repository, ambiguous names left out).
- `find_writers` ranks the chunks that mention a field with BM25 and reports every line
  that sets it: object literals in create/update calls, assignments, setters and SQL
  `SET`. A line inside a `where:` clause or using a filter operator (`not`, `in`, ...)
  is reported as a read. With a value, lines that set it directly come first, then
  writes in code that mentions the value (`errorMessage: event.type` under
  `if (event.type === 'email.bounced')`).
- `find_api_link` answers from `links.json`, built at index time: each Next.js
  `app/**/route.ts` handler and Spring `@RequestMapping` + `@GetMapping`... method is a
  served route; each string or template literal containing `/api/` is a call. Routes are
  normalized so `${id}`, `[id]`, `{id}` and `:id` match. An index built before this
  existed is filled from the mirrors on the next sync, without re-indexing.

`search_code` also returns `also_in`: up to 10 more files that matched beyond the top
results, so a second code path is visible without another search.

## Ranking

Hybrid: BM25 over the chunk's path, symbol and text, and a dense search with
`jinaai/jina-embeddings-v2-base-code` (open weights, Apache 2.0, run in-process with ONNX
Runtime; the Docker image bakes the weights in, so nothing is downloaded or sent at run
time). Each returns 200 candidates; Qdrant fuses them with reciprocal rank fusion. A chunk
is embedded as its path, symbol and first 4,000 characters, cut to 384 tokens. Test files
are not embedded: they rank low anyway, and skipping them cuts embedding by about 38%.
With `MIRRORBASE_DENSE_MODEL` empty, or a live collection without the dense vector,
search is BM25 only. The fused candidates are re-ranked:
tests × 0.6, Markdown × 0.75, and × 1.6 when the chunk's own name is a query word, so
`issueIbanCertificate` returns its definition before the tests that call it.

## Limits and caps

| | |
|---|---|
| Files | ≤ 512 KB, no binaries (NUL in the first 8 KB) |
| Chunks | ≤ 120 lines; bigger ones split by member, then into 60-line windows |
| `search_code` | ≤ 50 results; snippets ≤ 40 lines / 2,400 characters |
| `read_file` | ≤ 400 lines / 64 KB per call; secret paths refused; gitleaks findings redacted |

## Measured locally (25 Dec 2026, MacBook, Docker)

| | darb-portal | darb-mobile | darb-ledger |
|---|---|---|---|
| Files | 9,959 | 1,857 | 287 |
| Chunks | 104,477 | 18,760 | 1,678 |
| Full index | ~38–69 s | ~8–13 s | ~3 s |

Search over MCP: p50 27 ms BM25 only; a query embedding adds 7–8 ms. Embedding the
77,122 non-test chunks once: ~22 chunks/s natively on the Mac (~60 min), ~8/s inside
Docker on the Mac (arm64, no GPU). Incremental syncs embed only the changed files.
With embeddings: the app ~1 GB, Qdrant ~1.5 GB resident, 1.3 GB on disk (v1 kept). Memory: indexer peak ~400 MB during a full index, the
app ~280 MB at rest; Qdrant ~0.8 GB resident plus page cache, 431 MB on disk.

## Security

- Read-only everywhere. The only credential is read access to the repositories
  (a token passed to git through the environment per command; a read-only GitHub App
  in the cluster).
- Nothing is sent to a model or a third party. GitHub is only called outbound.
- Secret files are never indexed or served; gitleaks drops chunks with likely secrets
  and redacts them in `read_file`. Findings are logged by path and rule only.
- The MCP server checks the Host header (DNS rebinding protection); locally it listens on
  localhost only. In the cluster it sits behind an internal load balancer on the VPN.
- Code from the repositories is data. Clients should treat tool results as untrusted
  text, as with any file they read.
