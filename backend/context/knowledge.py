
"""Resolve installed guidance and scoped historical leads for the current work item."""

import json
import re
from concurrent.futures import CancelledError
from dataclasses import dataclass

from agent_investigation_context import investigation_context, investigation_focus, investigation_results
from backend.common.values import ensure_dict
from backend.context.stall_guidance import stall_guidance
from credential_redaction import redact_credential_text
from diagnostic_dreaming import diagnostic_record_version
from tool_discovery_search import _QUERY_FILLER_WORDS, _terms
from tool_failure_guidance import is_catalogue_search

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


def _matching_clue(query_terms, label):
    words = _terms(label)
    for term in query_terms:
        if len(term) < 2:
            continue
        if term in words:
            return True
        if "\u4e00" <= term[0] <= "\u9fff" and any(term[i:i + 3] in label for i in range(len(term) - 2)):
            return True
    return False


@dataclass
class SkillSelection:
    projection: dict
    tool_query: str = ""
    entry: dict | None = None
    page_query: str = ""
    expand: bool = False


class KnowledgeContext:
    """Callers supply the current topic, visible ranges and authorized project records."""

    def __init__(self, sources, reader=None, *, historical_records=None, installed_catalog=None):
        self._sources = sources
        self._reader = reader
        self._historical_records = historical_records
        self._installed_catalog = installed_catalog

    def current_sources(self, sources):
        if not sources or self._installed_catalog is None:
            return sources
        versions = self._installed_catalog({source["name"] for source in sources})
        return [source for source in sources if (source["name"], source["version"]) in versions.items()]

    def clue_snapshot(self):
        return {row["memoryId"]: row for row in self._historical_records()} if self._historical_records else {}

    @staticmethod
    def clue_catalog(clues):
        # This entire directory can enter a new chat. Legacy case prose can
        # quote the original user's appearance choices, even in appliesWhen.
        catalog = []
        for key, row in clues.items():
            pointer = {"clueId": key, "kind": row["kind"], "revision": diagnostic_record_version(row)}
            if row["kind"] == "diagnostic_method":
                pointer["condition"] = row["condition"]
            else:
                if tools := row.get("observedTools"):
                    pointer["observedTools"] = tools
                if relations := row.get("mechanism", {}).get("relations"):
                    pointer["relations"] = relations
            catalog.append(pointer)
        return catalog

    def snapshot(self):
        return {row["name"]: row for row in self._sources()}

    def stalled(self, level, intent, tool, blocker, related):
        return stall_guidance(
            level, intent=intent, tool=tool, reason=(blocker or {}).get("reason", ""),
            related=related, snapshot=self.snapshot, tokenize=lambda text: _terms(text) - _QUERY_FILLER_WORDS,
        )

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

    def resolve(self, skill, *, user_intent="", entities=None, selection=None, visible=(),
                expand=False, tool_matches=None, visible_clues=(), visible_evidence=None,
                include_history=True):
        result = skill.projection
        if tool_matches is not None:
            result["toolHints"] = self._tool_hints(tool_matches)
        elif skill.entry:
            terms = _terms(skill.tool_query)
            tools = skill.entry.get("recommendedTools") or skill.entry.get("allowedTools", ())
            ranked = sorted(tools, key=lambda tool: len(terms & _terms(tool)), reverse=True)
            result["toolHints"] = [{"name": tool} for tool in ranked[:3] if terms & _terms(tool)]
        if skill.expand:
            try:
                pages = self._read(skill.entry, result["sources"][0], visible, skill.page_query, (selection or {}).get("offset"))
            except CancelledError:
                result["diagnostics"] = [{"stage": "read", "status": "cancelled"}]
            except (KeyError, OSError, RuntimeError, ValueError) as exc:
                result["diagnostics"] = [{"stage": "read", "status": "failed", "message": redact_credential_text(str(exc))}]
            else:
                if pages:
                    result["deliveries"] = pages
        if not include_history or ((selection or {}).get("name") and not selection.get("clueId")):
            return result
        clues = self.clue_snapshot()
        selected = (selection or {}).get("clueId")
        query = " ".join([user_intent, (selection or {}).get("query", ""), *(ref["value"] for ref in entities or [])])
        query_terms = _terms(query) - _QUERY_FILLER_WORDS
        for pointer in self.clue_catalog(clues):
            clue_id = pointer["clueId"]
            row = clues[clue_id]
            if selected and selected != clue_id:
                continue
            method = row["kind"] == "diagnostic_method"
            check = row["check"] if method else row["usefulCheck"]
            condition = row["condition"] if method else row["appliesWhen"]
            label = f"{condition} {check}".casefold()
            if entities and not method:
                label += " " + row["observation"].casefold()
            if not selected and not _matching_clue(query_terms, label):
                continue
            clue = {**pointer, "label": "历史记录，需在当前工程核实"}
            expanded = expand and (selected or entities or (selection or {}).get("query"))
            if expanded:
                fields = ("check", "distinguishingObservation") if method else ("usefulCheck", "observation", "resolution")
                clue["details"] = {key: row[key] for key in fields}
            elif not method:
                clue["details"] = {"usefulCheck": check, "resolution": row["resolution"]}
            uses = row.get("useOutcomes", [])
            if uses:
                clue["useOutcomes"] = [
                    {**{key: use[key] for key in ("outcome", "note", "actionStatus", "observationStatus", "attribution", "reportKnown")
                        if key in use},
                     **{key: use[key] for key in ("actionRef", "observationRef") if key in use
                        and (visible_evidence is None or use[key] in visible_evidence)}}
                    for use in (uses if expanded else uses[-1:])
                ]
            result.setdefault("historicalClues", []).append(clue)
        if visible_clues and not selected:
            visible = {ref["clueId"]: ref for ref in visible_clues}
            matches = result.pop("historicalClues", [])
            result.update(clue_changes(visible, {"historicalClues": matches, "_availableClueIds": clues},
                                       include_details=False))
        return result

    def select_skill(self, *, user_intent, entities, selection, prior, expand, tool_name, entries):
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
                return SkillSelection({"sources": [], "catalog": [_pointer(row) for row in directory],
                                      "objects": objects, "toolHints": []}, tool_query=query or tool_name or user_intent)
        if entry is None:
            return SkillSelection({"sources": [], "catalog": [_pointer(row) for row in entries.values()],
                                  "objects": objects, "toolHints": []})

        file = selection.get("file") or (previous.get("file") if previous.get("name") == entry["name"] else "") or "SKILL.md"
        if file != "SKILL.md" and file not in entry.get("supportFiles", ()):
            return SkillSelection({"sources": [], "catalog": [row for row in self.catalog(entries) if row["name"] == entry["name"]],
                                  "objects": objects, "toolHints": []})
        source = {**_pointer(entry), "file": file}
        if not query:
            query = " ".join(dict.fromkeys(ref["value"] for ref in objects if ref["kind"] not in _ADDRESS_FIELDS))
        return SkillSelection({"sources": [source], "objects": objects, "toolHints": []},
                             tool_query=query or tool_name or user_intent, entry=entry, page_query=query, expand=expand)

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
            tools = row.get("recommendedTools") or row.get("allowedTools", ())
            tool_terms = {term for tool in tools for term in _terms(tool.removeprefix("vrcforge_"))}
            score = (len(labels & values), bool(tool_name and tool_name in tools), len(labels & terms), len(tool_terms & terms))
            if any(score):
                ranked.append((score, row))
        best = max((score for score, _ in ranked), default=None)
        return [row for score, row in ranked if score == best]

    @staticmethod
    def _tool_hints(found):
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


