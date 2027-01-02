from __future__ import annotations

import json
import re
import shutil
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

import agent_command_safety as command_safety
from avatar_composition_workflow_skills import AVATAR_COMPOSITION_RUNTIME_CONTRACT_FIELDS
from backend.common.values import ensure_dict, ensure_list, ensure_string_list, summarize_text
from backend.skills.knowledge_index import build_knowledge_index
from backend.tools.contracts import AgentGatewayError
from skill_frontmatter import parse_frontmatter_block

if TYPE_CHECKING:
    from external_installed_skill_registry import ExternalInstalledSkillRegistryService


RUNTIME_SKILL_SUPPORT_MAX_FILES = 16
RUNTIME_SKILL_SUPPORT_MAX_FILE_BYTES = 64 * 1024
RUNTIME_SKILL_SUPPORT_MAX_TOTAL_BYTES = 256 * 1024
PROJECTED_SKILL_STATE_NAME = ".vrcforge-package-state.json"
PROJECTED_SKILL_STATE_MAX_BYTES = 4 * 1024
LEGACY_PROJECTED_SKILL_STATE_SCHEMA = "vrcforge.projected-skill-state.v1"
PROJECTED_SKILL_STATE_SCHEMA = "vrcforge.projected-skill-state.v2"
SKILL_PERMISSION_MODES = {"read_only", "preview", "approval_required", "advanced_power_mode", "instruction_only"}
SKILL_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,80}$")
SKILL_INVOCATION_RE = re.compile(r"^\s*[/$]([a-zA-Z][a-zA-Z0-9_.-]{1,80})(?:\s+(.*))?\s*$")


def installed_prompt_snapshot(installed: ExternalInstalledSkillRegistryService, name: str, *, include_knowledge: bool):
    registry = installed.installed_snapshot("*" if include_knowledge else name)
    entries = {row["name"]: row for row in installed.knowledge_sources(registry)} if include_knowledge else None
    return registry, entries


def installed_knowledge_index(installed: ExternalInstalledSkillRegistryService, registry=None):
    """Build structured entries from the same validated, enabled installed snapshot."""
    snapshot = registry if registry is not None else installed.installed_snapshot("*")
    sources = installed.knowledge_sources(snapshot)
    skills = {skill.get("name"): skill for skill in snapshot.get("skills", [])}
    for source in sources:
        skill = skills.get(source["name"], {})
        source["entrypointTool"] = skill.get("entrypointTool")
        source["recommendedTools"] = skill.get("recommendedTools") or []
        storage = Path(str(skill.get("storagePath") or ""))
        mtimes = {}
        try:
            mtimes["SKILL.md"] = storage.stat().st_mtime_ns
            for relative in source["contents"]:
                if relative.startswith("references/") and relative.endswith(".md"):
                    mtimes[relative] = storage.parent.joinpath(*relative.split("/")).stat().st_mtime_ns
        except OSError:
            mtimes = {}
        source["_mtimeKey"] = mtimes
    return build_knowledge_index(sources)


def runtime_skill_package_audit_context(
    skill: dict[str, Any], *, user_skills_dir: Path, package_store: Path,
) -> dict[str, Any]:
    """Resolve immutable installed-package identity for a projected skill.

    Projected user skills intentionally remain plain ``SKILL.md`` files, so
    package identity is read from the validated package registry at runtime.
    The projection must still match the package lock before signer identity is
    attached; edited or hand-authored skills therefore keep the legacy audit
    shape instead of being misattributed to a signed package.
    """

    skill_name = normalize_skill_id(str(skill.get("name") or ""))
    storage_value = str(skill.get("storagePath") or "").strip()
    if not skill_name or not storage_value:
        return {}

    from bundled_skill_delivery import bundled_guide_audit_context

    bundled = bundled_guide_audit_context(skill, user_skills_dir, package_store)
    if bundled:
        return bundled
    registry_path = package_store / "registry.json"
    if not registry_path.is_file() or registry_path.is_symlink():
        return {}

    try:
        # Local import keeps the gateway usable in minimal environments that
        # do not expose package management, while the desktop/backend build
        # uses the same validator as import, trust, and revocation flows.
        from skill_packages import SkillPackageService

        storage_path = Path(storage_value)
        storage_resolved = storage_path.resolve(strict=True)
        skills_root = user_skills_dir.resolve(strict=True)
        storage_resolved.relative_to(skills_root)
        if not storage_path.is_file() or storage_path.is_symlink():
            return {}
        service = SkillPackageService(package_store, vrcforge_version="0.0.0")
        return service.runtime_audit_context(
            skill_name,
            storage_resolved,
            ensure_string_list(skill.get("supportFiles")),
            package_id=str(skill.get("packageId") or ""),
            projected_digests=ensure_dict(skill.get("_capturedProjectedDigests")),
        )
    except Exception:  # noqa: BLE001 - enrichment must not break legacy skill execution.
        return {}


