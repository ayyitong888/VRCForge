"""Bounded keyword routes into the existing, permission-filtered tool tree."""
from __future__ import annotations

import math
import re
from collections.abc import Mapping
from collections import defaultdict

QUERY_MAX_CHARS = 160


def _bounded_query(query):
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


_WRITE_INTENT = frozenset({
    "add", "apply", "change", "create", "delete", "edit", "ensure", "fix", "manage",
    "modify", "rename", "set", "update", "write", "\u6539", "\u4fee\u6539", "\u521b\u5efa", "\u5220\u9664", "\u8c03\u6574",
})
_READ_INTENT = frozenset({
    "check", "inspect", "list", "read", "scan", "show", "\u626b\u63cf", "\u53ea\u8bfb",
    "\u67e5\u770b", "\u68c0\u67e5", "\u67e5\u8be2",
})
_OPERATION_PREFIXES = frozenset({
    "apply", "create", "delete", "ensure", "manage", "preview", "read", "rename", "scan",
    "set", "update", "write",
})
_QUERY_FILLER_WORDS = frozenset({
    "a", "an", "and", "for", "from", "in", "of", "on", "or", "the", "this", "that", "to", "with",
})

_QUERY_ALIASES = {
    "检查": "inspect", "查看": "inspect", "查询": "inspect", "扫描": "scan", "预览": "preview",
    "修改": "change", "调整": "change", "改": "change", "材质": "material", "贴图": "texture",
    "纹理": "texture", "动画": "animation", "菜单": "menu", "表情": "expression", "参数": "parameter",
    "衣柜": "wardrobe", "骨骼": "bone", "头像": "avatar", "混合形状": "blendshape",
    "衣服": "outfit", "导入": "import", "任务": "job", "状态": "status",
    "诊断": "doctor", "診斷": "doctor", "体检": "doctor", "體檢": "doctor",
    "右栏": "sidebar", "侧栏": "sidebar", "环境详情": "sidebar", "未连接": "disconnected", "没连上": "disconnected",
    "材質": "material", "動畫": "animation", "選單": "menu", "參數": "parameter", "頭像": "avatar",
}
_QUERY_ALIAS_PATTERN = re.compile("|".join(sorted(_QUERY_ALIASES, key=len, reverse=True)))


def _terms(value):
    # Split alpha and numeric runs so compact requests such as ``speed1``
    # still match the schema's ``speed`` field.
    text = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", str(value or ""))
    return set(re.findall(r"[a-z]+|[0-9]+|[\u4e00-\u9fff]+", text.casefold()))


def _han_bigrams(terms):
    return {pair for word in terms if "\u4e00" <= word[0] <= "\u9fff"
            for pair in zip(word, word[1:])}


def _schema_terms(schema):
    # Score executable capability fields and operation enums, never generic
    # schema vocabulary or prose such as "change" in an unrelated description.
    if not isinstance(schema, Mapping):
        return set()
    found = set()
    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        for name, child in properties.items():
            found.update(_terms(name))
            found.update(_schema_terms(child))
    for value in schema.get("enum", []):
        if isinstance(value, str):
            found.update(_terms(value))
    if isinstance(schema.get("const"), str):
        found.update(_terms(schema["const"]))
    found.update(_schema_terms(schema.get("items")))
    for key in ("oneOf", "anyOf", "allOf"):
        for child in schema.get(key, []):
            found.update(_schema_terms(child))
    return found


def _target_terms(runtime_name):
    parts = runtime_name.removeprefix("vrcforge_").removeprefix("unity_").split("_")
    if parts and parts[0] in _OPERATION_PREFIXES:
        parts = parts[1:]
    return set(parts)


