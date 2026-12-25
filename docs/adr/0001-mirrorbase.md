# ADR-0001: Mirrorbase, private keyword search over MCP

**Status**: Proposed · **Date**: 2026-12-25 · **Proposal**: https://claude.ai/artifact/HytZbV5BNPJXBHX6cVaL1G

## Context

Darb Agent answers code questions by starting a full sandbox: a gVisor pod with the
repository, its dependencies, databases and emulators. Measured over 33 jobs
(8–21 Dec 2026), a question took about 4.5 minutes on average and 7.5–12 minutes
when no sandbox was warm, although none of those runs changed code or ran the app.
Most of that time is starting the sandbox and paging through code turn by turn.

The platform team's concerns about agents (16 Dec): agents that read production must
not sit next to the orchestrator's keys, and triage must still be able to read code.

## Decision

1. **A separate service, Mirrorbase**, in its own repository, that indexes the
   repositories listed in `repos.yaml` and serves them over MCP.
2. **Keyword search (BM25) only.** Tokens are built in-process (identifiers kept whole
   and split into words); Qdrant stores them as sparse vectors and applies IDF. No
   embedding model: no code leaves Darb's network to build the index. (Amended by
   [ADR-0002](0002-hybrid-search.md): a self-hosted embedding model, still in-process.)
3. **Qdrant, self-hosted**, one collection behind an alias so a later layout (for
   example hybrid search with a self-hosted embedding model) can be built beside it.
4. **Results only.** The MCP tools return code with repository, commit, path and lines;
   the caller's model explains. Mirrorbase holds no model key.
5. **Hourly polling.** No webhook and no change in the indexed repositories; GitHub
   is only called outbound. Indexes are at most about an hour behind the branch.
6. **Read-only, secrets out.** Read access to code is the only credential. Secret files
   are never indexed; gitleaks drops likely secrets before storing and redacts them
   when serving.
7. **Access by network.** No tokens: in the cluster, an internal load balancer reachable
   only on the company VPN; locally, localhost.
8. **One process** for the MCP server and the sync, with Qdrant beside it in one
   compose file (locally) or one namespace (cluster).

## Consequences

- Questions no longer need a sandbox: in local measurements a search takes tens of
  milliseconds, so answer time is the caller's own model turns.
- Agents read code through a tool with no keys near them, which answers both of the
  platform team's concerns.
- Keyword search needs a shared word between question and code. Callers rephrase;
  `find_symbol` follows exact names; hybrid search can be added behind the alias if
  tests on real questions show misses.
- Anyone on the VPN can read every registered repository; access is all or nothing.
- The orchestrator's own git mirrors are unaffected: they check and push agent commits
  and need write access and full git; Mirrorbase only serves search.

## Open

- Which VPN people use and whether it routes into the cluster's network.
- Which cluster hosts it: the staging pilot cluster or a dedicated one.
- A read-only GitHub App for the cluster in place of a personal token.
