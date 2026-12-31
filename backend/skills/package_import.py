"""Own package import transactions and projection conflict readbacks."""

from __future__ import annotations

from typing import Any

from backend.skills.package_projection import ModifiedSkillProjection
from backend.skills.projection_conflict import conflict_projection_result


def import_skill_package(
    ports: Any,
    params: dict[str, Any],
    *,
    personal_fusion: bool = False,
    expected_projection_digest: str | None = None,
) -> dict[str, Any]:
    service = ports.make_service()
    if bool(params.get("dryRun") or params.get("dry_run") or False):
        preview = service.preflight_import(
            str(params.get("packagePath") or params.get("package_path") or ""),
            allow_downgrade=bool(params.get("allowDowngrade") or params.get("allow_downgrade") or False),
            dev_mode=bool(params.get("devMode") or params.get("dev_mode") or False),
        )
        return {"ok": True, "dryRun": True, "preview": preview.as_dict()}
    projection = None
    with ports.write_lock:
        prior_skills = service.load_registry().get("skills", {})
        with service.install_transaction(
            str(params.get("packagePath") or params.get("package_path") or ""),
            source=str(params.get("source") or "local-import"),
            allow_downgrade=bool(params.get("allowDowngrade") or params.get("allow_downgrade") or False),
            dev_mode=bool(params.get("devMode") or params.get("dev_mode") or False),
        ) as result:
            if params.get("projectToUserSkills", params.get("project_to_user_skills", True)) is not False:
                try:
                    if personal_fusion:
                        projection = ports.project_personal_fusion_skill(
                            result.installed_path,
                            result.preview.manifest,
                            bool(result.registry_entry.get("enabled", True)),
                            expected_projection_digest,
                        )
                    else:
                        projection = ports.project_installed_skill(
                            result.installed_path,
                            result.preview.manifest,
                            bool(result.registry_entry.get("enabled", True)),
                        )
                except Exception as exc:
                    if not isinstance(exc.__cause__, ModifiedSkillProjection) or personal_fusion:
                        raise
                    package_id = str(result.preview.manifest.get("id") or "")
                    name = str(
                        result.preview.manifest.get("skill_name")
                        or result.preview.manifest.get("skillName")
                        or package_id
                    )
                    prior = prior_skills.get(package_id, {})
                    base_version = ports.preserve_modified_projection_base_version(
                        name, package_id, str(prior.get("version") or ""),
                    )
                    projection = conflict_projection_result(
                        exc,
                        base_version=base_version,
                        previous=prior,
                        incoming_version=str(result.preview.manifest.get("version") or ""),
                        signer_fingerprint=result.preview.signer_fingerprint,
                        official=bool((result.preview.governance or {}).get("official")),
                        origin=str(params.get("source") or "local-import"),
                    )
    changed = result.changed or projection is not None
    return {
        "ok": True,
        "imported": result.as_dict(),
        "projectedSkill": projection,
        "schema": "vrcforge.skill_package_import.v1",
        "changed": changed, "saved": True, "preview": False, "verified": True,
        "mutationStarted": changed, "mutationApplied": changed,
        "committed": True, "commitState": "committed" if changed else "no_change",
        "readback": {
            "scope": "installed_skill_package",
            "installedPath": str(result.installed_path),
            "manifest": result.preview.manifest,
            "projectedSkill": projection,
        },
    }