def summarize_skill_registry(registry: dict[str, Any]) -> dict[str, Any]:
    skills = [item for item in ensure_list(registry.get("skills")) if isinstance(item, dict)]
    skills.sort(key=lambda item: not (item.get("source") == "user" and item.get("skillType") == "package"))
    return {
        "schema": registry.get("schema"),
        "count": registry.get("count"),
        "availableCount": registry.get("availableCount"),
        "builtinCount": registry.get("builtinCount"),
        "userCount": registry.get("userCount"),
        "skills": [
            {
                "name": skill.get("name"),
                "title": skill.get("title"),
                "description": summarize_text(str(skill.get("description") or ""), 300),
                "source": skill.get("source"),
                "skillType": skill.get("skillType"),
                "category": skill.get("category"),
                "permissionMode": skill.get("permissionMode"),
                "available": skill.get("available"),
                "recommendedTools": skill.get("recommendedTools") or skill.get("allowedTools") or skill.get("tools"),
                "availabilityReasons": skill.get("availabilityReasons"),
                "entrypointTool": skill.get("entrypointTool"),
            }
            for skill in skills[:80]
        ],
        "shownCount": min(len(skills), 80),
        "truncated": len(skills) > 80,
    }


def extract_skill_invocation(message: str) -> tuple[str, str] | None:
    match = SKILL_INVOCATION_RE.match(str(message or ""))
    if not match:
        return None
    skill_name = normalize_skill_id(match.group(1) or "")
    if not skill_name:
        return None
    return skill_name, (match.group(2) or "").strip()


