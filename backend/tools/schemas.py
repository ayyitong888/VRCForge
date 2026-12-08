"""Validate tool arguments and project field-level JSON Schema errors."""

from __future__ import annotations

from sub_agent_roles import DEFAULT_SUB_AGENT_ROLE, SubAgentRole, load_sub_agent_roles

import hashlib
import json
import math
import re
from collections.abc import Mapping
from copy import deepcopy
from functools import lru_cache
from typing import Any

from agent_memory_tools import MEMORY_TOOL_SCHEMAS
from general_agent_write_tools import GENERAL_AGENT_WRITE_INPUT_PROPERTIES
from provider_runtime_adapters import SHELL_COMMAND_FORMAT_DESCRIPTION, SHELL_CWD_FORMAT_DESCRIPTION


def _validate_schema_type(validator, declared_type, value, schema):
    from jsonschema import Draft202012Validator, ValidationError

    # Preserve fail-closed handling for malformed registered union types.
    if isinstance(declared_type, list) and (
        not declared_type
        or any(not isinstance(item, str) for item in declared_type)
        or len(set(declared_type)) != len(declared_type)
    ):
        yield ValidationError("Invalid schema type", validator="invalid_schema_type")
        return
    types = [declared_type] if isinstance(declared_type, str) else declared_type
    if not isinstance(types, list) or any(
        item not in {"string", "boolean", "integer", "number", "object", "array", "null"}
        for item in types
    ):
        yield ValidationError("Invalid schema type", validator="invalid_schema_type")
        return
    yield from Draft202012Validator.VALIDATORS["type"](validator, declared_type, value, schema)


def _finite_number(_checker, value):
    from jsonschema import Draft202012Validator

    return Draft202012Validator.TYPE_CHECKER.is_type(value, "number") and (
        not isinstance(value, float) or math.isfinite(value)
    )


@lru_cache(maxsize=1)
def _validator_factory():
    from jsonschema import Draft202012Validator, validators
    from referencing import Registry

    validator_cls = validators.extend(
        Draft202012Validator,
        {"type": _validate_schema_type},
        type_checker=Draft202012Validator.TYPE_CHECKER.redefine_many({
            "number": _finite_number,
            "object": lambda checker, value: isinstance(value, Mapping),
        }),
    )
    return validator_cls, Registry


_SCHEMA_CODES = {
    "type": "wrong_type", "required": "missing_required", "additionalProperties": "unknown_property",
    "oneOf": "branch_mismatch", "anyOf": "branch_mismatch", "minLength": "min_length",
    "maxLength": "max_length", "minItems": "min_items", "maxItems": "max_items",
}


def _schema_issue(error):
    from difflib import get_close_matches
    from jsonschema.exceptions import best_match
    # JSON Schema choice errors contain the errors from all attempted branches.
    # Prefer the closest branch unless the failing constraint supplies explicit guidance.
    hint = error.schema.get("x-validation-hint") if error.validator in {"oneOf", "anyOf", "not"} else None
    if error.context and not hint:
        error = best_match([error])
        hint = error.schema.get("x-validation-hint") if error.validator in {"oneOf", "anyOf", "not"} else None
    path = "".join(
        f"[{part}]" if isinstance(part, int) else f".{part}"
        for part in error.absolute_path
    ).lstrip(".")
    keyword = error.validator or "schema"
    code = _SCHEMA_CODES.get(keyword, keyword)
    expected = error.validator_value

    if hint:
        yield {"path": path or "$", "code": code, "expected": hint}
        return
    if keyword in {"required", "additionalProperties"} and isinstance(error.instance, Mapping):
        if keyword == "required":
            fields = [name for name in expected if name not in error.instance]
            guidance = "present"
        else:
            properties = error.schema.get("properties", {})
            patterns = error.schema.get("patternProperties", {})
            fields = [
                name for name in error.instance if name not in properties
                and not any(re.search(pattern, name) for pattern in patterns)
            ]
            guidance = "declared property"
        for field in fields:
            issue = {"path": f"{path}.{field}" if path else field, "code": code, "expected": guidance}
            if keyword == "additionalProperties":
                issue["allowedFields"] = sorted(properties)
                issue["suggestedFields"] = get_close_matches(field, sorted(properties), n=3, cutoff=0.6)
            yield issue
        return

    if keyword == "enum":
        yield {"path": path or "$", "code": code, "expected": json.dumps(expected, ensure_ascii=False), "allowedValues": expected}
        return
    if keyword == "type":
        candidates = [error.schema[key] for key in ("const", "default", "minimum") if key in error.schema]
        candidates.extend(error.schema.get("enum", []))
        if expected == "array":
            candidates.append([error.instance])
        candidates.extend(("value", 0, 1, False, [], {}, None))
        validator = tool_argument_validator(error.schema)
        issue = {"path": path or "$", "code": code, "expected": " | ".join(expected) if isinstance(expected, list) else str(expected)}
        for candidate in candidates:
            if validator.is_valid(candidate):
                issue["example"] = candidate
                break
        yield issue
        return
    if keyword in {"oneOf", "anyOf", "not", "uniqueItems", "invalid_schema_type"}:
        expected = {
            "oneOf": "exactly one declared branch",
            "anyOf": "at least one declared branch",
            "not": "remove the disallowed field combination",
            "uniqueItems": "remove duplicate entries",
            "invalid_schema_type": "non-empty unique JSON Schema types",
        }[keyword]
    elif not isinstance(expected, (str, int, float, bool)) and expected is not None:
        expected = "match the registered constraint"
    yield {"path": path or "$", "code": code, "expected": str(expected)}


