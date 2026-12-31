from __future__ import annotations

from typing import Any

from backend.common.values import ensure_dict, ensure_list, ensure_string_list
from backend.tools.contracts import AgentGatewayError
from backend.skills.catalog import SKILL_ID_RE
from agent_skill_registry import AgentSkillRegistryService
from skill_packages import SkillPackageError, SkillPackageService


class ExternalInstalledSkillRegistryService:
    """Expose the one existing Skill registry through narrow read-only views."""

    __slots__ = ("_registry",)

    def __init__(self, registry: AgentSkillRegistryService) -> None:
        self._registry = registry

    @staticmethod
    def _visible(skill: object, *, include_disabled: bool = False) -> bool:
        return bool(
            isinstance(skill, dict)
            and skill.get("skillType") == "package"
            and (
                skill.get("source") == "user"
                or (skill.get("source") == "builtin" and skill.get("distribution") == "bundled")
            )
            and (
                (skill.get("enabled") and skill.get("available"))
                or (
                    include_disabled
                    and not skill.get("enabled")
                    and ensure_dict(skill.get("validation")).get("status") != "error"
                )
            )
        )

    def list_installed_skills(
        self, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        include_disabled = ensure_dict(params).get("includeDisabled") is True
        registry = self._registry.build_skill_registry()
        package_metadata = self._installed_package_metadata()
        skills = [
            {
                "name": str(skill.get("name") or ""),
                "title": str(skill.get("title") or ""),
                "description": str(skill.get("description") or ""),
                "source": str(skill.get("source") or ""),
                "version": skill.get("version") or skill.get("packageVersion")
                           or package_metadata.get(skill.get("packageId"), {}).get("version"),
                **({"distribution": str(skill["distribution"])} if skill.get("distribution") else {}),
                "enabled": bool(skill.get("enabled")),
                "nativePrompt": {
                    "method": "prompts/get",
                    "name": str(skill.get("name") or ""),
                },
                **self._execution_metadata(skill, package_metadata, include_sequence=False),
                **(
                    {"packageId": str(skill["packageId"])}
                    if str(skill.get("packageId") or "").strip()
                    else {}
                ),
            }
            for skill in ensure_list(registry.get("skills"))
            if self._visible(skill, include_disabled=include_disabled)
        ]
        return {
            "ok": True,
            "schema": "vrcforge.installed_skills.v1",
            "count": len(skills),
            "skills": skills,
        }

    def _installed_package_metadata(self) -> dict[str, dict[str, Any]]:
        package_store = self._registry.user_skills_dir.parent / "skill-packages"
        if not (package_store / "registry.json").is_file():
            return {}
        try:
            registry = SkillPackageService(
                package_store, vrcforge_version="0.0.0"
            ).load_registry()
        except (OSError, ValueError, SkillPackageError) as exc:
            raise AgentGatewayError(
                "Installed Skill package execution metadata is unavailable.",
                status_code=409,
            ) from exc
        return {
            str(package_id): dict(entry)
            for package_id, entry in ensure_dict(registry.get("skills")).items()
            if isinstance(entry, dict)
        }

    def installed_snapshot(self, name: str) -> dict[str, Any]:
        """Keep the files already opened by registry validation with their installed version."""
        with self._registry.write_lock:
            registry = self._registry.build_skill_registry(support_for=name)
            packages = None
            for skill in registry["skills"]:
                if name not in ("*", skill["name"]) or not self._visible(skill):
                    continue
                if skill.get("packageId") and not (skill.get("version") or skill.get("packageVersion")):
                    if packages is None:
                        packages = self._installed_package_metadata()
                    skill["packageVersion"] = packages.get(skill["packageId"], {}).get("version")
            return registry

    def main_instructions(self, identities: set[tuple[str, str | None]]) -> dict[tuple[str, str | None], str]:
        """Resolve only previously read versions, without opening unrelated package archives."""
        with self._registry.write_lock:
            versions = self._registry.enabled_skill_versions({name for name, _ in identities})
            current = dict(versions.items() & identities)
            return {(s["name"], current[s["name"]]): s["instructions"] for s in self._registry.build_skill_registry()["skills"]
                    if s["name"] in current and self._visible(s) and not s.get("disableModelInvocation")}

    def knowledge_sources(self, registry=None) -> list[dict[str, Any]]:
        skills = (registry if registry is not None else self.installed_snapshot("*"))["skills"]
        return [
            {"name": skill["name"], "file": "SKILL.md", "title": skill.get("title"),
             "scope": skill.get("description") or skill.get("whenToUse") or "",
             "version": skill.get("version") or skill.get("packageVersion"),
             "supportFiles": skill.get("supportFiles") or [],
             "recommendedTools": skill.get("recommendedTools") or skill.get("allowedTools") or [],
             "contents": {"SKILL.md": skill["instructions"],
                          **{row["path"]: row["content"] for row in skill["_supportContents"]}}}
            for skill in skills if self._visible(skill) and not skill.get("disableModelInvocation")
        ]

    @staticmethod
    def _execution_metadata(
        skill: dict[str, Any],
        packages: dict[str, dict[str, Any]],
        *,
        include_sequence: bool,
    ) -> dict[str, Any]:
        if skill.get("source") == "builtin" and skill.get("distribution") == "bundled":
            execution = str(skill.get("execution") or skill.get("executionMode") or "agentic")
            return {"execution": execution, "executionMode": execution}
        package = packages.get(str(skill.get("packageId") or ""), {})
        execution = str(package.get("execution") or package.get("executionMode") or "agentic")
        result: dict[str, Any] = {"execution": execution, "executionMode": execution}
        if execution == "deterministic":
            result["workflowDigest"] = str(package.get("workflowDigest") or "")
            result["runtimeEnforced"] = True
            if include_sequence:
                result["workflowSteps"] = ensure_list(package.get("workflowSteps"))
        return result

    def read_installed_skill(
        self, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        arguments = ensure_dict(params)
        name = str(arguments.get("name") or "").strip()
        if not SKILL_ID_RE.fullmatch(name):
            raise AgentGatewayError(
                "An exact valid installed Skill name is required.", status_code=400
            )

        with self._registry.write_lock:
            registry = self._registry.build_skill_registry(support_for=name)
            skill = next(
                (
                    item
                    for item in ensure_list(registry.get("skills"))
                    if self._visible(item) and item.get("name") == name
                ),
                None,
            )
            if skill is None:
                raise AgentGatewayError(
                    f"Installed Skill is unavailable or disabled: {name}",
                    status_code=404,
                )

            support_files = ensure_string_list(skill.get("supportFiles"))
            requested_file = str(arguments.get("file") or "").strip()
            package_id = str(skill.get("packageId") or "")
            version = skill.get("version") or skill.get("packageVersion")
            package_metadata = (self._installed_package_metadata() if package_id and
                                (not version or (not requested_file and skill.get("source") != "builtin")) else {})
            version = version or package_metadata.get(package_id, {}).get("version")
            if requested_file:
                if requested_file not in support_files:
                    raise AgentGatewayError(
                        "Only an exact support file declared by this Skill can be read.",
                        status_code=400,
                    )
                loaded = next((row for row in skill["_supportContents"] if row["path"] == requested_file), None)
                if loaded is None:
                    raise AgentGatewayError(
                        "The requested Skill support file is unavailable.",
                        status_code=404,
                    )

                return {
                    "ok": True,
                    "schema": "vrcforge.installed_skill_file.v1",
                    "name": name,
                    "file": requested_file,
                    "version": version,
                    "content": loaded["content"],
                }

            return {
                "ok": True,
                "schema": "vrcforge.installed_skill.v1",
                "name": name,
                "version": version,
                "title": str(skill.get("title") or ""),
                "description": str(skill.get("description") or ""),
                "source": str(skill.get("source") or ""),
                **({"distribution": str(skill["distribution"])} if skill.get("distribution") else {}),
                "instructions": str(skill.get("instructions") or ""),
                "recommendedTools": ensure_string_list(skill.get("recommendedTools") or skill.get("allowedTools")),
                "permissionMode": str(skill.get("permissionMode") or "instruction_only"),
                **({"disallowedTools": ensure_string_list(skill["disallowedTools"])} if skill.get("disallowedTools") else {}),
                "supportFiles": support_files,
                "nativePrompt": {"method": "prompts/get", "name": name},
                **self._execution_metadata(
                    skill, package_metadata, include_sequence=True
                ),
            }

    def create_installed_skill(
        self, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Install one new user-authored Skill through the existing atomic registry."""

        arguments = ensure_dict(params)
        name = str(arguments.get("name") or "").strip()
        if not SKILL_ID_RE.fullmatch(name):
            raise AgentGatewayError(
                "An exact valid installed Skill name is required.", status_code=400
            )
        description = str(arguments.get("description") or "").strip()
        instructions = str(arguments.get("instructions") or "").strip()
        if not description or not instructions:
            raise AgentGatewayError(
                "Both description and instructions are required to create a Skill.",
                status_code=400,
            )

        permission = str(arguments.get("permissionMode") or "instruction_only").strip()
        permission_modes = ("instruction_only", "read_only", "preview", "approval_required")
        if permission not in permission_modes:
            raise AgentGatewayError(
                "permissionMode is unsupported. Choose one of: " + ", ".join(permission_modes)
                + ". Use read_only for inspection, preview for plans, and approval_required for supervised writes.",
                status_code=400,
            )

        payload = {
            "name": name,
            "title": str(arguments.get("title") or name).strip(),
            "description": description,
            "instructions": instructions,
            "permissionMode": permission,
            "riskLevel": str(arguments.get("riskLevel") or "low").strip(),
            "recommendedTools": ensure_string_list(arguments.get("recommendedTools") or arguments.get("allowedTools")),
            "entrypointTool": str(arguments.get("entrypointTool") or "").strip(),
            "whenToUse": str(arguments.get("whenToUse") or "").strip(),
            "tags": ensure_string_list(arguments.get("tags")),
            "enabled": True,
        }
        result = self._registry.create_user_skill(payload)
        skill = ensure_dict(result.get("skill"))
        observed = next((item for item in ensure_list(result.get("skills")) if isinstance(item, dict) and item.get("source") == "user" and item.get("name") == name), {})
        verified = bool(observed.get("storagePath") and not observed.get("loadError") and observed.get("instructions") == skill.get("instructions"))
        return {
            "ok": True,
            "schema": "vrcforge.installed_skill_created.v1",
            "changed": True, "saved": True, "preview": False,
            "mutationStarted": True, "mutationApplied": True,
            "committed": True, "commitState": "committed", "verified": verified,
            "readback": {"name": observed.get("name"), "enabled": observed.get("enabled"), "scope": "installed_skill_manifest"},
            "installed": True,
            "installedSkill": {
                "name": str(skill.get("name") or ""),
                "title": str(skill.get("title") or ""),
                "description": str(skill.get("description") or ""),
                "recommendedTools": ensure_string_list(skill.get("recommendedTools") or skill.get("allowedTools")),
                "enabled": bool(skill.get("enabled")),
            },
        }