def build_runtime_skill_payload(
    skill: dict[str, Any],
    params: dict[str, Any],
    *,
    support_files: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    arguments = str(params.get("arguments") or params.get("rawArguments") or params.get("skillArguments") or "").strip()
    instructions = str(skill.get("instructions") or "")
    resolved_instructions = resolve_skill_arguments(instructions, arguments)
    payload = {
        "name": skill.get("name"),
        "title": skill.get("title"),
        "source": skill.get("source"),
        "skillType": skill.get("skillType"),
        "category": skill.get("category"),
        "permissionMode": skill.get("permissionMode"),
        "riskLevel": skill.get("riskLevel"),
        "whenToUse": skill.get("whenToUse"),
        "inputs": skill.get("inputs"),
        "outputs": skill.get("outputs"),
        "sideEffects": skill.get("sideEffects"),
        "backupRestore": skill.get("backupRestore"),
        "recommendedTools": skill.get("recommendedTools") or skill.get("allowedTools") or skill.get("tools"),
        "disallowedTools": skill.get("disallowedTools"),
        "entrypointTool": skill.get("entrypointTool"),
        "argumentHint": skill.get("argumentHint"),
        "arguments": arguments,
        "instructions": resolved_instructions,
        **({"instructionsParameterized": True} if resolved_instructions != instructions else {}),
        **({"distribution": skill["distribution"]} if skill.get("distribution") else {}),
        **({"version": version} if (version := skill.get("version") or skill.get("packageVersion")) else {}),
        "supportFiles": [
            {"path": item["path"]}
            if (skill.get("skillType") == "package"
                and (skill.get("source") == "user" or skill.get("distribution") == "bundled")
                and str(item.get("path") or "").startswith("references/"))
            else item for item in (support_files or [])
        ],
        "validation": skill.get("validation"),
        "availabilityReasons": skill.get("availabilityReasons"),
        "tags": skill.get("tags"),
    }
    payload.update(
        {
            field: deepcopy(skill[field])
            for field in AVATAR_COMPOSITION_RUNTIME_CONTRACT_FIELDS
            if field in skill
        }
    )
    return payload


def _path_is_link_like(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        if callable(is_junction) and is_junction():
            return True
        attributes = getattr(path.stat(follow_symlinks=False), "st_file_attributes", 0)
        return bool(attributes & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
    except OSError:
        return True


def _path_has_link_like_parent(path: Path, root: Path) -> bool:
    current = path
    while True:
        if _path_is_link_like(current):
            return True
        if current == root:
            return False
        if root not in current.parents:
            return True
        current = current.parent


def resolve_skill_arguments(instructions: str, arguments: str) -> str:
    text = str(instructions or "")
    if not arguments:
        return text
    text = text.replace("$ARGUMENTS", arguments).replace("{arguments}", arguments)
    parts = command_safety.tokenize_command(arguments)
    for index, value in enumerate(parts, start=1):
        text = text.replace(f"${index}", command_safety.strip_quotes(value))
    return text


_WRITE_INTENT_CN_VERB = re.compile(r"加个|加一个|加上|添加|新建|新增|创建|建个|建一个|挂个|挂一个|放个|增加")
_WRITE_INTENT_EN_VERB = re.compile(r"\b(add|create|new|insert|spawn|make)\b")
_WRITE_INTENT_EN_NOUN = re.compile(r"\b(game ?object|objects?|obj|empty|child)\b")
_WRITE_INTENT_CN_NOUN = ("对象", "物体", "节点")
_OBJECT_NAME_RE = re.compile(
    r"(?:叫做|叫作|叫|名为|命名为|named|name[d]?|called)\s*[\"'“”‘’]?([A-Za-z0-9_\-一-鿿]+)"
)
_SCENE_ROOT_TARGET_RE = re.compile(
    r"(?:活动场景(?:的)?根节点|场景(?:的)?根节点|\b(?:the\s+)?active\s+scene\s+root\b|\b(?:the\s+)?scene\s+root\b)",
    re.IGNORECASE,
)


def detect_avatar_write_intent(message: str) -> dict[str, Any] | None:
    """Detect a 'create/add a scene object on a model' write intent.

    Returns a structured intent dict, or None for read/other intents. Kept narrow
    on purpose: it must NOT hijack read requests ("检查状态"/"list ...") or the
    outfit/wardrobe workflows. The win is that this routes the request into the
    scan→single-model-resolve→supervised-write loop instead of a chat reply.
    """
    text = (message or "").strip()
    if not text:
        return None
    lowered = text.lower()
    has_object_noun = bool(_WRITE_INTENT_EN_NOUN.search(lowered)) or any(
        noun in text for noun in _WRITE_INTENT_CN_NOUN
    )
    has_verb = bool(_WRITE_INTENT_EN_VERB.search(lowered)) or bool(_WRITE_INTENT_CN_VERB.search(text))
    explicit_phrase = bool(re.search(r"new\s*obj(ect)?", lowered))
    if not (explicit_phrase or (has_verb and has_object_noun)):
        return None
    name_match = _OBJECT_NAME_RE.search(text)
    scene_root_target = bool(_SCENE_ROOT_TARGET_RE.search(text))
    return {
        "kind": "add_object",
        "objectName": name_match.group(1) if name_match else "GameObject",
        "target": "",
        "targetMode": "scene_root" if scene_root_target else "",
    }


def extract_avatar_paths(result: Any) -> list[str]:
    """Pull avatar paths out of a (possibly nested) vrcforge_list_avatars result."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(value: Any) -> None:
        path = str(value or "").strip()
        if path and path not in seen:
            seen.add(path)
            found.append(path)

    def _visit(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("avatars", "avatarList") and isinstance(value, list):
                    for item in value:
                        if isinstance(item, dict):
                            _add(
                                item.get("avatarPath")
                                or item.get("avatar_path")
                                or item.get("path")
                                or item.get("name")
                            )
                        elif isinstance(item, str):
                            _add(item)
                elif key in ("avatarPaths", "avatar_paths") and isinstance(value, list):
                    for item in value:
                        if isinstance(item, str):
                            _add(item)
                else:
                    _visit(value)
        elif isinstance(node, list):
            for item in node:
                _visit(item)

    _visit(result)
    return found


def normalize_skill_id(value: str) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"[^a-z0-9_.-]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-._")
    return text


def normalize_skill_permission(value: Any) -> str:
    text = str(value or "instruction_only").strip().lower().replace("-", "_")
    aliases = {
        "read": "read_only",
        "readonly": "read_only",
        "plan": "preview",
        "approve": "approval_required",
        "approval": "approval_required",
        "write": "approval_required",
        "advanced": "advanced_power_mode",
        "roslyn": "advanced_power_mode",
    }
    text = aliases.get(text, text)
    return text if text in SKILL_PERMISSION_MODES else "instruction_only"


def parse_skill_markdown(
    path: Path, *, max_bytes: int | None = None, on_read: Callable[[bytes], None] | None = None,
) -> dict[str, Any]:
    if max_bytes is None:
        text = path.read_text(encoding="utf-8-sig")
    else:
        with path.open("rb") as stream:
            data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise AgentGatewayError(
                f"Skill manifest exceeds the {max_bytes}-byte limit.",
                status_code=400,
            )
        text = data.decode("utf-8-sig")
        if on_read is not None:
            on_read(data)
    metadata: dict[str, Any] = {}
    body = text
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            metadata = parse_frontmatter_block(parts[1])
            body = parts[2].lstrip("\r\n")
    metadata["body"] = body.strip()
    metadata.setdefault("name", path.parent.name)
    return metadata


def render_skill_markdown(skill: dict[str, Any]) -> str:
    metadata_keys = [
        ("name", "name"),
        ("title", "title"),
        ("description", "description"),
        ("category", "category"),
        ("permission-mode", "permissionMode"),
        ("risk-level", "riskLevel"),
        ("when-to-use", "whenToUse"),
        ("inputs", "inputs"),
        ("outputs", "outputs"),
        ("side-effects", "sideEffects"),
        ("backup-restore", "backupRestore"),
        ("tools", "tools"),
        ("allowed-tools", "allowedTools"),
        ("recommended-tools", "recommendedTools"),
        ("disallowed-tools", "disallowedTools"),
        ("entrypoint-tool", "entrypointTool"),
        ("user-invocable", "userInvocable"),
        ("disable-model-invocation", "disableModelInvocation"),
        ("argument-hint", "argumentHint"),
        ("requires-env", "requiresEnv"),
        ("requires-binaries", "requiresBinaries"),
        ("supported-os", "supportedOs"),
        ("support-files", "supportFiles"),
        ("workflow-domain", "workflowDomain"),
        ("required-resources", "requiredResources"),
        ("game-only-acceptance", "gameOnlyAcceptance"),
        ("test-command", "testCommand"),
        ("enabled", "enabled"),
        ("tags", "tags"),
    ]
    lines = ["---"]
    for yaml_key, key in metadata_keys:
        value = skill.get(key)
        if isinstance(value, list):
            lines.append(f"{yaml_key}:")
            for item in value:
                lines.append(f"  - {yaml_scalar(str(item))}")
        elif isinstance(value, bool):
            lines.append(f"{yaml_key}: {'true' if value else 'false'}")
        else:
            lines.append(f"{yaml_key}: {yaml_scalar(str(value or ''))}")
    lines.append("---")
    lines.append("")
    lines.append(str(skill.get("instructions") or "").strip().replace("\r\n", "\n"))
    lines.append("")
    return "\n".join(lines)


def yaml_scalar(value: str) -> str:
    text = value.replace("\r", " ").replace("\n", " ").strip()
    if not text:
        return '""'
    if re.search(r"[:#\[\],]|^\s|\s$", text):
        return json.dumps(text, ensure_ascii=False)
    return text


def remove_tree(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)