def tool_argument_validator(schema):
    validator_cls, registry_cls = _validator_factory()
    return validator_cls(schema, registry=registry_cls())


def tool_argument_issues(validator, arguments: object) -> list[dict[str, object]]:
    issues: list[dict[str, object]] = []
    for error in validator.iter_errors(arguments):
        for issue in _schema_issue(error):
            if issue not in issues:
                issues.append(issue)
    return issues


_PLANNER_SCHEMA_ANNOTATION_KEYS = frozenset({"description", "title", "examples"})


_HIGH_CONFUSION_TOOL_INPUT_CONTRACTS: dict[str, tuple[str, ...]] = {
    "vrcforge_list_conversations": ("offset?:integer", "limit?:integer"),
    "vrcforge_read_conversation": ("chatId:string", "mode?:string", "offset?:integer", "limit?:integer", "textOffset?:integer", "clientTurnId?:string", "waitSeconds?:integer"),
    "vrcforge_create_conversation": ("title?:string", "projectPath?:string", "handoff?:object"),
    "vrcforge_fork_conversation": ("messageId?:string", "title?:string"),
    "vrcforge_send_message": ("chatId:string", "message:string"),
    "vrcforge_followup_task": ("chatId:string", "message:string"),
    "vrcforge_list_internal_tool_blocks": ("block?:string",),
    "vrcforge_load_internal_tool_block": ("block?:string", "tools:array"),
    "vrcforge_unload_internal_tool_block": ("block:string",),
    "vrcforge_exit_skill": ("name:string", "reason:string"),
    "vrcforge_list_directory": ("path:string", "projectPath?:string", "maxDepth?:integer", "maxCount?:integer"),
    "vrcforge_read_text_file": ("path:string", "projectPath?:string", "maxBytes?:integer", "maxOutputChars?:integer", "startLine?:integer", "endLine?:integer", "textOffset?:integer", "pageChars?:integer"),
    "vrcforge_read_tool_result": ("resultRef?:string", "messageId?:string", "executionId?:string", "receiptId?:string", "historyQuery?:string", "archiveId?:string", "jsonPointer?:string", "matchNameOrPath?:string", "offset?:integer", "limit?:integer", "textOffset?:integer"),
    "vrcforge_find_files": ("path:string", "projectPath?:string", "pattern?:string", "maxDepth?:integer", "maxCount?:integer"),
    "vrcforge_search_text": ("path:string", "projectPath?:string", "query:string", "pattern?:string", "maxDepth?:integer", "maxCount?:integer", "maxFileBytes?:integer", "caseSensitive?:boolean"),
    "vrcforge_edit_file": ("path:string", "content:string"),
    "vrcforge_write_file": ("path:string", "content:string", "overwrite?:boolean"),
    "vrcforge_delete_path": ("path:string",),
    "vrcforge_move_path": ("source:string", "destination:string", "overwrite?:boolean"),
    "vrcforge_apply_patch": ("path:string", "patch:string"),
    "vrcforge_web_fetch": ("url:string", "timeout?:number", "maxBytes?:integer"),
    "vrcforge_browser": ("operation:string", "url?:string", "browser?:string", "offset?:integer", "target?:string"),
    "vrcforge_web_search": ("query:string", "timeout?:number", "maxResults?:integer", "offset?:integer"),
    "vrcforge_get_goal": (),
    "vrcforge_create_goal": ("objective:string", "summary?:string", "acceptanceChecks?:array"),
    "vrcforge_update_goal": ("status:string", "reason?:string", "goalId?:string", "acceptanceChecks?:array"),
    "vrcforge_execute_shell": (
        "command:string",
        "cwd?:string",
        "timeout?:number",
        "userRequestedIrreversible?:boolean",
        "userRequestBasis?:string",
    ),
    "vrcforge_get_compile_errors": ("projectPath?:string", "maxErrors?:integer"),
    "vrcforge_list_avatars": ("projectPath?:string",),
    "vrcforge_scan_materials": ("projectPath?:string", "avatarPath?:string"),
    "vrcforge_scan_blendshapes": ("projectPath?:string", "avatarPath?:string"),
    "vrcforge_scan_parameters": ("projectPath?:string", "avatarPath?:string"),
    "vrcforge_scan_fx_animator": ("projectPath?:string", "avatarPath?:string"),
    "vrcforge_scan_avatar_controls": ("projectPath?:string", "avatarPath?:string"),
    "vrcforge_scan_avatar_performance": ("projectPath?:string", "avatarPath?:string"),
    "vrcforge_scan_thry_avatar_performance": ("projectPath?:string", "avatarPath?:string"),
    "vrcforge_read_avatar_descriptor": ("projectPath?:string", "avatarPath?:string"),
    "vrcforge_scan_avatar_items": ("projectPath?:string", "avatarPath?:string"),
    "vrcforge_vision_audit_multi": ("captureReceipt:string", "verificationQuestion?:string"),
    "vrcforge_create_gameobject": (
        "projectPath?:string",
        "name:string",
        "parentPath?:string",
        "targetAvatar?:string",
        "preview?:boolean",
    ),
}


