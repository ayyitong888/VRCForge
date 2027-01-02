"""Render one bounded, request-local hint after the turn has established a stall."""

from __future__ import annotations

import json
import re
from collections import Counter

from backend.context.avatar_reference import TOPICS


def ephemeral_fault(reason):
    """A missing prerequisite or malformed request is local to this attempt."""
    return bool(re.search(
        r"schema|invalid (?:arguments?|parameters?)|unsaved|not saved|save .*scene|"
        r"(?:not in|enter|requires?) play|play mode (?:is )?required|(?:does|did) not match|(?:missing|unavailable|not found|"
        r"not installed|no match|out of (?:range|bounds))|未保存|未进入|未找到|未安装|未命中|越界|参数错误",
        re.sub(r"[_-]+", " ", reason), re.I))


# These also cover a general file/tool problem with no relevant avatar or installed notes.
_GENERAL = (
    "对照本次目标和最近一次真实回执，找出仍未得到的新信息。",
    "相同输入读取未变化的状态通常只会得到原结果。请求的参数与完成后的实际状态是不同证据。",
    "用一项能区分当前假设的观察，核实目标、输入或读回中仍不确定的部分。",
    "例：若重复查看同一页仍找不到目标，对照回执中的范围和续页标记，区分未覆盖与确实不存在。",
)


def _terms(text, tokenize):
    # Use the same word boundaries as knowledge lookup, with adjacent pairs for unsegmented text.
    words = set()
    for token in tokenize(text):
        if len(token) < 2 or token.isdigit():
            continue
        if "\u4e00" <= token[0] <= "\u9fff":
            words.update(token[i:i + 2] for i in range(len(token) - 1))
        else:
            words.add(token)
    return words


def _topics(query, tokenize):
    labels = {key: _terms(f"{key} {note.text}", tokenize) for key, note in TOPICS.items()}
    frequency = Counter(term for terms in labels.values() for term in terms)
    matches = []
    for key, words in labels.items():
        common = query & words
        if common:
            matches.append((sum(1 / frequency[word] for word in sorted(common)), key))
    return [key for _, key in sorted(matches, reverse=True)[:3]]


def _reference_examples(entries, query, selected, tokenize):
    """Quote a matching passage only from an enabled Skill's actual declared reference."""
    matches = []
    for entry in entries.values():
        for path in entry.get("supportFiles", ()):
            if not path.startswith("references/"):
                continue
            body = entry.get("contents", {}).get(path)
            if not isinstance(body, str):
                continue
            # Rank the actual excerpt, not text omitted from a long line.
            paragraphs = (p.strip() for p in body.splitlines() if p.strip() and not p.startswith("#"))
            excerpts = (p[i:i + 200] for p in paragraphs for i in range(0, len(p), 200))
            rank, excerpt = max(((len(query & _terms(p, tokenize)), p) for p in excerpts), default=(0, ""))
            if rank:
                matches.append((rank, entry["name"] in selected, {
                    "name": entry["name"], "file": path, "version": entry.get("version"),
                    "excerpt": excerpt, "truncated": excerpt != body.strip(),
                }))
    return [match[2] for match in sorted(matches, key=lambda match: match[:2], reverse=True)[:3]]


def stall_guidance(level, *, intent, tool, reason, related, snapshot, tokenize):
    # Retrieval happens after admission. No entity, question or word can trigger admission.
    entities = (ref["value"] for ref in related.get("objects", ()) if not ref.get("source"))
    query = _terms(" ".join([reason, intent, *entities]), tokenize)
    topics = _topics(query | _terms(tool.removeprefix("vrcforge_"), tokenize), tokenize)
    items = []
    if level == 4:
        selected = {source["name"] for source in related.get("sources", ())}
        try:
            items = _reference_examples(snapshot(), query, selected, tokenize)
        except (OSError, ValueError, RuntimeError):
            # Registry lookup is optional. Never present an unread Skill as the source.
            pass
    items.extend({"reference": key, "text": TOPICS[key].levels[level - 1]} for key in topics)
    result = {"level": f"L{level}", "items": []}
    for item in items:
        result["items"].append(item)
        # Reserve 100 bytes of the 1.5 KB budget for the runtime data prefix.
        if len(json.dumps({"stallGuidance": result}, ensure_ascii=False, separators=(",", ":")).encode()) > 1400:
            result["items"].pop()
        if len(result["items"]) == 3:
            break
    if not result["items"]:
        result["items"].append({"text": _GENERAL[level - 1]})
    return result