def project_knowledge(sources, read_preferences, list_diagnostic_records, project_root, *, installed_catalog=None):
    def historical_records():
        if project_root and read_preferences()["crossSessionEnabled"]:
            return list_diagnostic_records(project_root)
        return []
    return KnowledgeContext(sources, historical_records=historical_records, installed_catalog=installed_catalog)


def clue_ref(clue):
    return {"clueId": clue["clueId"], "revision": clue["revision"]}


def clue_changes(visible, view, *, include_details=True):
    """Advance the caller's view of delivered MCP revisions, returning only new facts."""
    changes = {}
    withdrawn = list(view.get("withdrawn", ()))
    if "_availableClueIds" in view:
        # No match is not a withdrawal. Only a successful directory lookup can establish absence.
        available = set(view["_availableClueIds"])
        withdrawn.extend(clue_ref(row) for key, row in visible.items() if key not in available)
    for ref in withdrawn:
        key = ref["clueId"]
        if key in visible and clue_ref(visible[key]) == ref:
            changes.setdefault("withdrawn", []).append(ref)
            del visible[key]
    for clue in (*view.get("historicalClues", ()), *view.get("clueDetails", ())):
        key = clue["clueId"]
        old = visible.get(key)
        if old and clue_ref(old) == clue_ref(clue):
            if include_details and clue.get("details") and not old.get("details"):
                changes.setdefault("clueDetails", []).append({**clue_ref(clue), "details": clue["details"]})
                visible[key] = {**old, "details": clue["details"]}
            continue
        if old:
            changes.setdefault("superseded", []).append(clue_ref(old))
        changes.setdefault("historicalClues", []).append(clue)
        visible[key] = clue
    return changes


