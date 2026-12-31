"""Local Skill package distribution, signing, projection and export."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path, PurePosixPath
from typing import Any

import vrcforge_runtime_paths as runtime_paths
from agent_skill_registry import AgentSkillRegistryService, USER_SKILL_MANIFEST_MAX_BYTES
from backend.common.values import ensure_string_list
from backend.skills.catalog import (
    PROJECTED_SKILL_STATE_MAX_BYTES,
    PROJECTED_SKILL_STATE_NAME,
    PROJECTED_SKILL_STATE_SCHEMA,
    normalize_skill_id,
    parse_skill_markdown,
)
from backend.skills.package_projection import SkillPackageProjectionPorts, SkillPackageProjectionService
from backend.skills.projection_conflict import preserve_conflict_base_version
from backend.tools.contracts import AgentGatewayError
from path_to_skill import DEFAULT_MIN_VRCFORGE_VERSION
from path_to_skill_controller import PathToSkillPreviewService, PathToSkillWritePorts, PathToSkillWriteService
from skill_package_controller import SkillPackageController, SkillPackageControllerPorts
from skill_package_governance import SkillPackageGovernancePorts, SkillPackageGovernanceService
from skill_packages import SkillPackageError, SkillPackageService, _load_json_bytes
from skill_signing_key_migration import SkillSigningKeyMigrationService


class SkillPackages:
    def __init__(
        self,
        skills: AgentSkillRegistryService,
        app_version: Callable[[], str],
        write_lock: AbstractContextManager[object],
        local_state_write_guard: Callable[[], AbstractContextManager[object]],
    ) -> None:
        self._skills = skills
        self._app_version = app_version
        self._write_lock = write_lock
        self._local_state_write_guard = local_state_write_guard

        # Binding callbacks must not replay a pending restore during host construction.
        service = SkillPackageService(skills.skill_package_store_dir(), vrcforge_version=app_version())
        self.path_preview = PathToSkillPreviewService()
        self.path_write = PathToSkillWriteService(
            PathToSkillWritePorts(
                path_lexists=os.path.lexists,
                make_temp_root=lambda mkdtemp=tempfile.mkdtemp: Path(mkdtemp(prefix="vrcforge-path-to-skill-")),
                write_source=lambda captured, output_dir: captured.write_to(output_dir),
                ensure_parent=lambda path: path.mkdir(parents=True, exist_ok=True),
                export_dev=lambda source_dir, package_output, export_dev=service.export_dev: (
                    export_dev(source_dir, package_output, overwrite=False).as_dict()
                ),
            )
        )
        self.projection = SkillPackageProjectionService(
            SkillPackageProjectionPorts(
                user_skills_dir=lambda skills=skills: skills.user_skills_dir,
                user_skill_lock=skills.write_lock,
                find_user_skill=lambda name, skills=skills: skills.find_user_skill(name),
                validate_projection_name=skills.validate_projection_name,
                make_conflict_error=lambda message: AgentGatewayError(message, status_code=409),
                parse_skill=parse_skill_markdown,
                parse_error_types=(AgentGatewayError,),
                installed_package_candidates=service.projection_candidates,
                state_name=PROJECTED_SKILL_STATE_NAME,
                state_schema=PROJECTED_SKILL_STATE_SCHEMA,
                state_max_bytes=PROJECTED_SKILL_STATE_MAX_BYTES,
            )
        )
        self.controller = SkillPackageController(
            SkillPackageControllerPorts(
                make_service=self.skill_package_service,
                write_lock=write_lock,
                project_installed_skill=lambda installed_path, manifest, enabled, projection=self.projection: (
                    projection.project_installed(installed_path, manifest, enabled=enabled)
                ),
                set_projected_skill_enabled=lambda manifest, enabled, projection=self.projection: (
                    projection.set_enabled_batch([manifest], enabled)[0]
                ),
                delete_projected_skill=self.projection.delete_transaction,
                make_bad_request=lambda message, error_type=AgentGatewayError: error_type(message, status_code=400),
                preserve_modified_projection_base_version=lambda name, package_id, fallback: (
                    preserve_conflict_base_version(self.projection, name, package_id, fallback)
                ),
                project_personal_fusion_skill=lambda installed_path, manifest, enabled, digest: (
                    self.projection.project_installed(
                        installed_path, manifest, enabled=enabled,
                        replace_modified_personal=True,
                        expected_projection_digest=digest,
                    )
                ),
            )
        )
        self.governance = SkillPackageGovernanceService(
            SkillPackageGovernancePorts(
                make_service=self.skill_package_service,
                write_lock=write_lock,
                disable_projected_skills=lambda manifests, projection=self.projection: (
                    projection.set_enabled_batch(manifests, False)
                ),
            )
        )

    def skill_package_store_dir(self) -> Path:
        return self._skills.user_skills_dir.parent / "skill-packages"

    def skill_package_service(self) -> SkillPackageService:
        return SkillPackageService(self.skill_package_store_dir(), vrcforge_version=self._app_version())

    def signing_service(self) -> SkillSigningKeyMigrationService:
        return SkillSigningKeyMigrationService(self.skill_package_service(), runtime_paths.DATA_DIR / "signing")

    @contextmanager
    def write_guard(self) -> Iterator[None]:
        with self._local_state_write_guard(), self._write_lock, self._skills.write_lock:
            yield

    def list_skill_packages_sync(self, _params: dict[str, Any] | None = None) -> dict[str, Any]:
        service = self.skill_package_service()
        registry = service.load_registry()
        return {
            "ok": True,
            "store": str(service.skill_store),
            "registry": registry,
            "governance": registry.get("governance", {}),
            "audit": registry.get("audit", []),
            "installed": service.list_installed(),
        }

    def preflight_skill_package_sync(self, params: dict[str, Any]) -> dict[str, Any]:
        service = self.skill_package_service()
        preview = service.preflight_import(
            str(params.get("packagePath") or params.get("package_path") or ""),
            allow_downgrade=bool(params.get("allowDowngrade") or params.get("allow_downgrade") or False),
            dev_mode=bool(params.get("devMode") or params.get("dev_mode") or False),
        )
        return {"ok": True, "preview": preview.as_dict()}

    def compare_skill_versions_sync(self, params: dict[str, Any]) -> dict[str, Any]:
        from backend.skills.evolution import compare_skill_versions

        with self._write_lock, self._skills.write_lock:
            comparison, _, _ = compare_skill_versions(
                self._skills,
                self.skill_package_service(),
                params,
                user_skill_manifest_max_bytes=USER_SKILL_MANIFEST_MAX_BYTES,
            )
            return comparison

    def save_personal_fusion_sync(self, params: dict[str, Any]) -> dict[str, Any]:
        from backend.skills.evolution import save_personal_fusion

        with self.write_guard():
            return save_personal_fusion(
                self._skills,
                self.skill_package_service(),
                self.controller,
                self.projection,
                params,
                user_skill_manifest_max_bytes=USER_SKILL_MANIFEST_MAX_BYTES,
            )

    def rollback_personal_skill_version_sync(self, params: dict[str, Any]) -> dict[str, Any]:
        from backend.skills.evolution import rollback_personal_skill_version

        with self.write_guard():
            return rollback_personal_skill_version(
                self._skills,
                self.skill_package_service(),
                self.controller,
                self.projection,
                params,
            )

    def _exportable_user_skill(self, skill_name: str) -> tuple[dict[str, Any], Path]:
        skill = self._skills.find_user_skill(skill_name)
        if not skill:
            raise AgentGatewayError(
                f"User skill was not found: {skill_name}",
                status_code=404,
                cause_code="vsk_user_skill_not_found",
                failure_layer="pre_route",
                failure_phase="user_skill_lookup",
                operation_kind="write",
                tool="vrcforge_export_skill_package",
                tool_routing_started=False,
                mutation_started=False,
                committed=False,
                commit_state="not_started",
            )
        if skill.get("loadError"):
            raise AgentGatewayError(
                f"User skill is invalid and cannot be exported: {skill_name}",
                status_code=400,
            )
        storage_path = self._skills.validated_user_skill_source(skill)
        parsed = parse_skill_markdown(
            storage_path,
            max_bytes=USER_SKILL_MANIFEST_MAX_BYTES,
        )
        if normalize_skill_id(str(parsed.get("name") or "")) != normalize_skill_id(
            str(skill.get("name") or "")
        ):
            raise AgentGatewayError(
                f"User skill manifest identity does not match its export name: {skill_name}",
                status_code=400,
            )
        return skill, storage_path

    def _read_user_skill_export_file(
        self,
        service: SkillPackageService,
        root: Path,
        relative: str,
        *,
        label: str,
    ) -> tuple[Path, PurePosixPath, bytes]:
        resolved, relative_path = self.projection.resolve_source(
            root,
            relative,
            label=label,
        )
        normalized = relative_path.as_posix()
        exclusion = service._source_file_exclusion_reason(resolved, normalized)  # noqa: SLF001 - selected export files use package policy.
        if exclusion:
            raise SkillPackageError(f"{label} is not exportable ({exclusion}): {normalized}.")
        metadata = resolved.stat(follow_symlinks=False)
        if metadata.st_size > service.max_file_size:
            raise SkillPackageError(f"{label} exceeds the package file-size limit: {normalized}.")
        with resolved.open("rb") as stream:
            data = stream.read(service.max_file_size + 1)
        if len(data) > service.max_file_size:
            raise SkillPackageError(f"{label} exceeds the package file-size limit: {normalized}.")
        if service._contains_sensitive_content(data):  # noqa: SLF001 - selected export files use package policy.
            raise SkillPackageError(f"{label} contains secret or binary material: {normalized}.")
        return resolved, relative_path, data

    def _copy_manifest_user_skill_export_source(
        self,
        skill_file: Path,
        source: Path,
        service: SkillPackageService,
        *,
        source_root: Path | None = None,
    ) -> bool:
        root = source_root if source_root is not None else skill_file.parent
        manifest_path = root / "manifest.json"
        if not os.path.lexists(manifest_path):
            return False

        _manifest_resolved, _manifest_relative, manifest_bytes = self._read_user_skill_export_file(
            service,
            root,
            "manifest.json",
            label="user skill manifest",
        )
        manifest_value = _load_json_bytes(manifest_bytes, "manifest.json")
        manifest = service.validate_manifest(manifest_value, package_root=root)
        entrypoints = manifest["entrypoints"]
        skill_relative = entrypoints.get("skill")
        if not skill_relative:
            raise SkillPackageError("User skill manifest must declare the loaded SKILL.md as its skill entrypoint.")

        loaded_relative = skill_file.relative_to(root).as_posix()
        loaded_resolved, _loaded_path = self.projection.resolve_source(
            root,
            loaded_relative,
            label="loaded user SKILL.md",
        )
        manifest_skill_resolved, _manifest_skill_path = self.projection.resolve_source(
            root,
            skill_relative,
            label="skill entrypoint",
        )
        if not os.path.samefile(loaded_resolved, manifest_skill_resolved):
            raise SkillPackageError("User skill manifest skill entrypoint does not resolve to the loaded SKILL.md.")
        try:
            loaded_skill = parse_skill_markdown(
                loaded_resolved,
                max_bytes=USER_SKILL_MANIFEST_MAX_BYTES,
            )
        except Exception as exc:  # noqa: BLE001 - export must fail before staging invalid identity.
            raise SkillPackageError("The selected SKILL.md cannot be parsed for export.") from exc
        manifest_skill_name = normalize_skill_id(
            str(
                manifest.get("skill_name")
                or manifest.get("skillName")
                or manifest.get("id")
                or ""
            )
        )
        loaded_skill_name = normalize_skill_id(str(loaded_skill.get("name") or ""))
        if not loaded_skill_name or loaded_skill_name != manifest_skill_name:
            raise SkillPackageError(
                "User skill manifest projected name does not match its loaded SKILL.md."
            )

        selected: dict[str, bytes] = {"manifest.json": manifest_bytes}
        entrypoint_paths: dict[str, str] = {}
        collision_keys = {"manifest.json"}
        for name, relative in entrypoints.items():
            resolved, relative_path, data = self._read_user_skill_export_file(
                service,
                root,
                relative,
                label=f"user skill entrypoint {name}",
            )
            normalized = relative_path.as_posix()
            collision_key = normalized.casefold()
            if collision_key in collision_keys:
                raise SkillPackageError(f"User skill manifest contains a colliding entrypoint path: {normalized}.")
            collision_keys.add(collision_key)
            entrypoint_paths[name] = normalized
            selected[normalized] = data
            if name == "skill" and not os.path.samefile(resolved, loaded_resolved):
                raise SkillPackageError("User skill manifest skill entrypoint does not resolve to the loaded SKILL.md.")

        non_skill_entrypoints = {
            relative for name, relative in entrypoint_paths.items() if name != "skill"
        }
        service._validate_payload_limits(selected)  # noqa: SLF001 - selected export payload uses package limits.
        for relative, data in selected.items():
            destination = source.joinpath(*PurePosixPath(relative).parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
        try:
            staged_skill = parse_skill_markdown(source.joinpath(*PurePosixPath(skill_relative).parts))
        except Exception as exc:  # noqa: BLE001 - the staged bytes must remain a loadable user skill.
            raise SkillPackageError("The selected SKILL.md cannot be parsed for export.") from exc
        raw_support_files = staged_skill.get("supportFiles")
        if isinstance(raw_support_files, list):
            declared_support = raw_support_files
        elif raw_support_files:
            declared_support = [raw_support_files]
        else:
            declared_support = []
        support_collision_keys: set[str] = set()
        for raw_relative in declared_support:
            relative = str(raw_relative or "").strip()
            _resolved, relative_path = self.projection.resolve_source(
                root,
                relative,
                label="SKILL.md support file",
            )
            normalized = relative_path.as_posix()
            collision_key = normalized.casefold()
            if collision_key in support_collision_keys:
                raise SkillPackageError(f"SKILL.md contains a colliding support-file path: {normalized}.")
            support_collision_keys.add(collision_key)
            if normalized not in non_skill_entrypoints:
                raise SkillPackageError(
                    f"Runtime support files must also be declared as non-skill manifest entrypoints: {normalized}"
                )

        return True

    def _copy_installed_user_skill_export_source(
        self,
        skill: dict[str, Any], source: Path, service: SkillPackageService,
    ) -> bool:
        package_id = str(skill.get("packageId") or "").strip()
        if not package_id:
            return False
        candidates = service.projection_candidates(package_id)
        if len(candidates) != 1:
            raise SkillPackageError("The installed Skill package source is missing or invalid; cannot preserve its manifest for export.")
        root, manifest = candidates[0]
        entrypoints = manifest["entrypoints"]
        relative = entrypoints.get("skill")
        if not relative:
            raise SkillPackageError("The installed Skill package has no SKILL.md entrypoint.")
        # Package-managed skills use their installed source as the export authority.
        # The runtime projection is a derived view and is not read back for proof.
        stored_skill = root.joinpath(*PurePosixPath(relative).parts)
        copied = self._copy_manifest_user_skill_export_source(stored_skill, source, service, source_root=root)
        if not copied:
            return False
        payload, _excluded = service._collect_source_files(root)
        for normalized, data in payload.items():
            if normalized == "manifest.json":
                continue
            destination = source.joinpath(*PurePosixPath(normalized).parts)
            if os.path.lexists(destination):
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
        return True

    def export_skill_package_sync(self, params: dict[str, Any]) -> dict[str, Any]:
        skill_name = str(params.get("skillName") or params.get("skill_name") or "").strip()
        output_text = str(params.get("outputPath") or params.get("output_path") or "").strip()
        if not skill_name or not output_text:
            raise AgentGatewayError("skillName and outputPath are required.", status_code=400)
        output_path = Path(output_text)
        service = self.skill_package_service()
        with tempfile.TemporaryDirectory(prefix="vrcforge-skill-export-") as temp_dir:
            source = Path(temp_dir)
            with self._skills.write_lock:
                skill, skill_file = self._exportable_user_skill(skill_name)
                copied = self._copy_installed_user_skill_export_source(skill, source, service)
                if not copied and not self._copy_manifest_user_skill_export_source(skill_file, source, service):
                    shutil.copy2(skill_file, source / "SKILL.md")
                    package_id = f"community.{str(skill.get('name') or skill_name).lower()}"
                    package_id = re.sub(r"[^a-z0-9_.-]+", "-", package_id).strip("-._")
                    manifest = {
                        "id": package_id,
                        "name": str(skill.get("title") or skill.get("name") or skill_name)[:160],
                        "skill_name": str(skill.get("name") or skill_name),
                        "version": "1.0.0",
                        "author": "VRCForge User",
                        "description": str(skill.get("description") or "Exported VRCForge skill.")[:4000],
                        "min_vrcforge_version": DEFAULT_MIN_VRCFORGE_VERSION,
                        "permissions": ["read_project"],
                        "entrypoints": {"skill": "SKILL.md"},
                    }
                    # Creator skills have no package manifest. Preserve their
                    # explicitly declared runtime files in the generated package;
                    # never sweep unrelated files from the user's skill directory.
                    selected = {"SKILL.md": (source / "SKILL.md").read_bytes()}
                    seen = {
                        "skill.md", "manifest.json", "skill.lock.json", "skill.sig",
                        "author.pub", PROJECTED_SKILL_STATE_NAME.casefold(),
                    }
                    for index, relative in enumerate(ensure_string_list(skill.get("supportFiles")), 1):
                        _resolved, relative_path, data = self._read_user_skill_export_file(
                            service, skill_file.parent, relative, label="SKILL.md support file",
                        )
                        normalized = relative_path.as_posix()
                        if normalized.casefold() in seen:
                            raise SkillPackageError(f"SKILL.md contains a colliding support-file path: {normalized}.")
                        seen.add(normalized.casefold())
                        selected[normalized] = data
                        manifest["entrypoints"][f"support_file_{index}"] = normalized
                        service._validate_payload_limits(selected)
                    for relative, data in selected.items():
                        destination = source.joinpath(*PurePosixPath(relative).parts)
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        destination.write_bytes(data)
                    (source / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            if params.get("release"):
                private_key = params.get("privateKeyPem") or params.get("private_key_pem") or params.get("privateKeyPath") or params.get("private_key_path")
                exported = service.export_release(source, output_path, private_key, overwrite=False)
            else:
                exported = service.export_dev(source, output_path, overwrite=False)
        return {
            "ok": True, "exported": exported.as_dict(),
            "schema": "vrcforge.skill_package_export.v1",
            "changed": True, "saved": True, "preview": False, "verified": True,
            "mutationStarted": True, "mutationApplied": True,
            "committed": True, "commitState": "committed",
            "readback": {"scope": "validated_skill_archive", **exported.as_dict()},
        }

    def prepare_skill_package_export_write_request(
        self,
        params: dict[str, Any],
        _preview: Any,
    ) -> tuple[dict[str, Any], None]:
        """Validate the agent-facing VSK export boundary before any mutation."""

        arguments = dict(params or {})
        if arguments.get("privateKeyPem") or arguments.get("private_key_pem"):
            raise AgentGatewayError(
                "Inline private-key material is not accepted for Skill package export; use privateKeyPath with a local key file.",
                status_code=400,
                cause_code="vsk_inline_private_key_rejected",
                failure_layer="gateway",
                failure_phase="request_validation",
                operation_kind="write",
                tool="vrcforge_export_skill_package",
                tool_routing_started=False,
                mutation_started=False,
                committed=False,
                commit_state="not_started",
            )

        output_text = str(arguments.get("outputPath") or arguments.get("output_path") or "").strip()
        if not output_text:
            raise AgentGatewayError(
                "outputPath is required for Skill package export.",
                status_code=400,
                cause_code="vsk_output_path_required",
                failure_layer="gateway",
                failure_phase="request_validation",
                operation_kind="write",
                tool="vrcforge_export_skill_package",
                tool_routing_started=False,
                mutation_started=False,
                committed=False,
                commit_state="not_started",
            )
        output_path = Path(output_text).expanduser()
        if os.path.lexists(output_path):
            raise AgentGatewayError(
                f"Skill package output already exists and overwrite is not allowed: {output_path}",
                status_code=409,
                cause_code="vsk_output_exists",
                failure_layer="gateway",
                failure_phase="request_validation",
                operation_kind="write",
                tool="vrcforge_export_skill_package",
                tool_routing_started=False,
                mutation_started=False,
                committed=False,
                commit_state="not_started",
                details={"outputPath": str(output_path)},
            )

        if bool(arguments.get("release")):
            key_text = str(arguments.get("privateKeyPath") or arguments.get("private_key_path") or "").strip()
            if not key_text:
                raise AgentGatewayError(
                    "Release Skill package export requires privateKeyPath pointing to a local Ed25519 key file.",
                    status_code=400,
                    cause_code="vsk_private_key_path_required",
                    failure_layer="gateway",
                    failure_phase="request_validation",
                    operation_kind="write",
                    tool="vrcforge_export_skill_package",
                    tool_routing_started=False,
                    mutation_started=False,
                    committed=False,
                    commit_state="not_started",
                )
            key_path = Path(key_text).expanduser()
            if not key_path.is_file():
                raise AgentGatewayError(
                    f"Release Skill package privateKeyPath is not a local file: {key_path}",
                    status_code=400,
                    cause_code="vsk_private_key_path_invalid",
                    failure_layer="gateway",
                    failure_phase="request_validation",
                    operation_kind="write",
                    tool="vrcforge_export_skill_package",
                    tool_routing_started=False,
                    mutation_started=False,
                    committed=False,
                    commit_state="not_started",
                    details={"privateKeyPath": str(key_path)},
                )
            arguments["privateKeyPath"] = str(key_path.resolve())
        skill_name = str(arguments.get("skillName") or arguments.get("skill_name") or "").strip()
        if not skill_name:
            raise AgentGatewayError(
                "skillName is required for Skill package export.",
                status_code=400,
                cause_code="vsk_user_skill_name_required",
                failure_layer="pre_route",
                failure_phase="request_validation",
                operation_kind="write",
                tool="vrcforge_export_skill_package",
                tool_routing_started=False,
                mutation_started=False,
                committed=False,
                commit_state="not_started",
            )
        with self._skills.write_lock:
            self._exportable_user_skill(skill_name)
        arguments["skillName"] = skill_name
        arguments["outputPath"] = str(output_path)
        return arguments, None
