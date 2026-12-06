"""Topic-owned external knowledge projections over existing Gateway Resources."""
from __future__ import annotations

from secrets import token_urlsafe
from threading import RLock
from urllib.parse import urlsplit
from sqlite3 import Error as SQLiteError

from execution_target import project_root_key, validate_execution_target
from agent_investigation_context import investigation_focus, todo_investigation
from knowledge_context import KnowledgeContext
from investigation_sources import attribute_uses
from mcp_resource_registry import McpResourceError


TOOL = "vrcforge_get_knowledge_context"
CONTEXT_PROPERTY = {
    "type": "string", "minLength": 1,
    "description": "Optional contextId returned for this task. Omit it when starting a separate topic.",
}


def delivered_ranges(method, response):
    structured = response.get("structuredContent") or {}
    if method == "prompts/get":
        structured = structured.get("context") or {}
    related = structured.get("relatedContext") or {}
    if not related.get("contextId"):
        return {}, []
    pages = [{key: item[key] for key in ("name", "file", "version", "start", "end", "totalChars") if key in item}
             for item in related.get("deliveries", ()) if item.get("text")]
    if method == "prompts/get" and "promptSource" in related:
        prompt = response["structuredContent"]
        skill = prompt["skill"]
        pages.extend({**related["promptSource"], "file": path, "bodyVisible": True}
                     for path in ["SKILL.md", *(item["path"] for item in skill.get("supportFiles", ()))])
    elif structured.get("tool") == "vrcforge_read_installed_skill":
        read = structured.get("result") or {}
        text = read.get("content") if read.get("file") else read.get("instructions")
        if read.get("ok") is True and read.get("name") and isinstance(text, str) and text:
            pages.append({"name": read["name"], "file": read.get("file") or "SKILL.md",
                          "version": read.get("version"), "start": 0, "end": len(text), "totalChars": len(text)})
    return related, pages


def _bind_identity(binding, observed):
    # Components and garments inside one avatar can change while investigating it.
    for key in ("projectId", "coreInstanceId", "sceneGuid", "avatarGlobalObjectId"):
        value = observed.get(key)
        if value and key in binding and binding[key] != value:
            raise McpResourceError("Knowledge context belongs to a different Unity target.")
        if value:
            binding[key] = value


