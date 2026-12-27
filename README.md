# Mirrorbase

Private, keyword-based code search for Darb, exposed over MCP. It keeps every
repository in `repos.yaml` indexed in Qdrant, so Claude Code, Claude Desktop and
Darb's agents can answer "how does this work?" from the code without a checkout
or a sandbox. It returns code, never answers: the caller's own model explains.

- **Private.** BM25 keyword search built in-process; no code sent anywhere.
- **Current.** Checks each repository's branch every hour and indexes only what changed.
- **Read-only.** Eight MCP tools; secrets are never indexed or served.

Design: [docs/design.md](docs/design.md) · Decision records: [ADR-0001](docs/adr/0001-mirrorbase.md), [ADR-0002 hybrid search, not adopted](docs/adr/0002-hybrid-search.md)

## Run it

Needs Docker and read access to the repositories (here, your `gh` login).

```bash
GITHUB_TOKEN=$(gh auth token) docker compose up -d --build
docker compose logs -f mirrorbase     # first full index: about 1.5 minutes for portal, mobile and ledger
```

That starts two containers from one compose file: `qdrant` (the index, on a volume)
and `mirrorbase` (the MCP server and the hourly sync in one process). The MCP server
listens on `http://localhost:8080/mcp`, on this machine only.

## Connect

**Claude Code**

```bash
claude mcp add --transport http mirrorbase http://localhost:8080/mcp
```

**Claude Desktop** (its remote connectors are called from Anthropic's servers, so a
local or VPN-only address needs a local bridge) in `claude_desktop_config.json`:

```json
{ "mcpServers": { "mirrorbase": { "command": "npx", "args": ["mcp-remote", "http://localhost:8080/mcp"] } } }
```

Then ask, for example: *"Using mirrorbase, how is the IBAN certificate generated in darb-portal?"*

## Tools

| Tool | Use it to |
|---|---|
| `search_code(query, repo?, path?, language?, limit?)` | Find code by identifiers, error messages, routes, table names |
| `find_symbol(name, repo?)` | Where a function or class is defined, and the code that uses it |
| `trace_symbol(name, repo?)` | A function's callers (with the calling line), importers and the functions it calls |
| `find_writers(field, value?, repo?)` | Every line that sets a field or status, e.g. `status` to `FAILED`; reads in `where:` clauses listed apart |
| `find_api_link(route, method?)` | Which code serves an HTTP route and which code calls it, across repositories (mobile → portal, portal → ledger) |
| `read_file(repo, path, start_line?, end_line?)` | Read exact lines at the indexed commit (≤ 400 lines) |
| `list_dir(repo, path?)` | Browse a repository |
| `list_repos()` | Which repositories are indexed, at which commit, last sync |

## Register a repository

Add it to `repos.yaml` and restart (`docker compose restart mirrorbase`). It gets a
full index on the next sync.

```yaml
  - name: darb-ledger
    url: https://github.com/darbpay/darb-ledger.git
    branch: main
    exclude: ["**/fixtures/**"]
```

Lockfiles, build output, binaries and secret files (`.env*`, keys, `.npmrc`) are
always left out; gitleaks drops any chunk with a likely secret.

## Develop

Python 3.13 with [uv](https://docs.astral.sh/uv/). Tests need gitleaks
(`brew install gitleaks`) and, for the end-to-end tests, Qdrant.

```bash
uv sync
docker compose up -d qdrant
QDRANT_URL=http://localhost:6333 uv run pytest          # all tests
uv run pytest -m "not qdrant"                           # without Qdrant
uv run ruff check && uv run ruff format --check && uv run mypy

# Inside the running container:
docker compose exec mirrorbase uv run --no-sync mirrorbase sync      # sync now (--repo NAME, --full)
docker compose exec mirrorbase uv run --no-sync mirrorbase search "iban certificate"
docker compose exec mirrorbase uv run --no-sync mirrorbase repos
```

Settings (environment): `QDRANT_URL`, `MIRRORBASE_DATA_DIR`, `MIRRORBASE_REPOS_FILE`,
`SYNC_INTERVAL_SECONDS` (3600), `MCP_HOST`, `MCP_PORT`, `MCP_ALLOWED_HOSTS`,
`GITHUB_TOKEN`, `GITLEAKS_BIN`. See `.env.example`.

## Eval: required before production

`eval/questions.json` holds 24 real questions with reference answers checked against the
code: 10 from #product-support, 10 people asked Darb Agent, 4 that cross repositories.
Every change to indexing, search, the tools or their instructions must pass it before it
is deployed:

```bash
uv run python eval/run.py            # ~10 minutes; needs the `claude` CLI, logged in
```

Each question is answered by headless Claude with Mirrorbase as its only source, then a
separate Claude call grades the answer against the reference (correct, partly or wrong;
three votes, the middle one counts). The run fails (exit 1) when, compared with
`eval/baseline.json`:

- accuracy drops by more than 2 points (correct = 1, partly = 0.5; the same server scores
  within about 1.5 points from run to run), or
- the median answer time rises by more than 25%, or
- any answer errors or uses a source other than Mirrorbase.

`--url` tests another server (staging); `--set cross-repo` runs one set; `--grade FILE`
re-grades saved answers; `--local DIR` answers from a checkout of the repositories instead,
with the same instructions and grader, as a benchmark (27 Dec: Mirrorbase 11.9 s median and
18.5 points, a local checkout 19.3 s and 17.5 points). When a change is meant to improve results and passes, save it as
the new baseline with `--write-baseline` and commit the file with the change.

Keep the references true: when the code behind a question changes, update its reference in
the same PR. Add a question, with a reference, for each wrong answer found in use.

## Not built yet

Kubernetes manifests, the internal load balancer and VPN access, a read-only
GitHub App instead of a personal token, CI, and contextual chunk headers (needs a
self-hosted LLM on a GPU).
