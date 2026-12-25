"""Which tree-sitter grammar parses a file, and which syntax nodes make a chunk."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath


@dataclass(frozen=True)
class Grammar:
    # tree-sitter-language-pack name.
    name: str
    # Node type -> chunk kind ("function", "class", ...).
    kinds: dict[str, str]
    # Kinds whose body is split into member chunks when the whole is too big.
    containers: frozenset[str] = frozenset({"class", "interface", "enum", "object"})
    # Wrappers to look through ("export function f" is a function).
    wrappers: frozenset[str] = field(default_factory=frozenset)


_JS_KINDS = {
    "function_declaration": "function",
    "generator_function_declaration": "function",
    "class_declaration": "class",
    "abstract_class_declaration": "class",
    "interface_declaration": "interface",
    "type_alias_declaration": "type",
    "enum_declaration": "enum",
    "lexical_declaration": "const",
    "method_definition": "method",
    "public_field_definition": "field",
    "internal_module": "namespace",
    "module": "namespace",
}
_JS_WRAPPERS = frozenset({"export_statement", "ambient_declaration"})

_JAVA_KINDS = {
    "class_declaration": "class",
    "interface_declaration": "interface",
    "enum_declaration": "enum",
    "record_declaration": "class",
    "annotation_type_declaration": "interface",
    "method_declaration": "method",
    "constructor_declaration": "method",
}

_PY_KINDS = {
    "function_definition": "function",
    "class_definition": "class",
}

_KOTLIN_KINDS = {
    "class_declaration": "class",
    "object_declaration": "object",
    "function_declaration": "function",
}

GRAMMARS: dict[str, Grammar] = {
    "typescript": Grammar("typescript", _JS_KINDS, wrappers=_JS_WRAPPERS),
    "tsx": Grammar("tsx", _JS_KINDS, wrappers=_JS_WRAPPERS),
    "javascript": Grammar("javascript", _JS_KINDS, wrappers=_JS_WRAPPERS),
    "java": Grammar("java", _JAVA_KINDS),
    "python": Grammar("python", _PY_KINDS, wrappers=frozenset({"decorated_definition"})),
    "kotlin": Grammar("kotlin", _KOTLIN_KINDS),
}

# Extension -> language name. Languages without a grammar entry are chunked by text.
EXTENSIONS: dict[str, str] = {
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "tsx",
    ".java": "java",
    ".py": "python",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".md": "markdown",
    ".mdx": "markdown",
    ".mdc": "markdown",
    ".sql": "sql",
    ".prisma": "prisma",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".json": "json",
    ".sh": "shell",
    ".bash": "shell",
    ".properties": "properties",
    ".xml": "xml",
    ".gradle": "gradle",
    ".toml": "toml",
    ".graphql": "graphql",
    ".css": "css",
    ".scss": "css",
    ".html": "html",
    ".swift": "swift",
}

_FILENAMES: dict[str, str] = {
    "Dockerfile": "dockerfile",
    "Makefile": "makefile",
}


def language_of(path: str) -> str:
    p = PurePosixPath(path)
    if p.name in _FILENAMES:
        return _FILENAMES[p.name]
    return EXTENSIONS.get(p.suffix.lower(), "text")