def _search_relevance(records, tokens, query):
    """Use exact query terms and expand incomplete topic terms in this catalog."""
    action_terms = tokens & (_WRITE_INTENT | _READ_INTENT)
    content_tokens = tokens - action_terms
    topic_terms = content_tokens - _QUERY_FILLER_WORDS
    if not topic_terms:
        topic_terms = tokens

    query_pairs = _han_bigrams(topic_terms)
    query_text = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", query)
    query_sequence = re.findall(r"[a-z]+|[0-9]+|[\u4e00-\u9fff]+", query_text.casefold())

    documents = {}
    phrase_hits = {}
    frequencies = defaultdict(int)
    for tool in records:
        name = _terms(tool.name + " " + tool.runtime_name + " " + getattr(tool, "original_name", ""))
        # Exclusions explain limits to the caller; they are not capabilities.
        positive_description = re.split(r"when not to use:|negative example:", tool.description, maxsplit=1, flags=re.I)[0]
        description = _terms(positive_description)
        # Only read descriptions supply partial phrase matches. Exclude
        # hyphenated negative sections without changing keyword ranking.
        if not tool.write and len(query_pairs) >= 2:
            prose = re.split(r"when-not-to-use:|negative examples:", positive_description, maxsplit=1, flags=re.I)[0]
            words = description if prose == positive_description else _terms(prose)
            shared = query_pairs & _han_bigrams(words)
            if len(shared) >= 2:  # One common pair alone is too broad.
                phrase_hits[tool.name] = len(shared)
        schema = _schema_terms(tool.input_schema)
        block = _terms(tool.block)
        documents[tool.name] = (name, description, schema, block)
        for term in name | description | schema | block:
            frequencies[term] += 1

    # Keep operation words exact: "read" must not imply "readiness".
    prefixes = {
        term: words for term in topic_terms - action_terms - _QUERY_FILLER_WORDS
        if not frequencies.get(term) and len(term) >= 3 and term.isalpha()
        if (words := {word for word in frequencies if word.startswith(term)})
    }
    terms_by_keyword = {term: prefixes.get(term, {term}) for term in topic_terms if frequencies.get(term) or term in prefixes}
    count = len(records)
    idf = {
        term: 1.0 + math.log((count + 1) / (max(frequencies[word] for word in words) + 1))
        for term, words in terms_by_keyword.items()
    }
    weights = {term: min(2.5, weight) for term, weight in idf.items()}
    read_requested = bool(tokens & _READ_INTENT)
    ranked = {}
    writer_matches = {}
    for tool in records:
        name, description, schema, block = documents[tool.name]
        if tool.write:
            schema_hits = len(content_tokens & schema) + sum(bool(words & schema) for words in prefixes.values())
            if schema_hits or content_tokens & name or any(words & name for words in prefixes.values()):
                # A writer must match its name or inputs. Rank remaining candidates
                # by catalog rarity, counting each term once per matching field.
                score = sum(
                    idf[term] for term, words in terms_by_keyword.items()
                    for field in (name, description, schema) if words & field
                )
                writer_matches[tool.name] = (round(score, 6), schema_hits)
        subject_words = name | description | schema
        coverage = phrase_hits.get(tool.name, 0)
        topic_score = float(coverage)
        for term, weight in weights.items():
            # Names, descriptions, and executable schemas carry equal topic
            # evidence. A block path is useful context, but by itself should
            # not make every tool in a generic leaf a strong match.
            words = terms_by_keyword[term]
            source_weight = 1.0 if words & subject_words else 0.25 if words & block else 0.0
            if source_weight:
                # A subject mentioned in a description or executable schema
                # is still a strong topic match; name/action signals only
                # break ties after the full subject has been compared.
                topic_score += weight * source_weight
                coverage += 1

        # Exact action matches help distinguish a scan from another read-only
        # tool in the same domain without letting a common verb dominate.
        action_score = sum(
            2.0 if term in name else 0.5 if term in description else 0.0
            for term in action_terms
        )
        if read_requested:
            operation = tool.runtime_name.removeprefix("vrcforge_").split("_")
            if operation and operation[0] == "unity":
                operation = operation[1:]
            if operation and operation[0] in _READ_INTENT:
                action_score += 1.5
        name_score = sum(weight for term, weight in weights.items() if terms_by_keyword[term] & name)
        name_sequence = re.findall(
            r"[a-z]+|[0-9]+|[\u4e00-\u9fff]+",
            re.sub(r"(?<=[a-z])(?=[A-Z])", " ", tool.name + " " + tool.runtime_name).casefold(),
        )
        # A requested operation immediately followed by its subject is a
        # stronger signal than either token independently (for example,
        # "scan materials"). The subject still has to occur in the name.
        for previous, subject in zip(query_sequence, query_sequence[1:]):
            if previous not in action_terms or subject not in topic_terms or subject not in name:
                continue
            subject_weight = weights.get(subject, 0.0)
            if subject_weight and any(
                name_sequence[index:index + 2] == [previous, subject]
                for index in range(len(name_sequence) - 1)
            ):
                name_score += subject_weight * 1.5
        ranked[tool.name] = (
            round(topic_score, 6), coverage,
            round(name_score, 6), round(action_score, 6),
        )
    return ranked, prefixes, writer_matches