def knowledge_changes(view, visible):
    """Do not re-inject legacy automatic diagnostics when resuming a session."""
    from agent_memory_store import DIAGNOSTIC_KINDS

    remaining = {k: v for k, v in view.items()
                 if k not in {"mechanismWarnings", "historicalClues", "clueDetails", "superseded", "withdrawn", "_availableClueIds"}}
    retained = [row for row in view.get("historicalClues", ()) if row.get("kind") not in DIAGNOSTIC_KINDS]
    details = [row for row in view.get("clueDetails", ()) if row["clueId"] in visible]
    return {**remaining, **clue_changes(visible, {**view, "historicalClues": retained, "clueDetails": details})}


def scope_skill_receipts(messages):
    """Only a later identical read may point to an earlier receipt in this history."""
    from agent_handoff_legacy_receipt import projected_object
    from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX

    def key(source):
        return (source.get("name"), source.get("file") or "SKILL.md", source.get("version"))

    page_owners = {}
    seen = {}
    visible_bodies = {}
    for index, message in enumerate(messages):
        text = message.get("content")
        if (visible_bodies and message.get("role") == "system" and message.get("runtimeObservation")
                and isinstance(text, str) and text.startswith(NATIVE_RUNTIME_CONTEXT_PREFIX) and "skillReattachment" in text):
            try:
                context = ensure_dict(json.loads(text[len(NATIVE_RUNTIME_CONTEXT_PREFIX):]))
            except ValueError:
                continue
            changed = False
            for delivery in ensure_dict(context.get("skillReattachment")).get("deliveries") or ():
                page = ensure_dict(delivery)
                body = page.get("text")
                if (isinstance(body, str) and page.get("file") == "SKILL.md" and page.get("start") == 0
                        and page.get("end") == page.get("totalChars") == len(body)
                        and (owner := visible_bodies.get((*key(page), body)))):
                    page.pop("text")
                    page["sameReadAs"] = {"receiptId": owner}
                    changed = True
            if changed:
                messages[index] = {**message, "content": NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(
                    context, ensure_ascii=False, separators=(",", ":"))}
            continue
        if message.get("role") != "tool" or not isinstance(text, str) or not any(
            marker in text for marker in ("installedSkillRead", "installedSkillSource", "skillActivationSource", "retainedResultPage")
        ):
            continue
        try:
            receipt = json.loads(text)
        except ValueError:
            continue
        for obs in receipt.get("observations", ()) if isinstance(receipt, dict) else ():
            if not isinstance(obs, dict) or not isinstance(body := obs.get("observation", ""), str):
                continue
            full = obs.get("installedSkillRead")
            if not full and obs.get("runtimeTool") == "vrcforge_read_installed_skill":
                full = projected_object(body, "installedSkillRead")
            source = obs.get("skillActivationSource") or obs.get("installedSkillSource") or full
            page = projected_object(body, "modelInformationPage")
            if source and (ref := page.get("resultRef")):
                page_owners[ref] = source
            elif not source and obs.get("runtimeTool") == "vrcforge_read_tool_result":
                page = projected_object(body, "retainedResultPage")
                source = page_owners.get(page.get("resultRef"))
            if not isinstance(source, dict) or not source.get("name"):
                continue
            identity = key(source)
            if full:
                instructions = ensure_dict(full).get("instructions")
                if (obs.get("runtimeTool") == "vrcforge_read_installed_skill" and not obs.get("isError")
                        and isinstance(instructions, str) and instructions and full.get("version")
                        and not obs.get("stepId") and message.get("tool_call_id")):
                    visible_bodies.setdefault((*key(full), instructions), message["tool_call_id"])
                identity += ("read", json.dumps(full, ensure_ascii=False, sort_keys=True), body)
            elif page.get("resultRef") and isinstance(page.get("textOffset"), int):
                identity += ("page", body)
            else:
                continue
            if identity not in seen:
                seen[identity] = message["tool_call_id"]
                continue
            obs.pop("installedSkillRead", None)
            obs.pop("skillActivationSource", None)
            obs["installedSkillSource"] = {k: source[k] for k in ("name", "file", "version") if source.get(k)}
            obs["observation"] = ""
            obs["sameReadAs"] = {"receiptId": seen[identity]}
            messages[index] = {**message, "content": json.dumps(receipt, ensure_ascii=False, separators=(",", ":"))}


