"""Resolve installed method references for one work item against the current request."""

from functools import cached_property
import re

from tool_discovery_search import _terms


# These are addresses in domain receipts. A display name alone does not identify an instance.
_ADDRESS_FIELDS = (
    "avatarPath", "gameObjectPath", "objectPath", "rendererPath", "animatorRootPath",
    "controllerPath", "layerName", "clipPath", "bindingPath", "componentGlobalObjectId",
)
_ENTITY_FIELDS = (*_ADDRESS_FIELDS, "componentType", "rendererType", "propertyName",
                  "blendshapeName", "parameterName", "stateName")


# Unity scans also return collections with locally named fields, e.g.
# clips[].asset_path and clips[].bindings[].path. Qualify them by their containing row.
_COLLECTION_FIELDS = {
    "clips": {"assetPath": "clipPath"}, "bindings": {"path": "bindingPath", "type": "componentType"},
    "parameters": {"name": "parameterName"}, "states": {"name": "stateName", "motionPath": "clipPath"},
    "layers": {"name": "layerName"}, "components": {"type": "componentType"},
    "blendshapes": {"name": "blendshapeName"},
}


def _pointer(row):
    scope = row.get("scope") or ""
    return {**{key: row[key] for key in ("name", "file", "version") if key in row},
            "scope": scope if len(scope) <= 200 else scope[:199] + "…"}


def missing_delivery_span(source, visible, start, end):
    """Find a gap in this file's characters. Archive offsets address serialized receipts."""
    spans = []
    for item in visible:
        if any(item.get(key) != source.get(key) for key in ("name", "file", "version")):
            continue
        if item.get("bodyVisible"):
            return None
        if "start" in item and "end" in item:
            spans.append((item["start"], item["end"]))
        for page in item.get("visiblePages", ()):
            if page.get("coordinates") == "file":
                spans.append((page["textOffset"], page["textEnd"]))
    for left, right in sorted(spans):
        if right <= start:
            continue
        if left > start:
            break_at = min(left, end)
            return (start, break_at) if start < break_at else None
        start = max(start, right)
    return (start, end) if start < end else None


