"""Code-aware tokens for BM25.

Code names things in camelCase, PascalCase, snake_case and kebab-case. A question
says "iban certificate". So each identifier is kept whole (for exact matches)
and also split into its words.
"""

from __future__ import annotations

import re

# Letters, digits and underscores, including non-Latin scripts (Arabic comments).
_WORD = re.compile(r"\w+", re.UNICODE)
# Splits a camelCase or PascalCase word: "parseHTTPResponse2" -> parse, HTTP, Response, 2.
_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+|[^\W\d_A-Za-z]+", re.UNICODE)

MAX_TOKEN_LENGTH = 64


def split_word(word: str) -> list[str]:
    """The lowercase words inside one identifier, without the identifier itself."""
    parts: list[str] = []
    for piece in word.split("_"):
        if piece:
            parts.extend(m.lower() for m in _CAMEL.findall(piece))
    return parts


def tokenize(text: str) -> list[str]:
    """Tokens of a chunk or a query, in order, with repeats (term frequency counts)."""
    tokens: list[str] = []
    for match in _WORD.finditer(text):
        word = match.group()
        if len(word) > MAX_TOKEN_LENGTH:
            continue
        whole = word.lower()
        parts = split_word(word)
        if len(whole) > 1:
            tokens.append(whole)
        for part in parts:
            if len(part) > 1 and part != whole:
                tokens.append(part)
    return tokens


_IDENTIFIER = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]{2,63}")


def identifiers(text: str, limit: int = 400) -> list[str]:
    """Distinct identifiers in a chunk, case kept, for exact symbol references."""
    seen: dict[str, None] = {}
    for match in _IDENTIFIER.finditer(text):
        seen.setdefault(match.group(), None)
        if len(seen) >= limit:
            break
    return list(seen)
