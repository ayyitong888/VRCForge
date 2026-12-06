"""Resolve installed method references for one work item against the current request."""

from concurrent.futures import CancelledError
import re

from credential_redaction import redact_credential_text

from tool_discovery_search import _terms


# These are addresses in domain receipts. A display name alone does not identify an instance.
_ADDRESS_FIELDS = (
    "avatarPath", "gameObjectPath", "objectPath", "rendererPath", "animatorRootPath",
    "controllerPath", "layerName", "clipPath", "bindingPath", "avatarGlobalObjectId", "objectGlobalObjectId",
    "componentGlobalObjectId", "materialAssetPath", "shaderAssetPath",
)
_ENTITY_FIELDS = (*_ADDRESS_FIELDS, "componentType", "rendererType", "propertyName",
                  "blendshapeName", "parameterName", "stateName", "shaderName")


# Unity scans also return collections with locally named fields, e.g.
# clips[].asset_path and clips[].bindings[].path. Qualify them by their containing row.
_COLLECTION_FIELDS = {
    "avatar": {"exactHierarchyPath": "avatarPath", "globalObjectId": "avatarGlobalObjectId"},
    "object": {"exactHierarchyPath": "objectPath", "globalObjectId": "objectGlobalObjectId"},
    "component": {"exactHierarchyPath": "objectPath", "globalObjectId": "componentGlobalObjectId", "type": "componentType"},
    "shader": {"name": "shaderName", "assetPath": "shaderAssetPath"},
    "clips": {"assetPath": "clipPath"},
    "bindings": {"path": "bindingPath", "type": "componentType", "typeName": "componentType"},
    "parameters": {"name": "parameterName"}, "states": {"name": "stateName", "motionPath": "clipPath"},
    "layers": {"name": "layerName"}, "components": {"type": "componentType"},
    "blendshapes": {"name": "blendshapeName"},
}


def _pointer(row):
    scope = row.get("scope") or ""
    return {**{key: row[key] for key in ("name", "file", "version") if key in row},
            "scope": scope if len(scope) <= 200 else scope[:199] + "…"}


def missing_delivery_spans(source, visible, start, end):
    """Find every missing file interval. Archive offsets address serialized receipts."""
    spans = []
    for item in visible:
        if any(item.get(key) != source.get(key) for key in ("name", "file", "version")):
            continue
        if item.get("bodyVisible"):
            return []
        if "start" in item and "end" in item:
            spans.append((item["start"], item["end"]))
        for page in item.get("visiblePages", ()):
            if page.get("coordinates") == "file":
                spans.append((page["textOffset"], page["textEnd"]))
    missing = []
    for left, right in sorted(spans):
        if start >= end:
            break
        if right <= start:
            continue
        if left > start:
            missing.append((start, min(left, end)))
        start = max(start, right)
    if start < end:
        missing.append((start, end))
    return missing