def _is_write_intent(tokens):
    return bool(tokens & _WRITE_INTENT)


def _composed_action_matches(records, tokens, relevance):
    # Discover independently named operations from the visible catalog.
    # Previews may order the same words differently from the writer.
    actions = tokens & (_WRITE_INTENT | {"assign", "copy", "duplicate", "import", "install", "instantiate"})
    if len(actions) < 2:
        return []
    by_signature = defaultdict(list)
    description_hits = {}
    for tool in records:
        signature = frozenset(_terms(tool.name) - {"unity", "vrcforge", "preview", "set", "assignment"})
        by_signature[signature].append(tool)
        description = re.split(r"when not to use:|negative example:", tool.description, maxsplit=1, flags=re.I)[0]
        words = _terms(description)
        description_hits[tool.name] = sum(term in words or term + "s" in words
                                          for term in tokens - actions - _QUERY_FILLER_WORDS)
    subjects = tokens - _WRITE_INTENT - _READ_INTENT - _QUERY_FILLER_WORDS
    remaining = set(subjects)
    selected = []
    while remaining:
        candidates = [signature for signature in by_signature if signature & remaining and (
            len(signature & subjects) >= 2 or signature & actions
        )]
        if not candidates:
            break
        def rank(signature):
            return (len(signature & remaining), len(signature & subjects),
                    max(description_hits[t.name] for t in by_signature[signature]),
                    -len(signature - subjects - {"plan", "get", "inspect", "request", "status"}),
                    max(relevance[t.name] for t in by_signature[signature]), tuple(sorted(signature)))
        winner = max(candidates, key=rank)
        selected.extend(by_signature[winner])
        remaining -= winner
    return selected if len(subjects - remaining) >= 2 else []


def _same_action_input_schema(preview, write):
    if preview == write:
        return True
    # The shared descriptor adds this optional approval control only to
    # writers. It is not part of the arguments describing the change itself.
    properties = write.get("properties")
    if (not isinstance(properties, Mapping) or "checkpointChoice" not in properties
            or "checkpointChoice" in (write.get("required") or ())):
        return False
    return preview == {**write, "properties": {
        name: spec for name, spec in properties.items() if name != "checkpointChoice"
    }}


def _source(tool):
    return "mcp:" + tool.server_id if getattr(tool, "server_id", "") else "native"