class ExternalKnowledge:
    def __init__(self, gateway):
        self.gateway = gateway
        self.lock = RLock()

    def topic(self, handle, project=""):
        registry = self.gateway._mcp_resources
        owner = self.gateway._mcp_resource_context.get()
        if not owner or not registry:
            raise McpResourceError("Knowledge context requires the current MCP resource session.")
        origin = registry.validate_reference(handle, expected_type="knowledge_context", context_id=owner)
        record = registry.read(origin["canonicalUri"])["structuredContent"]
        bound = record["data"].get("projectRoot")
        if project and bound and project_root_key(project) != project_root_key(bound):
            raise McpResourceError("Knowledge context belongs to a different project.")
        return record

    def _save(self, base, state, previous=None):
        registry = self.gateway._mcp_resources
        return registry.publish_knowledge_context(
            urlsplit(base)._replace(query="").geturl(), state, previous=previous,
        )

    def delivered(self, owner, related, pages):
        """Record only original ranges that the MCP response body actually carried."""
        with self.gateway.resource_context(f"external:{owner}"), self.lock:
            record = self.topic(related["contextId"])
            state = record["data"]
            spans = list(state.get("visible", []))
            for page in pages:
                if page not in spans:
                    spans.append(page)
            clues = list(state.get("visibleClues", ()))
            for clue in related.get("historicalClues", ()):
                ref = {"clueId": clue["clueId"], "revision": clue["revision"]}
                if ref not in clues:
                    clues.append(ref)
            if spans != state.get("visible", []) or clues != state.get("visibleClues", []):
                self._save(record["canonicalUri"], {**state, "visible": spans, "visibleClues": clues}, previous=record)

    def query(self, arguments, *, receipt=None, tool_name="", captured=(), observation_arguments=None, presented=(), entries=None):
        registry = self.gateway._mcp_resources
        if not registry or not self.gateway._mcp_resource_context.get():
            return {}
        supplied = arguments.get("contextId")
        domain_result = (receipt or {}).get("result")
        facts = domain_result if isinstance(domain_result, dict) else {}
        observed_target = arguments.get("executionTarget") or (receipt or {}).get("executionTarget") or facts.get("executionTarget")
        target = observed_target or (observation_arguments or {}).get("executionTarget")
        failed = bool(receipt and (receipt.get("error") or facts.get("ok") is False
                                   or receipt.get("status") in {"failed", "blocked", "partial"}))
        project = str(arguments.get("projectPath") or registry.project.get() or "")
        if target:
            target = validate_execution_target(target)
            target_project = target["project"]["root"]
            if project and project_root_key(project) != project_root_key(target_project):
                raise McpResourceError("Knowledge target belongs to a different project.")
            project = target_project
        entities = KnowledgeContext.entity_refs(facts, observation_arguments or ({"executionTarget": target} if target else {}))
        with self.lock:
            record = self.topic(supplied, project) if supplied else {}
            state = record.get("data") or {}
            binding = dict(state.get("identity", {}))
            if target:
                _bind_identity(binding, self.gateway._mcp_resource_identity(target))
                if failed or not observed_target:
                    # The request can establish a conflict, but an unverified target cannot bind a topic.
                    binding = dict(state.get("identity", {}))
                    project = state.get("projectRoot", "")
            project = project or state.get("projectRoot", "")
            intent = arguments.get("userIntent") or state.get("userIntent", "")
            semantics = arguments.get("modelSemantics") or state.get("modelSemantics", "")
            previous = state.get("projection", {})
            sources = list(state.get("sourceUris", ()))
            evidence = list(captured)
            for uri in arguments.get("sourceUris", []):
                expected = {**binding, **({"projectRoot": project} if project else {})}
                reference = self.gateway._validate_mcp_prompt_resource(uri, "", expected)
                project = project or (reference.get("identity") or {}).get("projectRoot", "")
                evidence.append(reference)
            for reference in evidence:
                _bind_identity(binding, reference.get("identity") or {})
                if reference["uri"] not in sources:
                    sources.append(reference["uri"])
                for entity in KnowledgeContext.entity_refs(reference.get("data", {})):
                    if entity not in entities:
                        entities.append(entity)
            new_objects = any(entity not in previous.get("objects", ()) for entity in entities)
            operation_uri = (receipt or {}).get("operationResource")
            if operation_uri and operation_uri not in sources:
                sources.append(operation_uri)
            investigation = state.get("investigation")
            if "investigation" in arguments:
                if arguments["investigation"] is not None and not isinstance(arguments["investigation"], dict):
                    raise ValueError("Investigation must be a structured work item or null.")
                investigation = todo_investigation(arguments["investigation"] or {})
                if investigation and investigation.get("useOutcomes"):
                    cited = {use.get(key) for use in investigation["useOutcomes"] for key in ("actionRef", "observationRef")}
                    operations = {}
                    try:
                        owned_uris = registry.investigation_operations(record, project, cited) if record else ()
                    except (McpResourceError, OSError, SQLiteError):
                        owned_uris = ()
                    for uri in owned_uris:
                        try:
                            item = registry.validate_reference(uri, expected_type="operation_receipt", allow_stale=True)
                        except (McpResourceError, OSError, SQLiteError):
                            continue
                        if isinstance(result := item["data"].get("result"), dict):
                            operations[uri] = result
                    attribute_uses(self.gateway, investigation, project, supplied, operations, operations)
            if evidence or operation_uri:
                keep = {*(item["uri"] for item in evidence), *sources[-6:]}
                sources = [uri for uri in sources if uri in keep]
            if receipt is not None and not failed and (not new_objects or (supplied and tool_name == "vrcforge_read_installed_skill")):
                if not supplied:
                    return {}
                next_state = {**state, "sourceUris": sources, "projectRoot": project, "identity": binding}
                if operation_uri:
                    next_state["lastOperationResource"] = operation_uri
                if next_state != state:
                    self._save(record["canonicalUri"], next_state, previous=record)
                return {"contextId": supplied}
            selection = arguments.get("selection")
            service = self.gateway.knowledge_context(project_root=project)
            focus = investigation_focus(investigation)
            focus_changed = "investigation" in arguments and focus != investigation_focus(state.get("investigation"))
            question = "\n".join(filter(None, (focus.get("currentQuestion"), focus.get("observed"), *focus.get("targetRefs", ()))))
            if focus_changed and question and not selection:
                selection = {"query": question}
            topic_entities = (entities + [ref for ref in previous.get("objects", ()) if ref not in entities])[:24]
            expand = bool(selection or focus_changed or new_objects or failed or intent != state.get("userIntent", "")
                          or semantics != state.get("modelSemantics", ""))
            # The normal external catalogue owns both the canonical selector and its load call.
            from external_mcp_stdio_catalog import search_external_tools
            def search(query):
                return search_external_tools(query, self.gateway.build_external_mcp_tools("planning", ["*"]), {})
            prompt_source = None
            if entries is None:
                entries = service.snapshot()
            if presented:
                prompt_name = presented[0]["name"]
                catalog = {row["name"]: row for row in service.catalog(entries)}
                item = catalog.get(prompt_name)
                prompt_source = {"name": prompt_name, "version": presented[0]["version"]}
                # A client reference is a candidate. Only declared, readable names can select a source.
                names = arguments.get("sourceNames", ())
                named = next((catalog[name] for name in names if name in catalog), None)
                if named or (item and not previous.get("sources")):
                    source = named or item
                    file = next((name for name in names if name in source["supportFiles"]), "SKILL.md")
                    selection = {"name": source["name"], "file": file}
                    expand = expand or bool(named)
            # An explicit page offset requests that page again after client compaction.
            requested_page = arguments.get("selection") or {}
            visible = [] if "offset" in requested_page else [*state.get("visible", ()), *presented]
            selected_clue = (selection or {}).get("clueId")
            visible_clues = [ref for ref in state.get("visibleClues", ()) if ref["clueId"] != selected_clue]
            projection = service.resolve(
                user_intent="\n".join(filter(None, (intent, semantics, question))),
                entities=entities if focus_changed else topic_entities,
                selection=selection, prior={} if focus_changed else previous, visible=visible,
                expand=expand, tool_name=tool_name, search=search, entries=entries, visible_clues=visible_clues,
                visible_evidence=sources,
            )
            projection["objects"] = topic_entities
            if receipt is not None and not supplied and not (projection.get("sources") or projection.get("historicalClues")):
                return {}
            compact = {key: projection[key] for key in ("sources", "objects") if key in projection}
            next_state = {**state, "storageProject": state.get("storageProject", project), "projectRoot": project,
                          "userIntent": intent, "modelSemantics": semantics, "projection": compact,
                          "sourceUris": sources, "identity": binding,
                          "lastOperationResource": operation_uri or state.get("lastOperationResource", "")}
            if "investigation" in arguments:
                next_state["investigation"] = investigation
                if investigation is None:
                    next_state["lastOperationResource"] = ""
                    next_state["sourceUris"] = [ref["uri"] for ref in evidence]
            if next_state != state:
                record = self._save(record.get("canonicalUri") or f"vrcforge://knowledge/{token_urlsafe(18)}",
                                    next_state, previous=record)
            return {**projection, "contextId": supplied or record["uri"],
                    **({"promptSource": prompt_source} if prompt_source else {}),
                    **({"sourceUris": sources[-6:]} if sources else {})}