class KnowledgeContext:
    """The request owner supplies its topic and visible ranges. Nothing here crosses sessions."""

    def __init__(self, sources, reader=None):
        self._sources = sources
        self._reader = reader

    def snapshot(self):
        return {row["name"]: row for row in self._sources()}

    def catalog(self, entries=None):
        entries = self.snapshot() if entries is None else entries
        return [{**_pointer(row), "title": row.get("title", ""), "supportFiles": row.get("supportFiles", [])}
                for row in entries.values()]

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
                # Each binding's component and property already carry its clip and path.
                if collection == "bindings" and fields.get("componentType") and key in {"clipPath", "bindingPath"}:
                    continue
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
                expand=False, tool_name="", search=None, entries=None):
        selection = selection or {}
        prior = prior or {}
        objects = entities or []
        query = selection.get("query") or ""
        # The caller reuses prior only inside the same work item. Never resolve a previous
        # filename or label against a different package, even when filenames coincide.
        selected = selection.get("name")
        previous = next(iter(prior.get("sources", ())), {})
        entries = self.snapshot() if entries is None else entries
        entry = entries.get(selected or previous.get("name"))
        fresh = [ref for ref in objects if ref.get("source") != "arguments" and ref not in prior.get("objects", ())]
        if entry and not selected and fresh:
            candidates = self._matches(entries, "", fresh, tool_name)
            if len(candidates) == 1:
                entry, = candidates
        if entry is None and not selected:
            candidates = self._matches(entries, query or user_intent, objects, tool_name)
            if len(candidates) == 1:
                entry, = candidates
                # Ordinary words can suggest a pointer even when semantic selection
                # declined or was unavailable. Expand on a selection or a field observation.
                expand = expand and bool(query or objects or tool_name or user_intent == entry["name"])
            else:
                directory = candidates or entries.values()
                return {"sources": [], "catalog": [_pointer(row) for row in directory],
                        "objects": objects, "toolHints": self._tool_hints(search, query or tool_name or user_intent)}
        if entry is None:
            return {"sources": [], "catalog": [_pointer(row) for row in entries.values()],
                    "objects": objects, "toolHints": []}

        file = selection.get("file") or (previous.get("file") if previous.get("name") == entry["name"] else "") or "SKILL.md"
        if file != "SKILL.md" and file not in entry.get("supportFiles", ()):
            return {"sources": [], "catalog": [row for row in self.catalog(entries) if row["name"] == entry["name"]],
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
            try:
                pages = self._read(entry, source, visible, query, selection.get("offset"))
            except CancelledError:
                result["diagnostics"] = [{"stage": "read", "status": "cancelled"}]
            except (KeyError, OSError, RuntimeError, ValueError) as exc:
                result["diagnostics"] = [{"stage": "read", "status": "failed", "message": redact_credential_text(str(exc))}]
            else:
                if pages:
                    result["deliveries"] = pages
        return result

    @staticmethod
    def _matches(entries, query, objects, tool_name):
        terms = _terms(query)
        values = set()
        for ref in objects:
            terms.update(_terms(ref["value"]))
            if ref["kind"] not in _ADDRESS_FIELDS:
                values.update(_terms(ref["value"]) | _terms(ref["kind"]))
            for address in ref.get("owner", {}).values():
                terms.update(_terms(address))
        ranked = []
        for row in entries.values():
            labels = _terms(" ".join((row["name"], row.get("title") or "", row.get("scope") or "")))
            tools = row.get("allowedTools", ())
            tool_terms = {term for tool in tools for term in _terms(tool.removeprefix("vrcforge_"))}
            score = (len(labels & values), bool(tool_name and tool_name in tools), len(labels & terms), len(tool_terms & terms))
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

    def _read(self, entry, source, visible, query, offset):
        seen = [item for item in visible if all(item.get(k) == source.get(k) for k in ("name", "file", "version"))]
        size = 6000 if source["file"] == "SKILL.md" else 3000
        totals = {item["totalChars"] for item in seen if "totalChars" in item}
        if any(item.get("bodyVisible") for item in seen):
            return None
        if len(totals) == 1:
            total, = totals
            start = max(0, offset) if type(offset) is int else 0
            end = min(start + size, total) if offset is not None or not query else total
            if not missing_delivery_spans(source, seen, start, end):
                return None
        args = {"name": source["name"]}
        if source["file"] != "SKILL.md":
            args["file"] = source["file"]
        if self._reader is not None:
            read = self._reader(args)
            if not read.get("ok"):
                raise ValueError(read.get("error") or "The selected Skill file could not be read.")
            text = read.get("instructions", read.get("content"))
            if not isinstance(text, str):
                raise ValueError("The selected Skill file has no text in its read receipt.")
            source["version"] = read.get("version")
        else:
            text = entry["contents"][source["file"]]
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
        return [{"name": source["name"], "file": source["file"], "version": source.get("version"),
                 **({"examplePolicy": "示例，替换现场值。Use inspected object IDs, paths and values for this project."}
                    if source["file"] != "SKILL.md" else {}),
                 "start": left, "end": right, "totalChars": len(text), "text": text[left:right]}
                for left, right in missing_delivery_spans(source, visible, start, min(len(text), start + size))]
