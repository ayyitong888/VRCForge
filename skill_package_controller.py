from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

from backend.skills.package_import import import_skill_package
from skill_packages import ImportPreview, InstallResult, PackageStateResult, UninstallResult


class SkillPackageControllerStorePort(Protocol):
    """Expose only package operations used by import/toggle/uninstall."""

    def load_registry(self) -> dict[str, Any]: ...

    def preflight_import(
        self,
        package_path: str,
        *,
        allow_downgrade: bool = False,
        dev_mode: bool = False,
    ) -> ImportPreview: ...

    def install_transaction(
        self,
        package_path: str,
        *,
        source: str,
        allow_downgrade: bool = False,
        dev_mode: bool = False,
    ) -> AbstractContextManager[InstallResult]: ...

    def set_enabled_transaction(
        self,
        skill_id: str,
        enabled: bool,
    ) -> AbstractContextManager[PackageStateResult]: ...

    def uninstall_transaction(
        self,
        skill_id: str,
    ) -> AbstractContextManager[UninstallResult]: ...


@dataclass(frozen=True, slots=True)
class SkillPackageControllerPorts:
    make_service: Callable[[], SkillPackageControllerStorePort]
    write_lock: AbstractContextManager[object]
    project_installed_skill: Callable[
        [Path, dict[str, Any], bool],
        dict[str, Any] | None,
    ]
    set_projected_skill_enabled: Callable[
        [dict[str, Any], bool],
        dict[str, Any],
    ]
    delete_projected_skill: Callable[
        [dict[str, Any]],
        AbstractContextManager[dict[str, Any]],
    ]
    make_bad_request: Callable[[str], Exception]
    preserve_modified_projection_base_version: Callable[[str, str, str], str]
    project_personal_fusion_skill: Callable[
        [Path, dict[str, Any], bool, str | None], dict[str, Any] | None,
    ]


class SkillPackageController:
    """Own package import/toggle/uninstall orchestration behind fixed ports.

    The app owns the shared lock and projection/store lifecycles. This owner
    creates no process, persistent file handle, network channel, or credential.
    """

    __slots__ = ("_ports",)

    def __init__(self, ports: SkillPackageControllerPorts) -> None:
        self._ports = ports

    def import_package(self, params: dict[str, Any]) -> dict[str, Any]:
        return import_skill_package(self._ports, params)

    def import_personal_fusion_package(
        self, params: dict[str, Any], *, expected_projection_digest: str | None,
    ) -> dict[str, Any]:
        return import_skill_package(
            self._ports, params, personal_fusion=True,
            expected_projection_digest=expected_projection_digest,
        )

    def set_enabled(self, params: dict[str, Any]) -> dict[str, Any]:
        skill_id = str(
            params.get("skillPackageId")
            or params.get("skill_package_id")
            or params.get("id")
            or ""
        ).strip()
        if not skill_id:
            raise self._ports.make_bad_request("skillPackageId is required.")
        enabled = bool(params.get("enabled"))
        service = self._ports.make_service()
        with self._ports.write_lock:
            with service.set_enabled_transaction(skill_id, enabled) as result:
                projected = None
                if (
                    params.get(
                        "syncProjectedSkill",
                        params.get("sync_projected_skill", True),
                    )
                    is not False
                ):
                    projected = self._ports.set_projected_skill_enabled(
                        result.manifest,
                        enabled,
                    )
        return {
            "ok": True,
            "readbackVerified": True,
            "committed": True,
            "commitState": "complete",
            "persistenceState": "persisted",
            "state": result.as_dict(),
            "projectedSkill": projected,
        }

    def uninstall(self, params: dict[str, Any]) -> dict[str, Any]:
        skill_id = str(
            params.get("skillPackageId")
            or params.get("skill_package_id")
            or params.get("id")
            or ""
        ).strip()
        if not skill_id:
            raise self._ports.make_bad_request("skillPackageId is required.")
        service = self._ports.make_service()
        with self._ports.write_lock:
            projected = None
            with service.uninstall_transaction(skill_id) as result:
                if (
                    params.get(
                        "removeProjectedSkill",
                        params.get("remove_projected_skill", True),
                    )
                    is not False
                ):
                    with self._ports.delete_projected_skill(
                        result.manifest
                    ) as projected_result:
                        projected = projected_result
        return {
            "ok": True,
            "readbackVerified": True,
            "committed": True,
            "commitState": "complete",
            "persistenceState": "persisted",
            "uninstalled": result.as_dict(),
            "projectedSkill": projected,
        }
