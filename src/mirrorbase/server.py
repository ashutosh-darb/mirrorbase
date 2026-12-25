"""The MCP server: read-only tools over the index and the mirrors. Results only.

Every result names the repository, the commit it was read at, the file and the
lines, so the caller can cite them and read further with read_file.
"""

from __future__ import annotations

import re
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as MCPToolError
from mcp.server.transport_security import TransportSecuritySettings
from qdrant_client import models

from mirrorbase import bm25, secret_scan
from mirrorbase.config import RepoConfig, Settings, is_secret_path
from mirrorbase.indexer import Indexer
from mirrorbase.store import build_filter
from mirrorbase.tokenize import tokenize

MAX_RESULTS = 50
SNIPPET_LINES = 40
SNIPPET_CHARS = 2400
MAX_READ_LINES = 400
MAX_READ_BYTES = 64 * 1024
# Candidates fetched from Qdrant before re-ranking.
CANDIDATES = 200
# Extra file paths listed after the top results.
ALSO_IN = 10
# Chunks scanned by trace_symbol and find_writers.
SCAN_LIMIT = 1000
_NOT_CALLS = frozenset(
    [
        *("if", "for", "while", "switch", "return", "function", "typeof", "new", "await", "catch"),
        *("super", "this", "async", "import", "export", "require", "console", "yield", "else"),
        *("case", "throw", "delete", "void", "instanceof", "sizeof", "synchronized"),
    ]
)
_IDENT = re.compile(r"^[A-Za-z_$][\w$]*$")
WRITER_CANDIDATES = 800
_FILTER_OPERATOR = re.compile(
    r"^\s*\{\s*(not|in|notIn|equals|contains|startsWith|endsWith|gt|gte|lt|lte|has|some|every)\b"
)
_WRITE_CALL = re.compile(r"\.(update|updateMany|create|createMany|upsert|insert|save|set|patch)\s*\(|\bdata\s*:")

# Re-ranking: tests and docs mention a name many times, so they would outrank the
# code itself on keyword counts alone; a chunk whose own name is in the query is
# usually what the caller is after.
TEST_WEIGHT = 0.6
DOC_WEIGHT = 0.75
NAME_WEIGHT = 1.6
_TEST_PATH = re.compile(
    r"(^|/)(__tests__|__mocks__|tests?|spec|e2e|fixtures?)/|\.(test|spec|stories)\.[a-z]+$|Tests?\.(java|kt)$"
)

INSTRUCTIONS = """\
Mirrorbase searches Darb's code (darb-portal, darb-mobile, darb-ledger). It returns code,
never answers: you explain, from what you read.

HOW TO SEARCH
- search_code is keyword-based (BM25). Put the words the code would use in the query:
  likely function, component, table, field, enum, route and error names, plus a plain
  description. "stop a card" -> "freeze card status block". Run independent searches in
  the same turn. Check also_in: other files that matched beyond the top results.
- find_symbol: where a name is defined and which chunks mention it.
- trace_symbol: a function's callers, importers and the functions it calls. Use it to find
  every code path that reaches the behaviour, not just the first one.
- find_writers: every place that sets a field or status (e.g. field "status", value
  "FAILED"). Use it for "why does X become Y", "what changes Z", "what causes".
- find_api_link: for anything crossing apps or services (mobile -> portal API, portal ->
  ledger). Give a route like /api/admin/treasury; it returns the handler and the callers
  in every repository.
- read_file: read the exact lines before you rely on them.

BEFORE YOU ANSWER (accuracy comes first)
1. If the question is about why something happens or what causes it, check every writer
   of the state involved (find_writers) and every caller (trace_symbol); more than one
   path is common: jobs, webhooks, retries, admin actions, mobile and web.
2. If the answer depends on another app or service, follow the route with find_api_link.
3. Only state what the code you read shows. Cite only lines you read.

ANSWER LENGTH (default): at most 80 words. The direct answer in 2-4 short plain-language
sentences, then at most 3 key files as repo:path:lines. No headings, no long bullet
lists, no background the person did not ask for. Write a longer, detailed answer only
when the person asks for it (for example "explain in detail", "walk me through", "full
explanation"). If the code does not settle the question, say so in one sentence.
"""


class ToolError(MCPToolError):
    """A refusal or bad input; the message reaches the caller."""