class KnowledgeContext:
    """The request owner supplies its topic and visible ranges. Nothing here crosses sessions."""

    def __init__(self, sources, reader):
        self._sources = sources
        self._reader = reader

    @cached_property
    def _entries(self):
        return {row["name"]: row for row in self._sources()}

    def catalog(self):
        return [{**_pointer(row), "title": row.get("title", ""), "supportFiles": row.get("supportFiles", [])}
                for row in self._entries.values()]

    @staticmethod
    def entity_refs(receipt, arguments=None):
        """Collect qualified addresses from a receipt separately from the requested targets."""
        refs = []

        def visit(value, owner, requested, collection=""):
            if len(refs) >= 24:
                return
            if isinstance(value, list):
                for item in value:
                    if len(refs) >= 24:
                        break
                    visit(item, owner, requested, collection)
                return
            if not isinstance(value, dict):
                return
            fields = {}
            aliases = _COLLECTION_FIELDS.get(collection, {})
            for field, item in value.items():
                normalized = re.sub(r"_([a-z])", lambda m: m[1].upper(), field)
                fields[aliases.get(normalized, normalized)] = item
            location = {**owner, **{key: fields[key] for key in _ADDRESS_FIELDS
                                    if isinstance(fields.get(key), str) and fields[key]}}
            for key in _ENTITY_FIELDS:
                values = fields.get(key)
                if isinstance(values, str):
                    values = [values]
                else:
                    values = fields.get(key + "s")
                if not isinstance(values, list):
                    continue
                for item in values:
                    if isinstance(item, str) and item and len(refs) < 24:
                        ref = {"kind": key, "value": item}
                        if scope := {k: v for k, v in location.items() if k != key}:
                            ref["owner"] = scope
                        if requested:
                            ref["source"] = "arguments"
                        if ref not in refs:
                            refs.append(ref)
            for field, child in value.items():
                if isinstance(child, (dict, list)) and field not in (
                    "_meta", "relatedContext", "nextRequest", "paging", "memory", "memories"
                ):
                    visit(child, location, requested, field)

        visit(receipt, {}, False)
        if arguments:
            visit(arguments, {}, True)
        return refs

    def resolve(self, *, user_intent="", entities=None, selection=None, prior=None, visible=(),
                expand=False, tool_name="", search=None):
        selection = selection or {}
        prior = prior or {}
        objects = entities or []
        query = selection.get("query") or ""
        # The caller reuses prior only inside the same work item. Never resolve a previous
        # filename or label against a different package, even when filenames coincide.
        selected = selection.get("name")
        previous = next(iter(prior.get("sources", ())), {})
        name = selected or previous.get("name")
        entry = self._entries.get(name)
        if entry is None and not selected:
            candidates = self._matches(query or user_intent, objects, tool_name)
            if len(candidates) == 1:
                entry, = candidates
                # Ordinary words can suggest a pointer even when semantic selection
                # declined or was unavailable. Expand on a selection or a field observation.
                expand = expand and bool(query or objects or tool_name or user_intent == entry["name"])
            else:
                directory = candidates or self._entries.values()
                return {"sources": [], "catalog": [_pointer(row) for row in directory],
                        "objects": objects, "toolHints": self._tool_hints(search, query or tool_name or user_intent)}
        if entry is None:
            return {"sources": [], "catalog": [_pointer(row) for row in self._entries.values()],
                    "objects": objects, "toolHints": []}

        file = selection.get("file") or (previous.get("file") if previous.get("name") == entry["name"] else "") or "SKILL.md"
        if file != "SKILL.md" and file not in entry.get("supportFiles", ()):
            return {"sources": [], "catalog": [row for row in self.catalog() if row["name"] == entry["name"]],
                    "objects": objects, "toolHints": []}
        source = {**_pointer(entry), "file": file}
        if not query:
            query = " ".join(dict.fromkeys(ref["value"] for ref in objects if ref["kind"] not in _ADDRESS_FIELDS))
        hints = self._tool_hints(search, query or tool_name or user_intent)
        if not hints and not search:
            terms = _terms(query or tool_name or user_intent)
            tools = entry.get("allowedTools", ())
            ranked = sorted(tools, key=lambda tool: len(terms & _terms(tool)), reverse=True)
            hints = [{"name": tool} for tool in ranked[:3] if terms & _terms(tool)]
        result = {"sources": [source], "objects": objects, "toolHints": hints}
        if expand:
            delivery = self._read(source, visible, query, selection.get("offset"))
            if delivery:
                result["deliveries"] = [delivery]
        return result

    def _matches(self, query, objects, tool_name):
        terms = _terms(query) | {term for ref in objects for term in _terms(ref["value"])}
        ranked = []
        for row in self._entries.values():
            labels = _terms(" ".join((row["name"], row.get("title") or "", row.get("scope") or "")))
            tools = row.get("allowedTools", ())
            tool_terms = {term for tool in tools for term in _terms(tool.removeprefix("vrcforge_"))}
            score = (bool(tool_name and tool_name in tools), len(labels & terms), len(tool_terms & terms))
            if any(score):
                ranked.append((score, row))
        best = max((score for score, _ in ranked), default=None)
        return [row for score, row in ranked if score == best]

    @staticmethod
    def _tool_hints(search, query):
        if not query or not search:
            return []
        found = search(query)
        hints = []
        for match in found.get("matches", ())[:2]:
            names = match["toolNames"]
            if len(names) > 4:
                # Broad leaf matches are directory hints. Keep the full named load
                # for a narrower search instead of sending a large activation request.
                hints.append({"leafPath": match["leafPath"], "toolNames": names[:4], "matchedToolCount": len(names)})
            else:
                hints.append({key: match[key] for key in ("leafPath", "toolNames", "loadCall") if key in match})
        return hints

    def _read(self, source, visible, query, offset):
        seen = [item for item in visible if all(item.get(k) == source.get(k) for k in ("name", "file", "version"))]
        size = 6000 if source["file"] == "SKILL.md" else 3000
        totals = {item["totalChars"] for item in seen if "totalChars" in item}
        if any(item.get("bodyVisible") for item in seen):
            return None
        if len(totals) == 1:
            total, = totals
            start = max(0, offset) if type(offset) is int else 0
            end = min(start + size, total) if offset is not None or not query else total
            if missing_delivery_span(source, seen, start, end) is None:
                return None
        args = {"name": source["name"]}
        if source["file"] != "SKILL.md":
            args["file"] = source["file"]
        try:
            read = self._reader(args)
        except (OSError, RuntimeError, ValueError):
            # An optional source may have disappeared since directory selection.
            return None
        text = read.get("instructions", read.get("content")) if read.get("ok") else None
        if not text:
            return None
        # The reader owns version and contents under the same registry lock.
        if read.get("version") != source.get("version"):
            source["version"] = read.get("version")
        start = max(0, offset) if type(offset) is int else 0
        if offset is None and len(text) > size and query:
            # Choose a contiguous section containing the model query or an observed identifier.
            for term in (query, *sorted(_terms(query), key=lambda s: (-len(s), s))):
                match = re.search(re.escape(term), text, re.IGNORECASE)
                if match:
                    start = max(0, text.rfind("\n", max(0, match.start() - 240), match.start()) + 1)
                    if match.start() - start >= size:
                        start = match.start()
                    break
        missing = missing_delivery_span(source, visible, start, min(len(text), start + size))
        if not missing:
            return None
        start, end = missing
        return {"name": source["name"], "file": source["file"], "version": source.get("version"),
                "start": start, "end": end, "totalChars": len(text), "text": text[start:end]}
