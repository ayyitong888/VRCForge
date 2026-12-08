"""HTTP endpoints for skills, package management and supervised Unity tool installation."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from typing import Any, Iterator

from fastapi import APIRouter, HTTPException

from agent_skill_registry import AgentSkillRegistryService
from backend.skills.packages import SkillPackages
from backend.tools.contracts import AgentGatewayError
from backend.transport.errors import runtime_http_error
from dashboard_api_models import (
    OfficialSkillSigningKeyExportRequest,
    OfficialSkillSigningKeyImportRequest,
    PathToSkillCaptureRequest,
    SkillPackageBlockRequest,
    SkillPackageExportRequest,
    SkillPackagePathRequest,
    SkillPackageSafeModeRequest,
    SkillPackageSignerRequest,
    SkillPackageStateRequest,
    SkillPackageUninstallRequest,
)
from path_to_skill import PathToSkillError
from path_to_skill_controller import PathToSkillControllerError
from skill_packages import SkillPackageError


def skill_package_error_response(exc: Exception) -> HTTPException:
    if isinstance(exc, AgentGatewayError):
        status = exc.status_code
    else:
        status = 400 if isinstance(exc, SkillPackageError) else 500
    return runtime_http_error("skill_request_failed", status, exc)


@contextmanager
def _package_errors() -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        raise skill_package_error_response(exc) from exc


@contextmanager
def _path_to_skill_errors() -> Iterator[None]:
    try:
        yield
    except PathToSkillControllerError as exc:
        raise runtime_http_error("skill_request_failed", exc.status_code, exc) from exc
    except PathToSkillError as exc:
        raise runtime_http_error("skill_request_failed", 400, exc) from exc
    except Exception as exc:
        raise skill_package_error_response(exc) from exc


def build_catalog_router(registry: AgentSkillRegistryService) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/skills")
    def app_agent_skills() -> dict[str, Any]:
        return registry.build_skill_registry()

    @router.get("/api/app/skills/check")
    def app_agent_skills_check() -> dict[str, Any]:
        return registry.check_skill_registry()

    @router.post("/api/app/skills")
    def app_create_agent_skill(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return registry.create_user_skill(payload)
        except AgentGatewayError as exc:
            raise runtime_http_error("skill_request_failed", exc.status_code, exc) from exc

    @router.put("/api/app/skills/{skill_id}")
    def app_update_agent_skill(skill_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return registry.update_user_skill(skill_id, payload)
        except AgentGatewayError as exc:
            raise runtime_http_error("skill_request_failed", exc.status_code, exc) from exc

    @router.delete("/api/app/skills/{skill_id}")
    def app_delete_agent_skill(skill_id: str) -> dict[str, Any]:
        try:
            return registry.delete_user_skill(skill_id)
        except AgentGatewayError as exc:
            raise runtime_http_error("skill_request_failed", exc.status_code, exc) from exc

    return router


def build_package_list_router(packages: SkillPackages) -> APIRouter:
    # The Unity installation approval route is registered immediately after this read.
    router = APIRouter()

    @router.get("/api/app/skill-packages")
    def app_list_skill_packages() -> dict[str, Any]:
        with _package_errors():
            return packages.list_skill_packages_sync({})

    return router


def build_package_router(packages: SkillPackages, *, request_write: Callable[..., dict[str, Any]]) -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/skill-packages/{skill_package_id}/unity-tools/install")
    def app_install_unity_user_tools(skill_package_id: str, request: dict[str, Any]) -> dict[str, Any]:
        payload = dict(request or {})
        payload["packageId"] = skill_package_id
        return request_write(
            "vrcforge_install_user_unity_tools",
            payload,
            reason="Install or update the declared Unity user tool in one exact project.",
        )

    @router.post("/api/app/skill-packages/preflight")
    def app_preflight_skill_package(request: SkillPackagePathRequest) -> dict[str, Any]:
        with _package_errors():
            return packages.preflight_skill_package_sync(request.model_dump(by_alias=True))

    @router.get("/api/app/skill-packages/official-key")
    def app_official_skill_signing_key_status() -> dict[str, Any]:
        with _package_errors():
            return packages.signing_service().status()

    @router.post("/api/app/skill-packages/official-key/export")
    def app_export_official_skill_signing_key(request: OfficialSkillSigningKeyExportRequest) -> dict[str, Any]:
        with _package_errors(), packages.write_guard():
            return packages.signing_service().export_backup(request.output_path, request.passphrase.get_secret_value())

    @router.post("/api/app/skill-packages/official-key/import")
    def app_import_official_skill_signing_key(request: OfficialSkillSigningKeyImportRequest) -> dict[str, Any]:
        with _package_errors(), packages.write_guard():
            return packages.signing_service().import_backup(
                request.backup_path, request.passphrase.get_secret_value(), replace=request.replace,
            )

    @router.post("/api/app/skill-packages/import")
    def app_import_skill_package(request: SkillPackagePathRequest) -> dict[str, Any]:
        with _package_errors(), packages.write_guard():
            return packages.controller.import_package(request.model_dump(by_alias=True))

    @router.post("/api/app/skill-packages/safe-mode")
    def app_set_skill_package_safe_mode(request: SkillPackageSafeModeRequest) -> dict[str, Any]:
        with _package_errors(), packages.write_guard():
            return packages.governance.set_safe_mode(request.model_dump(by_alias=True))

    @router.post("/api/app/skill-packages/trust-signer")
    def app_trust_skill_package_signer(request: SkillPackageSignerRequest) -> dict[str, Any]:
        with _package_errors(), packages.write_guard():
            return packages.governance.trust_signer(request.model_dump(by_alias=True))

    @router.post("/api/app/skill-packages/revoke-signer")
    def app_revoke_skill_package_signer(request: SkillPackageSignerRequest) -> dict[str, Any]:
        with _package_errors(), packages.write_guard():
            return packages.governance.revoke_signer(request.model_dump(by_alias=True))

    @router.post("/api/app/skill-packages/block-package")
    def app_block_skill_package(request: SkillPackageBlockRequest) -> dict[str, Any]:
        with _package_errors(), packages.write_guard():
            return packages.governance.block_package(request.model_dump(by_alias=True))

    @router.post("/api/app/skill-packages/export")
    def app_export_skill_package(request: SkillPackageExportRequest) -> dict[str, Any]:
        with _package_errors():
            return packages.export_skill_package_sync(request.model_dump(by_alias=True))

    @router.post("/api/app/path-to-skill/preview")
    def app_preview_path_to_skill(request: PathToSkillCaptureRequest) -> dict[str, Any]:
        with _path_to_skill_errors():
            return packages.path_preview.preview(request.model_dump(by_alias=True))

    @router.post("/api/app/path-to-skill/write")
    def app_write_path_to_skill(request: PathToSkillCaptureRequest) -> dict[str, Any]:
        with _path_to_skill_errors():
            return packages.path_write.write(request.model_dump(by_alias=True))

    @router.put("/api/app/skill-packages/{skill_package_id}")
    def app_set_skill_package_enabled(skill_package_id: str, request: SkillPackageStateRequest) -> dict[str, Any]:
        with _package_errors(), packages.write_guard():
            return packages.controller.set_enabled(
                {"skillPackageId": skill_package_id, **request.model_dump(by_alias=True)}
            )

    @router.delete("/api/app/skill-packages/{skill_package_id}")
    def app_uninstall_skill_package(
        skill_package_id: str, request: SkillPackageUninstallRequest | None = None,
    ) -> dict[str, Any]:
        with _package_errors():
            payload = request.model_dump(by_alias=True) if request is not None else {}
            with packages.write_guard():
                return packages.controller.uninstall({"skillPackageId": skill_package_id, **payload})

    return router