def search_tool_leaves(query, tools, selections, *, available_tool_names=None, source="", cursor=0):
    if type(cursor) is not int or cursor < 0 or not isinstance(source, str):
        return {"ok": False, "status": "failed", "error": "Use a nonnegative integer cursor and string source.", "matches": []}
    query, truncation = _bounded_query(query)
    searchable_query = _QUERY_ALIAS_PATTERN.sub(lambda match: f" {_QUERY_ALIASES[match[0]]} ", query).strip()
    # An explicit preview command asks for a read-only preview, even when the
    # operation being previewed is a write and has a different input schema.
    preview_command = re.match(r"preview(?:\s+|$)", searchable_query, re.IGNORECASE)
    topic_query = searchable_query[preview_command.end():] if preview_command else searchable_query
    tokens = _terms(topic_query)
    records = [t for t in tools if t.block != "core" and "/" in t.block and (not source or _source(t) == source)]
    if preview_command:
        search_records = [tool for tool in records
                          if not tool.write and tool.runtime_name.startswith("vrcforge_preview_")]
    elif tokens & _READ_INTENT and not tokens & _WRITE_INTENT:
        search_records = [tool for tool in records if not tool.write]
    else:
        search_records = records
    relevance, prefixes, writer_matches = _search_relevance(search_records, tokens, topic_query)
    exact_leaf = query.strip().casefold()
    leaf_matches = [t for t in records if t.block.casefold() == exact_leaf]
    exact_tool_matches = [
        t for t in records
        if t.name.casefold() == exact_leaf or t.runtime_name.casefold() == exact_leaf
        or (query and getattr(t, "original_name", "") == query)
    ]
    direct_matches = leaf_matches or exact_tool_matches
    best_topic_score = max((score[0] for score in relevance.values()), default=0.0)
    matched = direct_matches or [
        tool for tool in search_records
        if best_topic_score > 0
        and (relevance[tool.name][0] >= best_topic_score * 0.75 or (prefixes and relevance[tool.name][0] > 0))
    ]
    write_intent = not preview_command and _is_write_intent(tokens)
    numeric_change = any(token.isdigit() for token in tokens)
    if not preview_command and not write_intent and not (tokens & _READ_INTENT):
        # A task-shaped query can omit an imperative (for example, a compact
        # request naming a controller and speed). Prefer a write-capable tool
        # only when the visible schema exposes multiple matching task fields.
        write_capability = any(schema_hits >= 2 for _, schema_hits in writer_matches.values())
        write_intent = write_capability and ("preview" in tokens or numeric_change)
    if write_intent and not direct_matches:
        remote_matches = [t for t in matched if t.block == "mcp/servers" and t.write]
        candidates = [tool for tool in records if tool.write and tool.name in writer_matches
                      and tool.block != "mcp/servers"]
        if candidates:
            selected = max(
                candidates,
                key=lambda tool: (writer_matches[tool.name][0], relevance[tool.name], tool.name),
            )
            selected_block = selected.block
            target = _target_terms(selected.runtime_name)
            pair_names = {selected.name}
            for tool in records:
                if (tool.block == selected_block and tool.runtime_name.startswith("vrcforge_preview_")
                        and not tool.write
                        and "vrcforge_" + tool.runtime_name[len("vrcforge_preview_"):] == selected.runtime_name
                        and _same_action_input_schema(tool.input_schema, selected.input_schema)):
                    pair_names.add(tool.name)
            matched = [
                tool for tool in records
                if tool.block == selected_block
                and (
                    tool.name in pair_names
                    or (
                        not tool.write
                        and not tool.runtime_name.startswith("vrcforge_preview_")
                        and target <= _target_terms(tool.runtime_name)
                        and _target_terms(tool.runtime_name)
                    )
                )
            ]
        elif any(tool.write for tool in records):
            matched = []
        matched.extend(remote_matches)
    elif not direct_matches and tokens & _READ_INTENT:
        matched = [tool for tool in matched if not tool.write]
    if not direct_matches and not preview_command:
        additions = _composed_action_matches(search_records, tokens, relevance)
        if additions:
            matched = additions
        identifiers = set(re.findall(r"\b(?:vrcforge|unity)_\w+\b", query.casefold()))
        if identifiers:
            for tool in search_records:
                runtime = tool.runtime_name
                if (tool.name in identifiers or runtime in identifiers
                        or (runtime.startswith("vrcforge_preview_")
                            and runtime.replace("vrcforge_preview_", "vrcforge_", 1) in identifiers)):
                    if tool not in matched:
                        matched.append(tool)
    grouped = defaultdict(list)
    for tool in matched:
        grouped[tool.block].append(tool)
    def rank(tool):
        score = relevance.get(tool.name, (0, 0, 0, 0))
        return (score[1], *score) if prefixes else score

    ordered = sorted(grouped, key=lambda block: (
        tuple(-part for part in max(rank(t) for t in grouped[block])),
        block,
    ))
    ranked = [tool for block in ordered for tool in sorted(
        grouped[block], key=lambda t: (tuple(-part for part in rank(t)), t.name))]
    page = ranked[cursor:cursor + 8]
    groups = defaultdict(list)
    for tool in page:
        # Remote calls are independent even when several servers expose the same operation.
        groups[(tool.block, tool.name if tool.block == "mcp/servers" else "")].append(tool)
    results = []
    for (block, _), matches in groups.items():
        # Only the exact preview/write pair is a contract dependency. Other
        # same-leaf operations remain matches, never inferred prerequisites.
        local = {} if block == "mcp/servers" else {t.runtime_name: t for t in records if t.block == block}
        required_names = set()
        matched_names = {t.name for t in matches}
        for preview in local.values():
            if preview_command or tokens & _READ_INTENT:
                continue
            prefix = "vrcforge_preview_"
            if not preview.runtime_name.startswith(prefix) or preview.write:
                continue
            write = local.get("vrcforge_" + preview.runtime_name[len(prefix):])
            if (write is not None and write.write
                    and _same_action_input_schema(preview.input_schema, write.input_schema)
                    and matched_names & {preview.name, write.name}):
                required_names.update((preview.name, write.name))
        required = sorted(required_names)
        bundle = sorted(matched_names | required_names)
        if available_tool_names is not None:
            loaded = set(bundle) & set(available_tool_names)
        else:
            selected = selections.get(block, [])
            loaded = set(bundle) if selected is None else set(selected)
        missing = [n for n in bundle if n not in loaded]
        results.append({
            "leafPath": block,
            "toolNames": [t.name for t in sorted(matches, key=lambda tool: (
                -relevance.get(tool.name, (0, 0, 0, 0))[1] if prefixes and not direct_matches else 0,
                tool.name,
            ))],
            "requiredTools": required,
            "companionScope": "same-leaf exact preview/write pair with identical action arguments",
            "source": _source(matches[0]),
            **({"originalName": matches[0].original_name} if getattr(matches[0], "original_name", "") else {}),
            "alreadyLoadedTools": [n for n in bundle if n not in missing],
            "reuse": not missing,
            "loadCall": {"block": block, "tools": missing} if missing else None,
        })
    offset = cursor + len(page)
    more_matches = offset < len(ranked)
    return {
        "ok": True, "schema": "vrcforge.internal_tool_search.v1", "query": query,
        **truncation,
        "status": "truncated" if more_matches else "ok" if results else "empty", "matches": results,
        "truncated": more_matches, "hasMore": more_matches,
        **({"nextCursor": offset, "nextCall": {"query": query, "tools": [], "cursor": offset,
            **({"source": source} if source else {})}} if more_matches else {}),
        "fallbackCall": {"tools": []},
        **({"nextAction": "Load a match that fits. Only if none does, use nextCall for more candidates, or search again with one operation and one target (for example, inspect material)."} if more_matches else
           {"nextAction": "Search again with one operation and one target (for example, inspect material), or use fallbackCall to browse."} if not results else {}),
        "policy": "Copy a loadCall once for the needed leaf bundle; reuse loaded definitions. Loading never authorizes execution or writes.",
    }
