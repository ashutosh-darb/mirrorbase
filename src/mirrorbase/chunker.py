"""Splits a file into chunks a person would recognise: functions, classes, sections.

Code with a grammar is parsed with tree-sitter: each top-level declaration is a
chunk, a container too big for one chunk gives a short header chunk plus one
chunk per member, and anything still too big is cut into line windows. The code
between declarations (imports, top-level statements) becomes "block" chunks.
Markdown is split by heading, Prisma by model, everything else by line windows.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import cache

import tree_sitter as ts
import tree_sitter_language_pack as tslp

from mirrorbase.languages import GRAMMARS, Grammar, language_of
from mirrorbase.tokenize import identifiers

MAX_LINES = 120
WINDOW_LINES = 60
WINDOW_OVERLAP = 10
HEADER_LINES = 15
MIN_BLOCK_LINES = 3


@dataclass
class Chunk:
    path: str
    language: str
    kind: str
    symbol: str | None
    # 1-based, inclusive.
    start_line: int
    end_line: int
    text: str
    identifiers: list[str] = field(default_factory=list)


@cache
def _parser(name: str) -> ts.Parser:
    return ts.Parser(tslp.get_language(name))


def chunk_file(path: str, text: str) -> list[Chunk]:
    language = language_of(path)
    lines = text.splitlines()
    if not lines:
        return []
    grammar = GRAMMARS.get(language)
    if grammar is not None:
        try:
            spans = _code_spans(grammar, text.encode())
        except Exception:
            spans = None
        if spans is not None:
            return _finish(path, language, lines, spans)
    if language == "markdown":
        return _finish(path, language, lines, _heading_spans(lines))
    if language == "prisma":
        return _finish(path, language, lines, _prisma_spans(lines))
    return _finish(path, language, lines, _window_spans(1, len(lines), "block", None))


# A span is (start line, end line, kind, symbol), 1-based inclusive.
Span = tuple[int, int, str, str | None]


def _finish(path: str, language: str, lines: list[str], spans: list[Span]) -> list[Chunk]:
    chunks: list[Chunk] = []
    for start, end, kind, symbol in spans:
        body = "\n".join(lines[start - 1 : end])
        if not body.strip():
            continue
        chunks.append(
            Chunk(
                path=path,
                language=language,
                kind=kind,
                symbol=symbol,
                start_line=start,
                end_line=end,
                text=body,
                identifiers=identifiers(body),
            )
        )
    return chunks


def _window_spans(start: int, end: int, kind: str, symbol: str | None) -> list[Span]:
    if end - start + 1 <= MAX_LINES:
        return [(start, end, kind, symbol)]
    spans: list[Span] = []
    step = WINDOW_LINES - WINDOW_OVERLAP
    s = start
    while s <= end:
        e = min(s + WINDOW_LINES - 1, end)
        spans.append((s, e, kind, symbol))
        if e == end:
            break
        s += step
    return spans


def _name(node: ts.Node) -> str | None:
    named = node.child_by_field_name("name")
    if named is not None and named.text:
        return named.text.decode(errors="replace")
    if node.type == "lexical_declaration":
        for child in node.named_children:
            if child.type == "variable_declarator":
                inner = child.child_by_field_name("name")
                if inner is not None and inner.text:
                    return inner.text.decode(errors="replace")
    # Kotlin keeps its names in an unlabelled identifier child.
    for child in node.named_children:
        if child.type in ("type_identifier", "simple_identifier", "identifier") and child.text:
            return child.text.decode(errors="replace")
    return None


def _kind(grammar: Grammar, node: ts.Node) -> str | None:
    kind = grammar.kinds.get(node.type)
    if kind == "const":
        # "const f = () => ..." is a function in all but name.
        for child in node.named_children:
            if child.type == "variable_declarator":
                value = child.child_by_field_name("value")
                if value is not None and value.type in ("arrow_function", "function_expression", "function"):
                    return "function"
    return kind


def _unwrap(grammar: Grammar, node: ts.Node) -> ts.Node:
    while node.type in grammar.wrappers:
        inner = [c for c in node.named_children if c.type in grammar.kinds or c.type in grammar.wrappers]
        if not inner:
            break
        node = inner[-1]
    return node


def _body(node: ts.Node) -> ts.Node | None:
    body = node.child_by_field_name("body")
    if body is not None:
        return body
    for child in node.named_children:
        if child.type in ("class_body", "enum_body", "interface_body", "block", "object_type"):
            return child
    return None


def _lines(node: ts.Node) -> tuple[int, int]:
    end_row = node.end_point[0]
    # A node ending at column 0 ends on the line before.
    if node.end_point[1] == 0 and end_row > node.start_point[0]:
        end_row -= 1
    return node.start_point[0] + 1, end_row + 1


def _declaration_spans(grammar: Grammar, node: ts.Node, outer: ts.Node, parent: str | None) -> list[Span]:
    """Spans for one declaration; `outer` is the node with its export or decorators."""
    kind = _kind(grammar, node) or "block"
    name = _name(node)
    symbol = f"{parent}.{name}" if parent and name else name
    start, end = _lines(outer)
    if end - start + 1 <= MAX_LINES:
        return [(start, end, kind, symbol)]
    body = _body(node) if kind in grammar.containers else None
    if body is None:
        return _window_spans(start, end, kind, symbol)
    members = [c for c in body.named_children if _unwrap(grammar, c).type in grammar.kinds]
    if not members:
        return _window_spans(start, end, kind, symbol)
    spans: list[Span] = [(start, min(start + HEADER_LINES - 1, _lines(members[0])[0] - 1, end), kind, symbol)]
    for member in members:
        spans.extend(_declaration_spans(grammar, _unwrap(grammar, member), member, symbol))
    return spans


def _code_spans(grammar: Grammar, source: bytes) -> list[Span]:
    root = _parser(grammar.name).parse(source).root_node
    total = root.end_point[0] + 1
    spans: list[Span] = []
    gap_start = 1
    for child in root.named_children:
        node = _unwrap(grammar, child)
        if node.type not in grammar.kinds:
            continue
        start, end = _lines(child)
        if start - gap_start >= MIN_BLOCK_LINES:
            spans.extend(_window_spans(gap_start, start - 1, "block", None))
        spans.extend(_declaration_spans(grammar, node, child, None))
        gap_start = end + 1
    if total - gap_start + 1 >= MIN_BLOCK_LINES:
        spans.extend(_window_spans(gap_start, total, "block", None))
    return spans


_HEADING = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")


def _heading_spans(lines: list[str]) -> list[Span]:
    starts: list[tuple[int, str | None]] = [(1, None)]
    in_fence = False
    for i, line in enumerate(lines, start=1):
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
        if in_fence:
            continue
        m = _HEADING.match(line)
        if m and i > 1:
            starts.append((i, m.group(2)))
        elif m and i == 1:
            starts[0] = (1, m.group(2))
    spans: list[Span] = []
    for idx, (start, title) in enumerate(starts):
        end = starts[idx + 1][0] - 1 if idx + 1 < len(starts) else len(lines)
        spans.extend(_window_spans(start, end, "section", title))
    return spans


_PRISMA_BLOCK = re.compile(r"^(model|enum|type|view|generator|datasource)\s+(\w+)\s*\{")


def _prisma_spans(lines: list[str]) -> list[Span]:
    spans: list[Span] = []
    i = 0
    gap_start = 1
    while i < len(lines):
        m = _PRISMA_BLOCK.match(lines[i])
        if not m:
            i += 1
            continue
        start = i + 1
        j = i
        while j < len(lines) and not lines[j].startswith("}"):
            j += 1
        end = min(j + 1, len(lines))
        if start - gap_start >= MIN_BLOCK_LINES:
            spans.extend(_window_spans(gap_start, start - 1, "block", None))
        kind = "model" if m.group(1) in ("model", "view", "type") else m.group(1)
        spans.extend(_window_spans(start, end, kind, m.group(2)))
        gap_start = end + 1
        i = end
    if len(lines) - gap_start + 1 >= MIN_BLOCK_LINES:
        spans.extend(_window_spans(gap_start, len(lines), "block", None))
    return spans
