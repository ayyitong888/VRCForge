"""Compact structural indexes for installed Skill guidance."""
from __future__ import annotations

import re
from collections import Counter
from functools import lru_cache
from typing import Any, Iterable


_HEADING = re.compile(r"^(#{2,3})\s+(.+?)\s*#*\s*$")
_TOKEN = re.compile(r"[A-Za-z0-9_]+|[\u3400-\u9fff]+")


def tokens(text: str) -> frozenset[str]:
    values: set[str] = set()
    for match in _TOKEN.findall(text.casefold()):
        if match.isdigit():
            continue
        if match[0].isascii():
            if len(match) > 1:
                values.add(match)
        else:
            values.update(match[i:i + 2] for i in range(len(match) - 1))
    return frozenset(values)


def _first_sentence(text: str) -> str:
    text = re.sub(r"^\s*[-*+]\s+", "", text.strip())
    match = re.search(r"[。！？]|[.!?](?:\s|$)", text)
    return text[:match.end()].strip() if match else text[:240].strip()


def _sections(body: str, file: str) -> list[dict[str, Any]]:
    lines = body.splitlines()
    rows: list[dict[str, Any]] = []
    heading = ""
    content: list[str] = []

    def flush() -> None:
        text = "\n".join(content).strip()
        if heading:
            rows.append({"file": file, "heading": heading, "summary": _first_sentence(text),
                         "tokens": tokens(heading + " " + text), "body": text})

    for line in lines:
        found = _HEADING.match(line)
        if found:
            flush()
            heading, content = found.group(2).strip(), []
        elif heading:
            content.append(line)
    flush()
    return rows


def _utf8_prefix(text: str, byte_limit: int) -> str:
    return text.encode("utf-8")[:max(0, byte_limit)].decode("utf-8", errors="ignore")


def _core_guidance(main: str, scope: str = "") -> str:
    if len(main.encode()) <= 2500:
        return main
    lines = main.splitlines()
    title = next((line for line in lines if line.startswith("# ")), "")
    sections: list[tuple[str, list[str]]] = []
    heading = ""
    content: list[str] = []
    for line in lines:
        if line.startswith("## "):
            if heading:
                sections.append((heading, content))
            heading, content = line, []
        elif heading and line.strip():
            content.append(line)
    if heading:
        sections.append((heading, content))
    if not sections:
        return _utf8_prefix(main, 2500)

    fixed = [line for line in (title, *(heading for heading, _ in sections)) if line]
    fixed_bytes = sum(len(line.encode("utf-8")) + 1 for line in fixed)
    if fixed_bytes >= 2500:
        return _utf8_prefix("\n".join(fixed), 2500)
    query = tokens(scope)
    sentences = [(section_index, sentence)
                 for section_index, (_, content) in enumerate(sections)
                 for line in content
                 for sentence in re.split(r"(?<=[。！？])\s*|(?<=[.!?])\s+", line)
                 if sentence.strip()]
    frequency = Counter(token for _, sentence in sentences for token in tokens(sentence))
    ranked = []
    for section_index, (_, content) in enumerate(sections):
        candidates = []
        own_sentences = [sentence for index, sentence in sentences if index == section_index]
        for line_index, line in enumerate(own_sentences):
            terms = tokens(line)
            score = len(query & terms) * 10 + sum(1 / frequency[token] for token in sorted(terms))
            candidates.append((score, line_index, line))
        ranked.append(sorted(candidates, key=lambda row: (-row[0], row[1])))
    chosen = [(section_index, line_index, line)
              for section_index in range(len(sections))
              for _, line_index, line in ranked[section_index][:3]]
    by_section: dict[int, list[str]] = {index: [] for index in range(len(sections))}
    used = fixed_bytes
    for section_index, _, line in chosen:
        size = len(line.encode("utf-8")) + 1
        budget = 2500 - used
        if budget <= 0:
            break
        excerpt = line if size <= budget else _utf8_prefix(line, budget - 1)
        if excerpt:
            by_section[section_index].append(excerpt)
            used += len(excerpt.encode("utf-8")) + 1
    output = [title] if title else []
    for section_index, (heading, _) in enumerate(sections):
        output.append(heading)
        output.extend(by_section[section_index])
    return "\n".join(output).rstrip()


@lru_cache(maxsize=512)
def _cached_parse(name: str, version: str | None, mtime_key: tuple[tuple[str, int], ...],
                  main: str, scope: str, references: tuple[tuple[str, str], ...]) -> dict[str, Any]:
    core = _core_guidance(main, scope)
    return {"name": name, "version": version, "main": main, "coreGuidance": core,
            "terms": tokens(scope + " " + core.partition("\n")[0]),
            "references": [{"file": file, "body": body, "sections": _sections(body, file)}
                           for file, body in references]}


def build_knowledge_index(sources: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Index enabled installed Skill source rows without loading undeclared files."""
    indexed = []
    for source in sources:
        contents = source.get("contents") or {}
        if not isinstance(contents, dict) or not isinstance(contents.get("SKILL.md"), str):
            continue
        name = str(source.get("name") or "")
        references = tuple(sorted((str(path), body) for path, body in contents.items()
                                  if str(path).startswith("references/") and str(path).endswith(".md")
                                  and isinstance(body, str)))
        mtimes = tuple(sorted((str(path), int(stamp)) for path, stamp in (source.get("_mtimeKey") or {}).items()))
        entry = dict(_cached_parse(name, source.get("version"), mtimes, contents["SKILL.md"],
                                   str(source.get("scope") or ""), references))
        names = [source.get("entrypointTool"), *(source.get("recommendedTools") or [])]
        entry["entrypointTool"] = str(source.get("entrypointTool") or "").removeprefix("vrcforge_")
        entry["tools"] = frozenset(str(tool).removeprefix("vrcforge_") for tool in names if tool)
        indexed.append(entry)
    return indexed


def match_section(entry: dict[str, Any], text: str) -> dict[str, Any] | None:
    query = tokens(text)
    best: tuple[int, dict[str, Any]] | None = None
    for reference in entry.get("references", ()):
        for section in reference.get("sections", ()):
            score = len(query & section["tokens"])
            if score and (best is None or score > best[0]):
                best = score, section
    return best[1] if best else None
