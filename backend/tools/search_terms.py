"""Effective tool-search input and the words reported back to both callers."""
from __future__ import annotations

import re

from backend.tools import QUERY_MAX_CHARS


def bounded_query(query):
    original = query.strip()
    if len(original) <= QUERY_MAX_CHARS:
        return original, {}
    words = []
    size = 0
    for word in original.split():
        needed = len(word) + bool(words)
        if size + needed > QUERY_MAX_CHARS:
            break
        words.append(word)
        size += needed
    # Never split a keyword. If even the first keyword is too long, return
    # the normal no-match/root-navigation result with explicit truncation.
    effective = " ".join(words)
    return effective, {
        "queryTruncated": True,
        "queryLimit": QUERY_MAX_CHARS,
        "originalQueryChars": len(original),
        "effectiveQueryChars": len(effective),
    }


_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z])(?=[A-Z])")
# Keep digits separate so "speed1" still matches the "speed" field.
_WORD = re.compile(r"([a-z]+|[0-9]+|[\u4e00-\u9fff]+)")


def term_sequence(value):
    return _WORD.findall(_CAMEL_BOUNDARY.sub(" ", str(value or "")).casefold())


def term_feedback(query, hits, *, exact):
    """Report each word once in input order, retaining its first spelling."""
    words = {}
    text = _CAMEL_BOUNDARY.sub(" ", query)
    # Match on the same case-folded text as the scorer. One character can
    # expand to several, so keep the original position of each folded character.
    positions = [i for i, char in enumerate(text) for _ in char.casefold()]
    offset = 0
    for part in _WORD.split(text.casefold()):
        # Include unindexed words between search terms, but not delimiters.
        for match in re.finditer(r"[^\W_]+", part):
            start = positions[offset + match.start()]
            end = positions[offset + match.end() - 1] + 1
            words.setdefault(match.group(), text[start:end])
        offset += len(part)
    return {
        "matchedTerms": [word for key, word in words.items() if exact or key in hits],
        "unmatchedTerms": [word for key, word in words.items() if not exact and key not in hits],
    }