def _snippet(text: str) -> tuple[str, bool]:
    lines = text.split("\n")
    cut = "\n".join(lines[:SNIPPET_LINES])
    truncated = len(lines) > SNIPPET_LINES or len(cut) > SNIPPET_CHARS
    return cut[:SNIPPET_CHARS], truncated


def is_test_path(path: str) -> bool:
    return _TEST_PATH.search(path) is not None


def rank_weight(payload: dict[str, Any], query_tokens: set[str]) -> float:
    weight = 1.0
    path = str(payload.get("path", ""))
    if is_test_path(path):
        weight *= TEST_WEIGHT
    elif payload.get("language") == "markdown":
        weight *= DOC_WEIGHT
    name = str(payload.get("symbol_name") or "").lower()
    if name and name in query_tokens:
        weight *= NAME_WEIGHT
    return weight


def _is_filter(lines: list[str], offset: int, field: str) -> bool:
    """True when `field: ...` on this line is inside a where clause or uses a filter operator."""
    line = lines[offset]
    after = line.split(f"{field}:", 1)[-1] if f"{field}:" in line else line.split(field, 1)[-1].lstrip(" :")
    if _FILTER_OPERATOR.match(after):
        return True
    window = "\n".join(lines[max(0, offset - 8) : offset]) + "\n" + line.split(field, 1)[0]
    last_where = max(
        window.rfind("where:"), window.rfind("where :"), window.rfind("findMany("), window.rfind("findFirst(")
    )
    last_write = max((m.end() for m in _WRITE_CALL.finditer(window)), default=-1)
    return last_where > last_write


def _location(payload: dict[str, Any], commit: str | None = None) -> dict[str, Any]:
    return {
        "repo": payload.get("repo"),
        "commit": commit or payload.get("commit"),
        "path": payload.get("path"),
        "lines": [payload.get("start_line"), payload.get("end_line")],
        "symbol": payload.get("symbol"),
        "kind": payload.get("kind"),
        "language": payload.get("language"),
    }


def _clean_path(path: str) -> str:
    clean = path.strip().strip("/")
    if ".." in clean.split("/") or "\0" in clean:
        raise ToolError("path must be relative to the repository root, without '..'")
    return clean


