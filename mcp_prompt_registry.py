"""Native MCP Prompt projection of the one VRCForge Skill registry.

This module owns no Skill definitions.  It receives the existing registry and
Tool catalog through callbacks so internal and external Agents observe the
same IDs, instructions, provenance and capability boundaries.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable, Mapping, Sequence

PROMPT_SCHEMA = "vrcforge.skill_prompt.v1"
PROMPT_CONTEXT_SCHEMA = "vrcforge.prompt_context.v1"

SkillSource = Callable[[], Mapping[str, Any]]
ToolSource = Callable[[str], Sequence[Mapping[str, Any]]]
ResourceValidator = Callable[[str, str, Mapping[str, Any] | None], Mapping[str, Any]]
SupportFilesLoader = Callable[[Mapping[str, Any]], Sequence[Mapping[str, Any]]]


class McpPromptError(ValueError):
    pass


def _json_clone(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    return [str(item) for item in value if str(item).strip()]


def _parse_json_object(value: Any, field: str) -> dict[str, Any]:
    if value in (None, ""):
        return {}
    if isinstance(value, Mapping):
        return _json_clone(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise McpPromptError(f"Prompt argument {field} must be a JSON object") from exc
        if isinstance(parsed, Mapping):
            return _json_clone(parsed)
    raise McpPromptError(f"Prompt argument {field} must be a JSON object")


def _uri_argument(value: Any, field: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise McpPromptError(f"Prompt argument {field} must be a string")
    return value.strip()


def _array_argument(value: Any, field: str) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise McpPromptError(f"Prompt argument {field} must be a JSON string array") from exc
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise McpPromptError(f"Prompt argument {field} must be a JSON string array")
    return value


class McpPromptRegistry:
    def __init__(
        self,
        skill_source: SkillSource,
        tool_source: ToolSource,
        *,
        resource_validate: ResourceValidator | None = None,
        support_files_loader: SupportFilesLoader | None = None,
        skill_snapshot: Callable[..., tuple[dict, dict | None]] | None = None,
        knowledge_query: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self._skill_source = skill_source
        self._tool_source = tool_source
        self._resource_validate = resource_validate
        self._support_files_loader = support_files_loader
        self._skill_snapshot = skill_snapshot
        self._knowledge_query = knowledge_query

    def _skills(self, registry=None) -> list[dict[str, Any]]:
        registry = self._skill_source() if registry is None else registry
        raw = registry.get("skills") if isinstance(registry, Mapping) else None
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
            raise McpPromptError("Shared Skill registry returned an invalid list")
        skills = [dict(item) for item in raw if isinstance(item, Mapping)]
        return [
            item
            for item in skills
            if item.get("skillType") == "package"
            and (
                item.get("source") == "user"
                or (item.get("source") == "builtin" and item.get("distribution") == "bundled")
            )
            and item.get("enabled", True)
            and item.get("available", True)
            and not item.get("disableModelInvocation", False)
            and str(item.get("name") or "").strip()
        ]

    @staticmethod
    def _skill_tools(skill: Mapping[str, Any]) -> list[str]:
        names = _string_list(skill.get("recommendedTools") or skill.get("allowedTools") or skill.get("tools"))
        for step in skill.get("steps") or ():
            if isinstance(step, Mapping):
                names.extend(_string_list(step.get("tools")))
        entrypoint = str(skill.get("entrypointTool") or "").strip()
        if entrypoint:
            names.append(entrypoint)
        allowed = _string_list(skill.get("allowedTools"))
        denied = _string_list(skill.get("disallowedTools"))
        return sorted(name for name in set(names) if (not allowed or name in allowed) and name not in denied)

    @staticmethod
    def _version(skill: Mapping[str, Any], content_hash: str) -> tuple[str, str]:
        declared = str(
            skill.get("version")
            or skill.get("skillVersion")
            or skill.get("packageVersion")
            or ""
        ).strip()
        return (declared, "declared") if declared else (f"content-{content_hash[:12]}", "content-addressed")

    def _descriptor(self, skill: Mapping[str, Any]) -> dict[str, Any]:
        skill_id = str(skill.get("name") or "").strip()
        material = {
            "id": skill_id,
            "instructions": skill.get("instructions"),
            "steps": skill.get("steps"),
            "allowedTools": self._skill_tools(skill),
            "source": skill.get("source"),
            "packageId": skill.get("packageId"),
            "supportFiles": _string_list(skill.get("supportFiles")),
            "guidance": {key: skill.get(key) for key in (
                "whenToUse", "whenNotToUse", "problemBreakdown", "pitfalls", "acceptance",
                "requiredResources", "pausePoints", "gmCases", "gameOnlyAcceptance",
                "permissionMode", "riskLevel", "backupRestore", "toolBlocks",
            )},
        }
        content_hash = _hash(material)
        version, version_source = self._version(skill, content_hash)
        return {
            "name": skill_id,
            "title": str(skill.get("title") or skill_id),
            "description": str(skill.get("description") or skill.get("whenToUse") or skill_id),
            "arguments": [
                {"name": "identityLockUri", "description": "Exact Session Identity Lock Resource URI.", "required": False},
                {"name": "sessionContextUri", "description": "Current session/context Resource URI.", "required": False},
                {"name": "scope", "description": "JSON object with targetItems, doNotTouch, allowedWrites and recordOnlyFindings.", "required": False},
                {"name": "protectedState", "description": "JSON object describing protected objects, assets, properties and user-adjusted state.", "required": False},
                {"name": "userIntent", "description": "The user's current intent, without inferred expansion.", "required": False},
                {"name": "contextId", "description": "Knowledge context returned for this same task.", "required": False},
                {"name": "modelSemantics", "description": "Known semantic choices such as the wardrobe parameter meaning.", "required": False},
                {"name": "referenceSources", "description": "JSON array of exact Resource URIs or approved references.", "required": False},
                {"name": "acceptanceCriteria", "description": "JSON array of task-specific acceptance criteria.", "required": False},
            ],
            "_meta": {
                "schema": PROMPT_SCHEMA,
                "skillId": skill_id,
                "version": version,
                "versionSource": version_source,
                "contentHash": content_hash,
                "hashScope": "prompt-and-support-declarations",
                "supportFilePaths": material["supportFiles"],
                "supportContentSource": "Call prompts/get for the declared support file contents.",
                "source": str(skill.get("source") or "builtin"),
                "packageId": str(skill.get("packageId") or ""),
                "permissionMode": str(skill.get("permissionMode") or "instruction_only"),
                "riskLevel": str(skill.get("riskLevel") or "low"),
                "planningVisible": True,
                "writeToolsCallableInPlanning": False,
            },
        }

    def list(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        params = params if isinstance(params, Mapping) else {}
        try:
            offset = int(params.get("cursor") or 0)
            page_size = int(params.get("pageSize") or 100)
        except (TypeError, ValueError) as exc:
            raise McpPromptError("cursor and pageSize must be integers") from exc
        if offset < 0 or page_size < 1 or page_size > 500:
            raise McpPromptError("cursor/pageSize are out of range")
        prompts = sorted((self._descriptor(skill) for skill in self._skills()), key=lambda item: item["name"])
        page = prompts[offset : offset + page_size]
        next_offset = offset + len(page)
        generation = _hash(
            [(item["name"], item["_meta"]["version"], item["_meta"]["contentHash"]) for item in prompts]
        )
        return {
            "prompts": page,
            "promptGeneration": generation,
            **({"nextCursor": str(next_offset)} if next_offset < len(prompts) else {}),
        }

    def generation(self) -> str:
        return str(self.list({"pageSize": 1}).get("promptGeneration") or "")

    def get(self, name: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
        args = arguments if isinstance(arguments, Mapping) else {}
        registry = entries = None
        if self._skill_snapshot:
            context_args = ("userIntent", "modelSemantics", "referenceSources", "sessionContextUri", "contextId")
            include_knowledge = self._knowledge_query is not None and any(args.get(key) for key in context_args)
            registry, entries = self._skill_snapshot(name, include_knowledge=include_knowledge)
        skill = next((item for item in self._skills(registry) if str(item.get("name") or "") == name), None)
        if skill is None:
            raise McpPromptError(f"Unknown or unavailable Skill Prompt: {name}")
        scope = {
            "targetItems": [],
            "doNotTouch": [],
            "allowedWrites": [],
            "recordOnlyFindings": [],
            **_parse_json_object(args.get("scope"), "scope"),
        }
        protected_state = {
            "objects": [],
            "assets": [],
            "properties": [],
            "userAdjustedStates": [],
            **_parse_json_object(args.get("protectedState"), "protectedState"),
        }
        identity_lock_uri = _uri_argument(args.get("identityLockUri"), "identityLockUri")
        session_context_uri = _uri_argument(args.get("sessionContextUri"), "sessionContextUri")
        declared_required_resources = skill.get("requiredResources")
        required_resources = (
            _string_list(declared_required_resources)
            if declared_required_resources is not None
            else ["identityLockUri", "sessionContextUri"]
        )
        supplied = {
            "identityLockUri": identity_lock_uri,
            "sessionContextUri": session_context_uri,
        }
        missing = [field for field in required_resources if not supplied.get(field)]
        identity_resource = None
        context_resource = None
        if identity_lock_uri and self._resource_validate:
            identity_resource = self._resource_validate(identity_lock_uri, "session_identity_lock", None)
            identity = identity_resource.get("identity") if isinstance(identity_resource, Mapping) else None
            # The Gateway publishes either flat identity anchors or an
            # executionTarget reference; both are bound states.
            bound = isinstance(identity, Mapping) and bool(
                identity.get("executionTarget")
                or any(identity.get(key) for key in ("projectId", "namespace", "projectRoot", "coreInstanceId"))
            )
            if not bound:
                raise McpPromptError("Identity Lock Resource is unbound")
        elif identity_lock_uri:
            missing.append("identityLockUri")
        if session_context_uri and self._resource_validate:
            expected = dict(identity_resource.get("identity") or {}) if identity_resource else {}
            context_resource = self._resource_validate(session_context_uri, "", expected or None)
            if context_resource.get("resourceType") not in {
                "operation_receipt", "unity_snapshot", "control_graph", "gm_runtime", "checkpoint_diff"
            }:
                raise McpPromptError("Session context must be captured operation or Unity state, not catalog metadata")
        elif session_context_uri:
            missing.append("sessionContextUri")
        support_files = self._load_support_files(skill)
        checkpoint_policy = self._checkpoint_policy(skill, support_files)
        all_tools = {str(item.get("name") or ""): item for item in self._tool_source("execution")}
        planning_names = {str(item.get("name") or "") for item in self._tool_source("planning")}
        skill_tools = self._skill_tools(skill)
        planning_tools = [name for name in skill_tools if name in planning_names]
        write_tools = [name for name in skill_tools if name in all_tools and name not in planning_names]
        write_blocks = sorted(
            {
                str((all_tools[name].get("_meta") or {}).get("toolBlock") or "")
                for name in write_tools
                if isinstance(all_tools[name].get("_meta"), Mapping)
                and str((all_tools[name].get("_meta") or {}).get("toolBlock") or "")
            }
        )
        tool_blocks = _string_list(skill.get("toolBlocks"))
        gm_relevant = "integrations/gesture-manager" in tool_blocks or any("gesture_manager" in name for name in skill_tools)
        prompt_context = {
            "schema": PROMPT_CONTEXT_SCHEMA,
            "identityLockUri": identity_lock_uri or None,
            "sessionContextUri": session_context_uri or None,
            "scope": scope,
            "protectedState": protected_state,
            "userIntent": str(args.get("userIntent") or ""),
            "modelSemantics": str(args.get("modelSemantics") or ""),
            "referenceSources": _array_argument(args.get("referenceSources"), "referenceSources"),
            "acceptanceCriteria": _array_argument(args.get("acceptanceCriteria"), "acceptanceCriteria") or _string_list(skill.get("acceptance")),
            "requiredResources": required_resources,
            "missingRequiredResources": missing,
            "pausePoints": _string_list(skill.get("pausePoints")) or [
                "Before loading or calling any write Tool, confirm execution scope and checkpoint timing.",
                "After a user-adjustment handoff prepare, stop with awaiting_user; do not poll, scan, save, capture or resume in the same turn.",
                "Before game-only acceptance, report what remains for the user to verify in VRChat.",
            ],
            "gmCases": _string_list(skill.get("gmCases")) or (
                [
                    "Enter Play Mode for the exact Avatar and poll until Gesture Manager is ready.",
                    "Set exact parameters, read back parameters/Animator/active objects/components, wait for PhysBone settle, and capture only if requested.",
                    "Restore defaults and exit Play Mode; record gmValidated separately from gameValidated.",
                ]
                if gm_relevant
                else []
            ),
            "gameOnlyAcceptance": (
                _string_list(skill.get("gameOnlyAcceptance"))
                if skill.get("gameOnlyAcceptance") is not None
                else [
                    "First-person shader behavior, final particle space, actual audio, Contact/DPS interaction, formal Build & Test and Upload remain user/game validation unless explicit evidence exists.",
                ]
            ),
            "planningTools": planning_tools,
            "executionWriteTools": write_tools,
            "writeToolBlocksToLoad": write_blocks,
            "checkpointPolicy": checkpoint_policy,
            "awaitingUserHardStop": True,
            "status": "awaiting_resources" if missing else "ready_for_planning",
        }
        descriptor = self._descriptor(skill)
        if self._knowledge_query and any((prompt_context["userIntent"], prompt_context["modelSemantics"],
                                          prompt_context["referenceSources"], context_resource, args.get("contextId"))):
            knowledge = self._knowledge_query(
                {"userIntent": prompt_context["userIntent"], "modelSemantics": prompt_context["modelSemantics"],
                 "contextId": args.get("contextId"),
                 "sourceUris": [s for s in prompt_context["referenceSources"] if s.startswith("vrcforge://")],
                 "sourceNames": [s for s in prompt_context["referenceSources"] if not s.startswith("vrcforge://")],
                 "projectPath": (context_resource or identity_resource or {}).get("identity", {}).get("projectRoot")},
                captured=[context_resource] if context_resource else [],
                **({"entries": entries} if entries is not None else {}),
                presented=[{"name": name, "version": skill.get("version") or skill.get("packageVersion"),
                            "file": path, "bodyVisible": True}
                           for path in ["SKILL.md", *(row["path"] for row in support_files)]],
            )
            if knowledge:
                prompt_context["relatedContext"] = knowledge
        prompt_payload = {
            "schema": PROMPT_SCHEMA,
            "skill": {
                "id": name,
                "title": descriptor["title"],
                "description": descriptor["description"],
                "whenToUse": str(skill.get("whenToUse") or ""),
                "whenNotToUse": str(skill.get("whenNotToUse") or ""),
                "instructions": str(skill.get("instructions") or ""),
                "problemBreakdown": _json_clone(skill.get("problemBreakdown") or []),
                "steps": _json_clone(skill.get("steps") or []),
                "pitfalls": _json_clone(skill.get("pitfalls") or []),
                "supportFiles": support_files,
            },
            "context": prompt_context,
            "provenance": descriptor["_meta"],
            "rules": [
                "Read required Resources before acting; if unavailable, request an explicit read Tool and do not guess.",
                "Prompt visibility never grants write authority. Planning may use only listed read/preview Tools.",
                "In execution, load only the listed write Tool Blocks and preserve approval and checkpoint requirements.",
                "Use the selected Tool's canonical input schema for target identity and arguments. Keep the project, scene and target object consistent with the requested scope.",
            ],
        }
        return {
            "description": descriptor["description"],
            "messages": [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": json.dumps(prompt_payload, ensure_ascii=False, indent=2, allow_nan=False),
                    },
                }
            ],
            "structuredContent": prompt_payload,
            "_meta": descriptor["_meta"],
        }

    def _load_support_files(self, skill: Mapping[str, Any]) -> list[dict[str, str]]:
        declared = _string_list(skill.get("supportFiles"))
        if not declared:
            return []
        if "_supportContents" in skill:
            return skill["_supportContents"]
        if self._support_files_loader is None:
            raise McpPromptError("Declared Skill support content is unavailable; its loader is not configured")
        loaded = self._support_files_loader(skill)
        files: dict[str, dict[str, str]] = {}
        for item in loaded:
            path, value = item.get("path"), item.get("content")
            if path not in declared or path in files or not isinstance(value, str):
                raise McpPromptError("Support loader must return each exact declared UTF-8 file once")
            files[path] = {"path": path, "content": value}
        if len(files) != len(declared):
            raise McpPromptError("Declared Skill support files are missing")
        return [files[path] for path in declared]

    @staticmethod
    def _checkpoint_policy(skill: Mapping[str, Any], support_files: Sequence[Mapping[str, Any]]) -> str:
        """Project a required checkpoint from the signed workflow contract."""
        for item in support_files:
            path = str(item.get("path") or "")
            if not path.startswith("workflows/") or not path.lower().endswith(".json"):
                continue
            try:
                workflow = json.loads(str(item.get("content") or ""))
            except (TypeError, ValueError):
                continue
            checkpoint = workflow.get("checkpoint") if isinstance(workflow, Mapping) else None
            if not isinstance(checkpoint, Mapping) or checkpoint.get("required") is not True:
                continue
            boundaries = _string_list(checkpoint.get("boundaries"))
            policy = "Checkpoint required before approved writes."
            if boundaries:
                policy += " Boundaries: " + ", ".join(boundaries) + "."
            return policy
        return str(skill.get("backupRestore") or "Checkpoint before the first approved write and before destructive transitions.")

__all__ = [
    "McpPromptError", "McpPromptRegistry", "PROMPT_CONTEXT_SCHEMA", "PROMPT_SCHEMA",
]
