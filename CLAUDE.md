# CLAUDE.md

Mirrorbase: private keyword code search over MCP. See README.md and docs/design.md.

- Checks: `uv run ruff check`, `uv run ruff format --check`, `uv run mypy src`,
  `QDRANT_URL=http://localhost:6333 uv run pytest`.
- Any change to indexing, search, the MCP tools or their instructions must pass the eval
  before it is deployed: `uv run python eval/run.py` against a server running the change
  (see README, "Eval"). Report its result in the PR. Do not lower the baseline or loosen
  the tolerances to make a change pass.
- When code behind an eval question changes, update that question's reference.
