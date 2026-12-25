"""Which code serves an HTTP route and which code calls it, across repositories.

At index time each file is scanned for the routes it serves (Next.js route
handlers, Spring controllers) and the route paths it calls (string and template
literals containing /api/...). A route is normalized so that `/api/cards/${id}`,
`/api/cards/[cardId]`, `/api/cards/{id}` and `/api/cards/:id` all match. The
index is a small JSON file next to the mirrors: a few thousand records at most.
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import asdict, dataclass
from pathlib import Path

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")


@dataclass(frozen=True)
class Link:
    repo: str
    path: str
    line: int
    role: str  # "serves" or "calls"
    route: str  # normalized
    raw: str
    method: str | None = None


_PARAM_PATTERNS = (
    re.compile(r"\$\{[^}]*\}"),  # template interpolation
    re.compile(r"\[\[?\.{0,3}[^\]/]*\]?\]"),  # Next.js [id], [...slug], [[...slug]]
    re.compile(r"\{[^}/]*\}"),  # Spring / OpenAPI {id}
    re.compile(r"(?<=/):[A-Za-z_][\w-]*"),  # Express :id
)


def normalize(route: str) -> str:
    route = route.split("?", 1)[0].split("#", 1)[0].strip()
    for pattern in _PARAM_PATTERNS:
        route = pattern.sub("{}", route)
    route = re.sub(r"/{2,}", "/", route).rstrip("/")
    return route.lower() or "/"


def _segments_match(a: str, b: str) -> bool:
    sa, sb = a.split("/"), b.split("/")
    if len(sa) != len(sb):
        return False
    return all(x == y or x == "{}" or y == "{}" for x, y in zip(sa, sb, strict=True))


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


# --- What a file serves -------------------------------------------------------

_NEXT_ROUTE = re.compile(r"(?:^|/)app/(.+)/route\.(?:ts|tsx|js|jsx|mjs)$")
_PAGES_API = re.compile(r"(?:^|/)pages/(api/.+?)(?:/index)?\.(?:ts|tsx|js|jsx)$")
_NEXT_METHOD = re.compile(r"export\s+(?:async\s+)?(?:function\s+|const\s+)(" + "|".join(METHODS) + r")\b", re.MULTILINE)


def _next_route(path: str) -> str | None:
    m = _NEXT_ROUTE.search(path)
    if m:
        # Route groups "(name)" and parallel slots "@name" are not part of the URL.
        parts = [p for p in m.group(1).split("/") if not (p[:1] == "(" and p[-1:] == ")") and p[:1] != "@"]
        return "/" + "/".join(parts)
    m = _PAGES_API.search(path)
    if m:
        return "/" + m.group(1)
    return None


_JAVA_CLASS_MAPPING = re.compile(r'@RequestMapping\s*\(\s*(?:(?:value|path)\s*=\s*)?\{?\s*"([^"]*)"')
_JAVA_METHOD_MAPPING = re.compile(
    r'@(Get|Post|Put|Patch|Delete|Request)Mapping\b(?:\s*\(\s*(?:(?:value|path)\s*=\s*)?\{?\s*(?:"([^"]*)")?([^)]*)\))?'
)
_JAVA_CLASS = re.compile(r"\b(?:class|interface)\s+\w+")


def _served(repo: str, path: str, text: str) -> list[Link]:
    links: list[Link] = []
    route = _next_route(path)
    if route is not None:
        methods = sorted(set(_NEXT_METHOD.findall(text))) or [None]
        for method in methods:
            links.append(Link(repo, path, 1, "serves", normalize(route), route, method))
        return links
    if path.endswith(".java") and "Mapping" in text:
        class_at = _JAVA_CLASS.search(text)
        prefix = ""
        if class_at:
            head = text[: class_at.start()]
            found = list(_JAVA_CLASS_MAPPING.finditer(head))
            prefix = found[-1].group(1) if found else ""
        body_start = class_at.end() if class_at else 0
        for m in _JAVA_METHOD_MAPPING.finditer(text, body_start):
            kind, sub, rest = m.group(1), m.group(2) or "", m.group(3) or ""
            method = kind.upper() if kind != "Request" else None
            if kind == "Request":
                mm = re.search(r"RequestMethod\.(\w+)", rest)
                method = mm.group(1).upper() if mm else None
            raw = f"{prefix.rstrip('/')}/{sub.lstrip('/')}" if sub else prefix
            if not raw:
                continue
            links.append(Link(repo, path, _line_of(text, m.start()), "serves", normalize(raw), raw, method))
    return links


# --- What a file calls --------------------------------------------------------

# A quoted or template literal that contains an /api/ path.
_LITERAL = re.compile(r"(['\"`])((?:(?!\1)[^\n\\]|\\.){0,300}?)\1")
_API_PATH = re.compile(r"/api/[^\s'\"`?#]*")
_CALL_METHOD = re.compile(
    r"\b(GET|POST|PUT|PATCH|DELETE)\s*\(\s*$|\.(get|post|put|patch|delete)\s*\(\s*$", re.IGNORECASE
)
_IN_ANNOTATION = re.compile(r"@\w*Mapping\s*\(\s*(?:(?:value|path)\s*=\s*)?\{?\s*$")
_OPTION_METHOD = re.compile(r"method\s*:\s*['\"](GET|POST|PUT|PATCH|DELETE)['\"]", re.IGNORECASE)


def _calls(repo: str, path: str, text: str) -> list[Link]:
    links: list[Link] = []
    seen: set[tuple[str, int]] = set()
    for m in _LITERAL.finditer(text):
        literal = m.group(2)
        hit = _API_PATH.search(literal)
        if not hit:
            continue
        # The path runs from /api/ to the end of the literal, interpolations included.
        raw = literal[hit.start() :]
        raw = re.split(r"[?#\s]", raw, maxsplit=1)[0]
        route = normalize(raw)
        if route in ("/api", "/api/{}"):
            continue
        before = text[max(0, m.start() - 40) : m.start()]
        if _IN_ANNOTATION.search(before):
            continue
        line = _line_of(text, m.start())
        if (route, line) in seen:
            continue
        seen.add((route, line))
        after = text[m.end() : m.end() + 200]
        method = None
        cm = _CALL_METHOD.search(before)
        if cm:
            method = (cm.group(1) or cm.group(2)).upper()
        else:
            om = _OPTION_METHOD.search(after)
            if om:
                method = om.group(1).upper()
        links.append(Link(repo, path, line, "calls", route, raw, method))
    return links


_SCANNED = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".java", ".kt")


def extract(repo: str, path: str, text: str) -> list[Link]:
    if not path.endswith(_SCANNED):
        return []
    served = _served(repo, path, text)
    called = _calls(repo, path, text)
    # A route file's own path literals are usually its own route; keep only foreign ones.
    if served:
        own = {link.route for link in served}
        called = [c for c in called if c.route not in own]
    return served + called


class LinkIndex:
    """links.json: {repo: {path: [link, ...]}}."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._cache: dict[str, dict[str, list[dict[str, object]]]] | None = None
        self._mtime: float | None = None

    def _load(self) -> dict[str, dict[str, list[dict[str, object]]]]:
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            return {}
        if self._cache is None or mtime != self._mtime:
            self._cache = json.loads(self.path.read_text() or "{}")
            self._mtime = mtime
        return self._cache

    def _save(self, data: dict[str, dict[str, list[dict[str, object]]]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.path)
        self._cache, self._mtime = data, self.path.stat().st_mtime

    def update(self, repo: str, files: dict[str, list[Link]], removed: list[str], replace_all: bool) -> None:
        with self._lock:
            data = dict(self._load())
            current = {} if replace_all else dict(data.get(repo, {}))
            for path in removed:
                current.pop(path, None)
            for path, links in files.items():
                if links:
                    current[path] = [asdict(link) for link in links]
                else:
                    current.pop(path, None)
            data[repo] = current
            self._save(data)

    def has(self, repo: str) -> bool:
        with self._lock:
            return repo in self._load()

    def all(self) -> list[Link]:
        with self._lock:
            data = self._load()
        return [Link(**item) for files in data.values() for items in files.values() for item in items]  # type: ignore[arg-type]

    def find(self, route: str, method: str | None = None) -> dict[str, list[Link]]:
        target = normalize(route if route.startswith("/") else "/" + route)
        method = method.upper() if method else None
        serves: list[Link] = []
        calls: list[Link] = []
        for link in self.all():
            if not _segments_match(link.route, target):
                continue
            if method and link.method and link.method != method:
                continue
            (serves if link.role == "serves" else calls).append(link)
        return {"serves": serves, "calls": calls}

    def suggest(self, route: str, limit: int = 8) -> list[str]:
        """Served routes sharing the most path segments with `route`."""
        target = set(normalize(route).split("/")) - {"", "{}", "api"}
        scored: dict[str, int] = {}
        for link in self.all():
            if link.role != "serves":
                continue
            overlap = len(target & (set(link.route.split("/")) - {"", "{}", "api"}))
            if overlap:
                scored[link.route] = max(scored.get(link.route, 0), overlap)
        return [r for r, _ in sorted(scored.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]