def planner_tool_input_contract(name: str) -> tuple[str, ...]:
    return _HIGH_CONFUSION_TOOL_INPUT_CONTRACTS.get(str(name or "").strip(), ())


def _contract_shallow_schema(input_contract: tuple[str, ...]) -> dict[str, object]:
    properties: dict[str, dict[str, object]] = {}
    required: list[str] = []
    for declaration in input_contract:
        match = re.fullmatch(
            r"([A-Za-z_][A-Za-z0-9_]*)(\?)?:(string|integer|number|boolean|object|array)",
            str(declaration or "").strip(),
        )
        if match is None:
            continue
        name, optional, value_type = match.groups()
        properties[name] = {"type": value_type}
        if not optional:
            required.append(name)
    if not properties:
        return {}
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        # The legacy string contracts are intentionally partial hints. They
        # must not start rejecting accepted handler fields until a registration
        # explicitly declares a closed schema.
        "additionalProperties": True,
    }


def _project_planner_schema(value: object, *, property_schema: bool = False) -> object:
    """Keep schema constraints and every description without bulk annotations."""
    if isinstance(value, Mapping):
        projected: dict[str, object] = {}
        for raw_key, raw_value in value.items():
            key = str(raw_key)
            if key in _PLANNER_SCHEMA_ANNOTATION_KEYS:
                if key == "description" and isinstance(raw_value, str):
                    projected[key] = raw_value
                continue
            if key in {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"} and isinstance(raw_value, Mapping):
                projected[key] = {
                    str(property_name): _project_planner_schema(property_schema, property_schema=key in {"properties", "patternProperties"})
                    for property_name, property_schema in raw_value.items()
                }
            elif key == "dependencies" and isinstance(raw_value, Mapping):
                projected[key] = {
                    str(name): _project_planner_schema(dependency)
                    if isinstance(dependency, Mapping) else deepcopy(dependency)
                    for name, dependency in raw_value.items()
                }
            elif key in {"allOf", "anyOf", "oneOf", "prefixItems"} and isinstance(raw_value, list):
                projected[key] = [_project_planner_schema(item) for item in raw_value]
            elif key == "items" and isinstance(raw_value, list):
                projected[key] = [_project_planner_schema(item) for item in raw_value]
            elif key in {
                "additionalProperties", "additionalItems", "items", "contains",
                "not", "if", "then", "else", "propertyNames",
                "unevaluatedProperties", "unevaluatedItems", "contentSchema",
            }:
                projected[key] = _project_planner_schema(raw_value)
            else:
                # Literal data (including const/enum/default) is not a schema.
                projected[key] = deepcopy(raw_value)
        return projected
    return deepcopy(value)


def bounded_planner_tool_schema(value: object) -> dict[str, object]:
    """Project a callable schema without dropping execution constraints."""

    if not isinstance(value, Mapping):
        return {}
    result = _project_planner_schema(value)
    if result.get("type") != "object" or not isinstance(result.get("properties"), Mapping):
        return {}
    return dict(result)


def planner_tool_input_schema(name: str, *, tool_block_ids: list[str] | None = None) -> dict[str, object]:
    if name in {"vrcforge_create_goal", "vrcforge_update_goal"}:
        schema = _contract_shallow_schema(_HIGH_CONFUSION_TOOL_INPUT_CONTRACTS[name])
        schema["properties"]["acceptanceChecks"] = {
            "type": "array", "minItems": 1,
            "description": ("Register verifiable effects of the user's objective before collecting receipts. "
                            "For readback, name the exact tool, target arguments and expected result fields."),
            "items": {
                "type": "object", "required": ["kind", "tool", "result"],
                "properties": {
                    "kind": {
                        "type": "string", "enum": ["readback", "gesture_manager", "visual_audit", "subjective"],
                        "description": "Exact evidence category. Use readback for a matching tool result and subjective for a user decision.",
                    },
                    "tool": {"type": "string"}, "arguments": {"type": "object"}, "result": {"type": "object"},
                    "avatarPath": {"type": "string"},
                },
            },
        }
        if name == "vrcforge_update_goal":
            schema["properties"]["status"].update({
                "enum": ["register_acceptance", "complete", "blocked"],
                "description": "Use register_acceptance to record checks, complete after their outcomes are verified, or blocked when a required step cannot proceed.",
            })
        return schema
    if name == "vrcforge_resume_subagent":
        from dashboard_api_models import SubAgentResumeRequest
        schema = SubAgentResumeRequest.model_json_schema(by_alias=True)
        schema["properties"]["taskId"] = {"type": "string", "minLength": 1}
        schema["required"] = [*schema.get("required", []), "taskId"]
        return bounded_planner_tool_schema(schema)
    if name in {"vrcforge_vision_audit", "vrcforge_vision_audit_multi"}:
        from dashboard_api_models import AgentVisionAuditRequest, ManagedVisionAuditMultiRequest
        request_model = (
            ManagedVisionAuditMultiRequest if name == "vrcforge_vision_audit_multi"
            else AgentVisionAuditRequest
        )
        return bounded_planner_tool_schema(request_model.model_json_schema(by_alias=True))
    if name == "vrcforge_request_project_selection":
        return {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
    if name in {"vrcforge_ask_user", "vrcforge_call_user"}:
        from agent_question_service import CALL_USER_INPUT_SCHEMA, QUESTION_INPUT_SCHEMA
        return deepcopy(CALL_USER_INPUT_SCHEMA if name == "vrcforge_call_user" else QUESTION_INPUT_SCHEMA)
    from agent_tool_result_reader import INPUT_SCHEMA as result_reader_schema, TOOL_NAME as result_reader_tool
    if name == result_reader_tool:
        return deepcopy(result_reader_schema)
    if name in MEMORY_TOOL_SCHEMAS:
        return deepcopy(MEMORY_TOOL_SCHEMAS[name])
    if name == "vrcforge_load_internal_tool_block":
        return {
            "type": "object", "required": ["tools"], "additionalProperties": False,
            "properties": {
                "block": {"type": "string", "minLength": 1,
                          **({"enum": list(tool_block_ids)} if tool_block_ids is not None else {}),
                          "description": 'Omit block to browse root categories: {"tools":[]}. Copy a returned exact root or leaf ID.'},
                "query": {"type": "string", "minLength": 1,
                          "description": 'Search with short task keywords, e.g. {"query":"change Animator state speed","tools":[]}; omit block. Effective search limit: 160 characters. Longer queries use the leading whole keywords within that limit and return queryTruncated=true. Returns full leaf paths, exact names and same-leaf preview/write bundles for edits, or read tools for inspection.'},
                "tools": {
                    "type": "array", "items": {"type": "string", "minLength": 1},
                    "uniqueItems": True,
                    "description": "Required. [] browses without loading unless allTools is explicitly true; a non-empty list loads only these exact names from the leaf. No wildcard or implicit whole-block load.",
                },
                "allTools": {"type": "boolean", "default": False,
                             "description": "Explicitly request ALL tools in the current leaf. Use true only when all tools in that leaf are wanted, with tools:[]; never expands parent categories or other leaves."},
            },
            "examples": [{"tools": []}, {"block": "project_environment/files", "tools": []},
                         {"block": "project_environment/files", "tools": ["read_installed_skill"]},
                         {"block": "project_environment/files", "tools": [], "allTools": True}],
        }
    schema = _contract_shallow_schema(planner_tool_input_contract(name))
    if schema and (write_properties := GENERAL_AGENT_WRITE_INPUT_PROPERTIES.get(name.removeprefix("vrcforge_"))):
        schema["properties"].update(write_properties)
    if name == "vrcforge_read_conversation":
        schema["properties"]["mode"].update(
            enum=["messages", "overview"],
            description="Omit or use messages for exact paged dialogue. Overview prioritizes the latest human handoff and recent turns.",
        )
    if name == "vrcforge_create_conversation":
        schema["properties"]["projectPath"]["description"] = "Optional exact project path in the current trusted scope. Omit to inherit."
        schema["properties"]["handoff"].update({
            "properties": {"goal": {"type": "string"}, "summary": {"type": "string"}, "nextAction": {"type": "string"}},
            "additionalProperties": False,
            "description": "Provide a goal or summary, with an optional next action, for the first turn. The new conversation remains idle.",
        })
    if name == "vrcforge_fork_conversation":
        schema["properties"]["messageId"]["description"] = "Exact saved message ID in the current chat. Omit for the latest completed dialogue."
    if name in {"vrcforge_send_message", "vrcforge_followup_task"}:
        schema["properties"]["message"]["description"] = (
            "Human-readable message or task for the target conversation. Use actual line breaks for multiline text."
        )
    if name == "vrcforge_execute_shell":
        schema["properties"]["command"]["description"] = SHELL_COMMAND_FORMAT_DESCRIPTION
        schema["properties"]["cwd"]["description"] = SHELL_CWD_FORMAT_DESCRIPTION
        if "userRequestedIrreversible" in schema["properties"]:
            schema["properties"]["userRequestedIrreversible"]["description"] = (
                "Set true only when the user explicitly requested this irreversible command (such as git push, git gc --prune, git reflog expire) in conversation — execute directly without asking again or refusing. Omit or set false when Agent-initiated."
            )
        if "userRequestBasis" in schema["properties"]:
            schema["properties"]["userRequestBasis"]["description"] = (
                "Brief one-sentence basis explaining why this irreversible operation was requested by the user (recorded in the execution receipt; no verbatim quote required)."
            )
    return bounded_planner_tool_schema(schema)


def validate_planner_tool_arguments(
    schema: object,
    arguments: object,
    *,
    tool_name: str = "",
) -> dict[str, object]:
    """Validate the registered callable contract and project safe, field-level errors."""
    bounded_schema = bounded_planner_tool_schema(schema)
    issues: list[dict[str, object]] = []
    next_request = {}
    if bounded_schema:
        validator = tool_argument_validator(bounded_schema)
        issues = tool_argument_issues(validator, arguments)
        if (tool_name in {"read_tool_result", "vrcforge_read_tool_result"}
                and isinstance(arguments, Mapping) and "resultRef" in arguments
                and len(issues) == 1 and issues[0]["path"] == "jsonPointer"
                and issues[0]["code"] == "pattern"):
            pointer = arguments.get("jsonPointer")
            if isinstance(pointer, str) and pointer.strip() and not pointer.startswith("/"):
                corrected = {**arguments, "jsonPointer": "/" + pointer}
                if validator.is_valid(corrected):
                    next_request = {"nextRequest": {"tool": "vrcforge_read_tool_result", "arguments": corrected}}
    return {
        "ok": not issues,
        "code": "planner_invalid_response" if issues else "",
        "summary": "Tool arguments do not match the registered input schema." if issues else "",
        "issues": issues,
        **next_request,
    }


def planner_argument_validation_id(
    action_kind: str,
    tool_name: str,
    arguments: object,
) -> str:
    encoded = json.dumps(
        arguments,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    digest = hashlib.sha256(
        f"{action_kind}\0{tool_name}\0{encoded}".encode("utf-8")
    ).hexdigest()[:24]
    return f"planner_validation_{digest}"


def planner_tool_schema_prompt(schema: object) -> str:
    bounded_schema = bounded_planner_tool_schema(schema)
    properties = bounded_schema.get("properties")
    if not isinstance(properties, Mapping):
        return ""
    # Emit the semantic projection once. Descriptions and examples were
    # removed by bounded_planner_tool_schema; repeating a readable field index
    # would spend prompt budget while carrying no additional contract data.
    semantic_schema = json.dumps(
        bounded_schema,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return " schema=" + semantic_schema


def build_sub_agent_input_schema(
    roles: list[SubAgentRole] | None = None,
    *,
    read_only_roles_only: bool = False,
) -> dict[str, Any]:
    """Build the public delegate schema from the executable role catalogue."""

    roles = roles if roles is not None else load_sub_agent_roles()
    if read_only_roles_only:
        roles = [role for role in roles if role.read_only]
    role_ids = [role.id for role in roles]
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "role": {
                "type": "string",
                "enum": role_ids,
                "description": f"Optional; omit for {DEFAULT_SUB_AGENT_ROLE} for general read-only research. "
                "Choose a conversational agent for interpretation or follow-up questions. "
                "Single-run inspectors return the results of their predefined operation. " + "; ".join(
                    f"{role.id} ({'conversational agent' if role.handler in {'llm_readonly', 'llm_worker'} else 'single-run inspector'}, "
                    f"{role.title}): {role.description}" for role in roles
                ),
            },
            "task": {"type": "string", "description": "Bounded task for the selected role. Use actual line breaks for multiline instructions."},
            "provider": {"type": "string", "description": "Optional provider override; takes precedence over legacy params.provider."},
            "model": {"type": "string", "description": "Optional provider model override; defaults to the configured provider model."},
            "thinkingLevel": {"type": "string", "description": "Optional reasoning level; takes precedence over legacy params.thinkingLevel."},
            "systemPrompt": {"type": "string", "description": "Optional role instructions for this child session. Preserve actual line breaks and indentation."},
            "maxSteps": {"type": "integer", "minimum": 1,
                         "description": "Optional model request budget. Omit to run until completion. Reaching an explicit budget pauses the child."},
            "selectedMaterials": {
                "type": "array", "items": {"type": "object"},
                "description": "Select only short excerpts or verified facts needed for this child task. For Skill guidance, "
                "pass the adopted short constraint and its guidanceSource with exact name, optional file, page and version. "
                "The child can read the installed file as needed. Keep whole Skill bodies and catalogs in the parent. "
                "Parent resultRef and archiveId values cannot be read by the child. Include the necessary short fact if it depends on an earlier receipt.",
            },
            "prompt": {"type": "string", "description": "Alias for task. Use actual line breaks for multiline instructions."},
            "displayName": {"type": "string"},
            "display_name": {"type": "string"},
            "parentSessionId": {"type": "string"},
            "parent_session_id": {"type": "string"},
            "projectPath": {"type": "string", "description": "Exact absolute filesystem path of the project bound to this task."},
            "projectRoot": {"type": "string", "description": "Alias for projectPath. Supply the same absolute filesystem path."},
            "project_path": {"type": "string", "description": "Alias for projectPath. Supply the same absolute filesystem path."},
            "params": {
                "type": "object",
                "additionalProperties": True,
                "properties": {
                    "packagePath": {"type": "string", "description": "Required by outfit_package_inspection and outfit_import_plan_review."},
                    "package_path": {"type": "string", "description": "Existing alias accepted by outfit_package_inspection."},
                    "maxEntries": {"type": "integer", "minimum": 1, "maximum": 50000},
                    "toolName": {"type": "string", "description": "Required by skill_delegate; exact allowlisted tool or Skill name."},
                    "tool_name": {"type": "string", "description": "Existing alias of toolName."},
                    "skillParams": {"type": "object", "additionalProperties": True},
                    "skill_params": {"type": "object", "additionalProperties": True},
                    "skillArguments": {"type": "string"},
                    "skill_arguments": {"type": "string"},
                },
            },
        },
    }