def todo_knowledge_focus(latest_feedback, active_todo, steps, human_input):
    context = investigation_context(latest_feedback, active_todo)
    live_todos = {row["progressId"] for row in active_todo
                  if row.get("status") not in {"completed", "deleted", "cancelled"}}
    active = [row for row in active_todo
              if row.get("status") == "in_progress" and row.get("investigation")]
    linked = context.get("linkedProgressIds", ())
    focused = [row for row in active if row["progressId"] in linked]
    if not latest_feedback and not human_input:
        focused = active
    knowledge_owner = focused[0] if len(focused) == 1 else None
    # An unlinked new message can use the active work as a reference without assigning ownership.
    reference_items = active if not linked and latest_feedback.get("clientTurnId") else focused
    current_questions = []
    for row in reference_items:
        investigation = row["investigation"]
        view = investigation_focus(investigation)
        if reports := investigation.get("useOutcomes"):
            view["useOutcomes"] = [
                {key: report[key][:200] if key == "note" else report[key]
                 for key in ("experienceId", "outcome", "note", "actionStatus", "observationStatus", "attribution")
                 if key in report} for report in reports[-3:]
            ]
        if view:
            current_questions.append(view)
            # The activeTodo slot carries the comparison for this work item.
            context.setdefault("workItemRefs", []).append(
                {key: row[key] for key in ("progressId", "instanceId", "updatedAt") if row.get(key)}
            )
    intent = str(latest_feedback.get("text") or "")
    if (any(row.get("investigation") and row["progressId"] in live_todos for row in active_todo)
            and (receipts := investigation_results((row["investigation"] for row in reference_items), steps))):
        context["recentResults"] = receipts
    focus = (intent, [row["progressId"] for row in reference_items], current_questions)
    return context, live_todos, knowledge_owner, current_questions, focus


def fresh_knowledge_steps(steps, resumed_action):
    # The approval continuation retains a historical step but has a new write receipt.
    return [{**step, "historical": False} if resumed_action and step.get("actionId") == resumed_action
            and step.get("kind") == "write" and step.get("harnessObservedAt") else step for step in steps]


def knowledge_step_evidence(steps, previous_blocker):
    objects = []
    blocker = None
    for step in steps:
        if step.get("historical") or not step.get("actionId"):
            continue
        refs = KnowledgeContext.entity_refs(step.get("result"), step.get("arguments") or step.get("harnessArguments"))
        if refs:
            objects.extend(ref for ref in refs if ref not in objects)
        outcome = ensure_dict(step.get("outcome"))
        status = outcome.get("status") or step.get("status")
        if status in {"ok", "executed", "done", "completed", "applied"}:
            blocker = None
        elif status in {"failed", "blocked", "not_executed"}:
            route = ensure_dict(outcome.get("next"))
            if (outcome.get("mutationStarted") is False and route.get("action") == "call_tool"
                    and isinstance(route.get("tool"), str) and route["tool"].strip()
                    and isinstance(route.get("arguments"), dict) and not is_catalogue_search(route)):
                # The receipt already gives the main model a concrete correction.
                continue
            blocker = {"tool": step.get("tool"), "reason": str(outcome.get("why") or step.get("error")
                                                               or outcome.get("reason") or "")[:400]}
    blocked = bool(blocker and blocker != previous_blocker)
    return objects, blocker, blocked