class Tools:
    """The tools' logic, separate from MCP so it can be tested directly."""

    def __init__(self, settings: Settings, indexer: Indexer) -> None:
        self.settings = settings
        self.indexer = indexer
        self.store = indexer.store
        self.state = indexer.state

    def _repos(self) -> dict[str, RepoConfig]:
        return {r.name: r for r in self.settings.repos()}

    def _repo(self, name: str) -> RepoConfig:
        repos = self._repos()
        if name not in repos:
            raise ToolError(f"unknown repo '{name}'; known: {', '.join(sorted(repos)) or 'none'}")
        return repos[name]

    def search_code(
        self,
        query: str,
        repo: str | None = None,
        path: str | None = None,
        language: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        if repo:
            self._repo(repo)
        tokens = tokenize(query)
        if not tokens:
            raise ToolError("the query has no searchable words")
        limit = max(1, min(limit, MAX_RESULTS))
        indices, values = bm25.query_vector(tokens)
        flt = build_filter(repo=repo, path=_clean_path(path) if path else None, language=language)
        hits = self.store.search(indices, values, flt, max(CANDIDATES, limit))
        query_tokens = set(tokens)
        ordered = sorted(hits, key=lambda h: h.score * rank_weight(h.payload, query_tokens), reverse=True)
        ranked = ordered[:limit]
        commits = self._commits()
        results = []
        for hit in ranked:
            snippet, truncated = _snippet(str(hit.payload.get("text", "")))
            score = hit.score * rank_weight(hit.payload, query_tokens)
            location = _location(hit.payload, commits.get(str(hit.payload.get("repo"))))
            results.append({**location, "score": round(score, 3), "snippet": snippet, "truncated": truncated})
        # Other files that matched beyond the top results: a second code path is often here.
        shown = {(r["repo"], r["path"]) for r in results}
        also_in: list[str] = []
        for hit in ordered[limit:]:
            key = (str(hit.payload.get("repo")), str(hit.payload.get("path")))
            if key in shown or is_test_path(key[1]):
                continue
            shown.add(key)
            also_in.append(f"{key[0]}:{key[1]}")
            if len(also_in) >= ALSO_IN:
                break
        out: dict[str, Any] = {
            "query": query,
            "count": len(results),
            "files": len({(r["repo"], r["path"]) for r in results}),
            "results": results,
            "also_in": also_in,
        }
        if not results:
            out["hint"] = "No matches. Try the identifiers, route or error text the code would contain."
        elif all(is_test_path(str(r["path"])) or r["language"] == "markdown" for r in results):
            out["hint"] = "Only tests or docs matched. Take the names they use and try find_symbol or trace_symbol."
        return out

    def _commits(self) -> dict[str, str]:
        """The commit each repository is indexed at; a chunk keeps the commit it was written at."""
        return {name: st.commit for name, st in self.state.all().items() if st.commit}

    def find_symbol(self, name: str, repo: str | None = None, limit: int = 20) -> dict[str, Any]:
        name = name.strip()
        if not name:
            raise ToolError("name is required")
        if repo:
            self._repo(repo)
        limit = max(1, min(limit, MAX_RESULTS))
        base = build_filter(repo=repo)
        must = list(base.must) if base and isinstance(base.must, list) else []
        definitions_filter = models.Filter(
            must=must,
            should=[
                models.FieldCondition(key="symbol", match=models.MatchValue(value=name)),
                models.FieldCondition(key="symbol_name", match=models.MatchValue(value=name)),
            ],
        )
        definitions = self.store.scroll(definitions_filter, limit)
        defined = {(d.get("repo"), d.get("path"), d.get("start_line")) for d in definitions}
        references_filter = models.Filter(
            must=[*must, models.FieldCondition(key="identifiers", match=models.MatchValue(value=name))]
        )
        references = [
            r
            for r in self.store.scroll(references_filter, limit + len(definitions))
            if (r.get("repo"), r.get("path"), r.get("start_line")) not in defined
        ][:limit]

        commits = self._commits()

        def with_snippet(payload: dict[str, Any], lines: int) -> dict[str, Any]:
            text = str(payload.get("text", ""))
            location = _location(payload, commits.get(str(payload.get("repo"))))
            return {**location, "snippet": "\n".join(text.split("\n")[:lines])[:SNIPPET_CHARS]}

        return {
            "name": name,
            "definitions": [with_snippet(d, SNIPPET_LINES) for d in definitions],
            "references": [with_snippet(r, 8) for r in references],
        }

    def read_file(
        self, repo: str, path: str, start_line: int | None = None, end_line: int | None = None
    ) -> dict[str, Any]:
        config = self._repo(repo)
        clean = _clean_path(path)
        if not clean or is_secret_path(clean):
            raise ToolError("this file cannot be read")
        commit = self.state.get(repo).commit
        if commit is None:
            raise ToolError(f"repo '{repo}' has not been indexed yet")
        blob = self.indexer.mirror(config).read_file(commit, clean)
        if blob is None:
            raise ToolError(f"no file '{clean}' in {repo} at {commit[:12]}")
        if b"\0" in blob[:8192]:
            raise ToolError("binary file")
        lines = blob.decode("utf-8", errors="replace").split("\n")
        total = len(lines)
        start = max(1, start_line or 1)
        end = min(total, end_line or total, start + MAX_READ_LINES - 1)
        if start > total:
            raise ToolError(f"the file has {total} lines")
        text = "\n".join(lines[start - 1 : end])
        if len(text.encode()) > MAX_READ_BYTES:
            text = text.encode()[:MAX_READ_BYTES].decode(errors="ignore")
            end = start + text.count("\n")
        findings = secret_scan.scan({clean: text}, self.settings.gitleaks_bin)
        text = secret_scan.redact_lines(text, findings)
        return {
            "repo": repo,
            "commit": commit,
            "path": clean,
            "lines": [start, end],
            "total_lines": total,
            "truncated": end < total,
            "text": text,
        }

    def list_dir(self, repo: str, path: str = "") -> dict[str, Any]:
        config = self._repo(repo)
        clean = _clean_path(path) if path else ""
        commit = self.state.get(repo).commit
        if commit is None:
            raise ToolError(f"repo '{repo}' has not been indexed yet")
        try:
            entries = self.indexer.mirror(config).list_dir(commit, clean)
        except Exception as error:
            raise ToolError(f"no folder '{clean}' in {repo}") from error
        return {
            "repo": repo,
            "commit": commit,
            "path": clean,
            "entries": [
                {"path": e.path, "type": "dir" if e.kind == "tree" else "file", "size": e.size}
                for e in entries
                if e.kind in ("tree", "blob") and not is_secret_path(e.path)
            ],
        }

    def _repo_must(self, repo: str | None) -> list[models.Condition]:
        if repo:
            self._repo(repo)
            return [models.FieldCondition(key="repo", match=models.MatchValue(value=repo))]
        return []

    def _brief(self, payload: dict[str, Any], commits: dict[str, str], **extra: Any) -> dict[str, Any]:
        return {
            **_location(payload, commits.get(str(payload.get("repo")))),
            "test": is_test_path(str(payload.get("path"))),
            **extra,
        }

    def trace_symbol(self, name: str, repo: str | None = None, limit: int = 25) -> dict[str, Any]:
        name = name.strip()
        short = name.rsplit(".", 1)[-1]
        if not _IDENT.match(short):
            raise ToolError("name must be an identifier, e.g. issueIbanCertificate or LedgerService.post")
        must = self._repo_must(repo)
        limit = max(1, min(limit, MAX_RESULTS))
        commits = self._commits()
        definitions = self.store.scroll(
            models.Filter(
                must=must,
                should=[
                    models.FieldCondition(key="symbol", match=models.MatchValue(value=name)),
                    models.FieldCondition(key="symbol_name", match=models.MatchValue(value=short)),
                ],
            ),
            10,
        )
        defined = {(d.get("repo"), d.get("path"), d.get("start_line")) for d in definitions}
        escaped = re.escape(short)
        call_re = re.compile(rf"(?<![\w$]){escaped}\s*(?:<[^>()]*>)?\s*\(|<{escaped}\b|\bnew\s+{escaped}\b")
        import_re = re.compile(rf"\bimport\b[^;\n]*\b{escaped}\b|\brequire\([^)]*\)[^;\n]*\b{escaped}\b")
        callers: list[dict[str, Any]] = []
        importers: list[dict[str, Any]] = []
        candidates = self.store.scroll(
            models.Filter(must=[*must, models.FieldCondition(key="identifiers", match=models.MatchValue(value=short))]),
            SCAN_LIMIT,
        )
        for chunk in candidates:
            if (chunk.get("repo"), chunk.get("path"), chunk.get("start_line")) in defined:
                continue
            lines = str(chunk.get("text", "")).split("\n")
            start = int(chunk.get("start_line") or 1)
            for offset, line in enumerate(lines):
                if call_re.search(line) and not re.search(
                    rf"\b(function|def|class|interface|type)\s+{escaped}\b", line
                ):
                    callers.append(self._brief(chunk, commits, call_line=start + offset, code=line.strip()[:200]))
                    break
                if import_re.search(line):
                    importers.append({"repo": chunk.get("repo"), "path": chunk.get("path"), "line": start + offset})
                    break
        unique: dict[tuple[Any, Any], dict[str, Any]] = {}
        for c in callers:
            unique.setdefault((c["path"], c["call_line"]), c)
        callers = sorted(unique.values(), key=lambda c: (c["test"], str(c["repo"]), str(c["path"])))
        callees: list[dict[str, Any]] = []
        names: set[str] = set()
        for d in definitions[:2]:
            for m in re.finditer(
                r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*\(|\.([A-Za-z_$][\w$]*)\s*\(", str(d.get("text", ""))
            ):
                found = m.group(1) or m.group(2)
                if found and found not in _NOT_CALLS and found != short:
                    names.add(found)
        if names and definitions:
            home = definitions[0].get("repo")
            found_defs: dict[str, list[dict[str, Any]]] = {}
            for c in self.store.scroll(
                models.Filter(
                    must=[
                        models.FieldCondition(key="repo", match=models.MatchValue(value=str(home))),
                        models.FieldCondition(key="symbol_name", match=models.MatchAny(any=sorted(names)[:200])),
                    ]
                ),
                400,
            ):
                if not is_test_path(str(c.get("path"))):
                    found_defs.setdefault(str(c.get("symbol_name")), []).append(c)
            # A name defined in more than two files is ambiguous (build, error, get): leave it out.
            for found in sorted(found_defs):
                defs = found_defs[found]
                if len({d.get("path") for d in defs}) <= 2:
                    callees.extend(self._brief(d, commits) for d in defs[:2])
        return {
            "name": name,
            "definitions": [self._brief(d, commits, snippet=_snippet(str(d.get("text", "")))[0]) for d in definitions],
            "callers": callers[:limit],
            "callers_total": len(callers),
            "importers": importers[:limit],
            "callees": callees[:limit],
            "scanned": len(candidates),
            "complete": len(candidates) < SCAN_LIMIT,
        }

    def find_writers(
        self,
        field: str,
        value: str | None = None,
        repo: str | None = None,
        limit: int = 25,
        include_tests: bool = False,
    ) -> dict[str, Any]:
        field = field.strip()
        value = value.strip().strip("'\"") if value else None
        if not _IDENT.match(field):
            raise ToolError("field must be an identifier, e.g. status or errorMessage")
        must = [*self._repo_must(repo), models.FieldCondition(key="identifiers", match=models.MatchValue(value=field))]
        limit = max(1, min(limit, MAX_RESULTS))
        f = re.escape(field)
        patterns = [
            ("assignment", re.compile(rf"(?:\.|->){f}\s*(?:=(?!=)|\+=|-=)")),
            ("object", re.compile(rf"(?<![\w$.]){f}\s*:(?!:)")),
            ("setter", re.compile(rf"\bset{re.escape(field[:1].upper() + field[1:])}\s*\(")),
            ("sql", re.compile(rf"\bSET\b[^;]*?\b{f}\b\s*=", re.IGNORECASE)),
        ]
        value_re = re.compile(rf"(?<![\w$]){re.escape(value)}(?![\w$])") if value else None
        # The most relevant chunks first: BM25 on the field, the value and write words.
        tokens = tokenize(f"{field} {value or ''} update create set data")
        indices, values = bm25.query_vector(tokens)
        hits = self.store.search(indices, values, models.Filter(must=must), WRITER_CANDIDATES)
        commits = self._commits()
        writes: list[dict[str, Any]] = []
        filters: list[dict[str, Any]] = []
        tests = 0
        for hit in hits:
            chunk = hit.payload
            text = str(chunk.get("text", ""))
            if value_re and not value_re.search(text):
                continue
            is_test = is_test_path(str(chunk.get("path")))
            lines = text.split("\n")
            start = int(chunk.get("start_line") or 1)
            for offset, line in enumerate(lines):
                kind = next((k for k, p in patterns if p.search(line)), None)
                if kind is None:
                    continue
                if is_test:
                    tests += 1
                    if not include_tests:
                        continue
                entry = self._brief(
                    chunk,
                    commits,
                    line=start + offset,
                    how=kind,
                    code=line.strip()[:200],
                    value_on_line=bool(value_re and value_re.search(line)),
                )
                (filters if kind == "object" and _is_filter(lines, offset, field) else writes).append(entry)
        # Value set on the line itself first, then conditional writes in code that mentions the value.
        writes.sort(key=lambda w: (not w["value_on_line"], w["test"], str(w["repo"]), str(w["path"]), w["line"]))
        return {
            "field": field,
            "value": value,
            "writes": writes[:limit],
            "writes_total": len(writes),
            "filters_and_reads": filters[: min(limit, 10)],
            "in_tests": tests,
            "scanned": len(hits),
            "complete": len(hits) < WRITER_CANDIDATES,
        }

    def find_api_link(self, route: str, method: str | None = None) -> dict[str, Any]:
        route = route.strip()
        if "/" not in route:
            raise ToolError("route must be a path, e.g. /api/admin/treasury or /api/accounts/{id}")
        found = self.indexer.links.find(route, method)

        def view(link: Any) -> dict[str, Any]:
            return {
                "repo": link.repo,
                "path": link.path,
                "line": link.line,
                "method": link.method,
                "route": link.raw,
                "test": is_test_path(link.path),
            }

        serves = [view(link) for link in found["serves"]]
        calls = sorted((view(link) for link in found["calls"]), key=lambda c: (c["test"], c["repo"], c["path"]))
        out: dict[str, Any] = {"route": route, "handlers": serves, "callers": calls[:50], "callers_total": len(calls)}
        if not serves and not calls:
            out["suggestions"] = self.indexer.links.suggest(route)
        return out

    def list_repos(self) -> dict[str, Any]:
        states = self.state.all()
        repos = []
        for config in self.settings.repos():
            st = states.get(config.name)
            repos.append(
                {
                    "repo": config.name,
                    "branch": config.branch,
                    "commit": st.commit if st else None,
                    "synced_at": st.synced_at if st else None,
                    "checked_at": st.checked_at if st else None,
                    "files": st.files if st else 0,
                    "chunks": st.chunks if st else 0,
                    "error": st.error if st else None,
                }
            )
        return {"repos": repos}


def build_server(settings: Settings, tools: Tools) -> MCPServer:
    server: MCPServer = MCPServer(name="mirrorbase", instructions=INSTRUCTIONS)

    @server.tool()
    def search_code(
        query: str, repo: str | None = None, path: str | None = None, language: str | None = None, limit: int = 10
    ) -> dict[str, Any]:
        """Search the code by keywords (BM25). Put the words the code would contain in the
        query: identifiers, field and enum names, route paths, error text, plus a plain
        description.

        Optional filters: repo (see list_repos), path (a folder or file), language
        (typescript, tsx, java, sql, markdown, ...). Returns ranked chunks with repo, commit,
        path, lines, symbol and a snippet (code ranks above tests and docs), and also_in:
        more files that matched beyond the top results. limit is at most 50.
        """
        return tools.search_code(query, repo, path, language, limit)

    @server.tool()
    def find_symbol(name: str, repo: str | None = None, limit: int = 20) -> dict[str, Any]:
        """Where a function, class, type or method is defined, and the chunks that use it.

        name is the exact identifier, e.g. issueIbanCertificate or LedgerService.post.
        """
        return tools.find_symbol(name, repo, limit)

    @server.tool()
    def trace_symbol(name: str, repo: str | None = None, limit: int = 25) -> dict[str, Any]:
        """Follow a function or component through the code: its definitions, every caller
        (with the calling line), the files that import it, and the functions it calls.

        Use it to find all code paths that reach a behaviour. name is the exact identifier.
        complete=false means only the first 1000 mentions were scanned.
        """
        return tools.trace_symbol(name, repo, limit)

    @server.tool()
    def find_writers(
        field: str, value: str | None = None, repo: str | None = None, limit: int = 25, include_tests: bool = False
    ) -> dict[str, Any]:
        """Every line that sets a field, optionally to a specific value, across the code:
        object literals in create/update calls, assignments, setters and SQL SET.

        Example: field "status", value "FAILED". Use it for "why does X become Y" and "what
        causes" questions. With a value, lines that set it directly come first, then writes in
        code that mentions the value (e.g. errorMessage: event.type under if (event.type ===
        'email.bounced')). filters_and_reads lists where: clauses that only read it; tests are
        left out unless include_tests.
        """
        return tools.find_writers(field, value, repo, limit, include_tests)

    @server.tool()
    def find_api_link(route: str, method: str | None = None) -> dict[str, Any]:
        """Which code serves an HTTP route and which code calls it, in every repository.

        route is a path such as /api/admin/treasury or /api/accounts/{id}; parameters in any
        form ({id}, [id], ${id}, :id) match. Use it for mobile -> portal and portal ->
        ledger questions. With no match, suggestions lists the closest served routes.
        """
        return tools.find_api_link(route, method)

    @server.tool()
    def read_file(repo: str, path: str, start_line: int | None = None, end_line: int | None = None) -> dict[str, Any]:
        """Read exact lines of a file at the indexed commit (at most 400 lines per call)."""
        return tools.read_file(repo, path, start_line, end_line)

    @server.tool()
    def list_dir(repo: str, path: str = "") -> dict[str, Any]:
        """List the files and folders in a folder of a repository ('' is the root)."""
        return tools.list_dir(repo, path)

    @server.tool()
    def list_repos() -> dict[str, Any]:
        """The indexed repositories, the commit each is at, and when each was last synced."""
        return tools.list_repos()

    return server


def transport_security(settings: Settings) -> TransportSecuritySettings:
    hosts = settings.mcp_allowed_hosts
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=[f"http://{h}" for h in hosts] + [f"https://{h}" for h in hosts],
    )
