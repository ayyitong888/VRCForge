"""Topic-owned external knowledge projections over existing Gateway Resources."""
from __future__ import annotations

from secrets import token_urlsafe
from threading import RLock
from urllib.parse import urlsplit
from sqlite3 import Error as SQLiteError

from backend.external.resources import resource_identity
from execution_target import project_root_key, validate_execution_target
from agent_investigation_context import investigation_focus, investigation_query, todo_investigation
from backend.context.avatar_reference import read_avatar_reference
from backend.context.knowledge import KnowledgeContext
from backend.context.resources import read_knowledge_topic
from investigation_sources import attribute_uses
from backend.external.resource_contract import McpResourceError


TOOL = "vrcforge_get_knowledge_context"


def _bind_identity(binding, observed):
    # Components and garments inside one avatar can change while investigating it.
    for key in ("projectId", "coreInstanceId", "sceneGuid", "avatarGlobalObjectId"):
        value = observed.get(key)
        if value and key in binding and binding[key] != value:
            raise McpResourceError("Knowledge context belongs to a different Unity target.")
        if value:
            binding[key] = value


class ExternalKnowledge:
    def __init__(self, resources, project_knowledge, build_external_mcp_tools):
        self.resources = resources
        self.project_knowledge = project_knowledge
        self.build_external_mcp_tools = build_external_mcp_tools
        self.lock = RLock()

    def _save(self, base, state, previous=None):
        registry = self.resources.registry
        return registry.publish_knowledge_context(
            urlsplit(base)._replace(query="").geturl(), state, previous=previous,
        )

    def delivered(self, owner, related, pages):
        """Record only original ranges that the MCP response body actually carried."""
        with self.resources.resource_context(f"external:{owner}"), self.lock:
            record = read_knowledge_topic(self.resources, related["contextId"])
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
        if receipt is None and "reference" in arguments:
            return read_avatar_reference(arguments["reference"])
        registry = self.resources.registry
        if not registry or not self.resources.context.get():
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
            record = read_knowledge_topic(self.resources, supplied, project) if supplied else {}
            state = record.get("data") or {}
            binding = dict(state.get("identity", {}))
            if target:
                _bind_identity(binding, resource_identity(target))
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
                reference = self.resources.validate_prompt_resource(uri, "", expected)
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
            service = self.project_knowledge(project)
            focus = investigation_focus(investigation)
            focus_changed = "investigation" in arguments and focus != investigation_focus(state.get("investigation"))
            question = investigation_query(focus)
            if focus_changed and question and not selection:
                selection = {"query": question}
            topic_entities = (entities + [ref for ref in previous.get("objects", ()) if ref not in entities])[:24]
            expand = bool(selection or focus_changed or new_objects or failed or intent != state.get("userIntent", "")
                          or semantics != state.get("modelSemantics", ""))
            # The normal external catalogue owns both the canonical selector and its load call.
            from external_mcp_stdio_catalog import search_external_tools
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
            user_intent = "\n".join(filter(None, (intent, semantics, question)))
            current_entities = entities if focus_changed else topic_entities
            skill = service.select_skill(user_intent=user_intent, entities=current_entities, selection=selection,
                                        prior={} if focus_changed else previous, expand=receipt is None and expand,
                                        tool_name=tool_name, entries=entries)
            matches = search_external_tools(skill.tool_query, self.build_external_mcp_tools("planning", ["*"]), {}
                                            ) if skill.tool_query else {}
            projection = service.resolve(
                skill, user_intent=user_intent, entities=current_entities, selection=selection, visible=visible,
                expand=expand, tool_matches=matches, visible_clues=visible_clues, visible_evidence=sources,
                method_details_only=receipt is not None,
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
