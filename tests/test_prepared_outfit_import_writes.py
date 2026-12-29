from __future__ import annotations
from backend.unity import checkpoint_io

from backend.unity import import_jobs

import hashlib
import io
import json
import secrets
import tarfile
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.common import values as backend_values
from backend.workspace import connection as workspace_connection
from backend.host import composition
from backend.transport.errors import to_http_exception
import vrcforge_runtime_paths as runtime_paths
from outfit_import_planner import build_outfit_import_plan
from prepared_archive_imports import (
    cleanup_owned_zip_materialization,
    execute_zip_member_materialization,
    prepare_zip_member_materialization,
)
from prepared_file_imports import (
    capture_directory,
    capture_regular_file,
    verify_directory,
    verify_regular_file,
)
from prepared_loose_outfit_import import (
    execute_loose_outfit_import,
    prepare_loose_outfit_import,
)
from prepared_outfit_import_workflow_service import (
    PreparedOutfitImportApprovedWritePorts,
    PreparedOutfitImportApprovedWriteService,
    PreparedOutfitImportPreparer,
    PreparedOutfitImportPreparerPorts,
    classify_prepared_outfit_import_risk,
    prepared_outfit_import_manual_confirmation_reason,
    verify_unitypackage_asset_content,
)
from prepared_unity_execution import PREPARED_UNITY_EXECUTION_ARGUMENT_KEY, build_prepared_execution_plan


JOB_ID = "a" * 32


def _pending_import(arguments: dict, job_id: str = JOB_ID) -> backend_values.McpResult:
    return backend_values.McpResult(0, "", "", {
        "ok": True,
        "pending": True,
        "status": "pending",
        "jobId": job_id,
        "mutationStarted": True,
        "committed": False,
        "commitState": "unknown",
        "commitStateKnown": False,
        "projectPath": arguments["projectPath"],
        "unityPackagePath": arguments["unityPackagePath"],
        "expectedAssetPaths": arguments["expectedAssetPaths"],
        "startedForThisJob": False,
        "restoredAfterDomainReload": True,
        "expectedAssetCount": len(arguments["expectedAssetPaths"]),
        "readbackFailurePath": (
            arguments["expectedAssetPaths"][0]
            if arguments["expectedAssetPaths"]
            else None
        ),
        "readbackFailureCode": "unitypackage_restored_readback_pending",
        "readbackFailureReason": "asset readback is still pending",
    })


def _completed_import(arguments: dict, job_id: str = JOB_ID, overrides: dict | None = None) -> backend_values.McpResult:
    payload = {
        "ok": True,
        "importCompletedObserved": True,
        "importCompletionEvidence": "matched_import_package_completed_event",
        "pending": False,
        "status": "completed",
        "jobId": job_id,
        "mutationStarted": True,
        "committed": True,
        "commitState": "complete",
        "checkpointRecoveryRequired": False,
        "projectPath": arguments["projectPath"],
        "unityPackagePath": arguments["unityPackagePath"],
        "expectedAssetPaths": arguments["expectedAssetPaths"],
        "expectedAssets": [
            {"assetPath": path, "guid": "a" * 32, "assetType": "UnityEngine.GameObject"}
            for path in arguments["expectedAssetPaths"]
        ],
    }
    payload.update(overrides or {})
    return backend_values.McpResult(0, "", "", payload)


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "Project"
    (root / "Assets").mkdir(parents=True)
    (root / "Packages").mkdir()
    (root / "ProjectSettings").mkdir()
    return root


def _unitypackage_bytes(asset_path: str, payload: bytes) -> bytes:
    package = io.BytesIO()
    with tarfile.open(fileobj=package, mode="w:gz") as archive:
        for suffix, contents in (("pathname", asset_path.encode("utf-8")), ("asset", payload)):
            member = tarfile.TarInfo(f"0001/{suffix}")
            member.size = len(contents)
            archive.addfile(member, io.BytesIO(contents))
    return package.getvalue()


def _unitypackage_missing_asset_payload_bytes(asset_path: str) -> bytes:
    package = io.BytesIO()
    with tarfile.open(fileobj=package, mode="w:gz") as archive:
        for name in (".", "./f3000000000000000000000000000003"):
            directory = tarfile.TarInfo(name)
            directory.type = tarfile.DIRTYPE
            directory.size = 0
            archive.addfile(directory)
        for suffix, contents in (
            ("pathname", asset_path.encode("utf-8")),
            ("asset.meta", b"fileFormatVersion: 2\r\nguid: f3000000000000000000000000000003\r\nTextureImporter:\r\n"),
        ):
            member = tarfile.TarInfo(f"f3000000000000000000000000000003/{suffix}")
            member.size = len(contents)
            archive.addfile(member, io.BytesIO(contents))
    return package.getvalue()


def _plan(project: Path, package: Path) -> dict:
    return {"plan": {"readyToApply": True, "kind": "unitypackage_import", "projectPath": str(project), "source": {"actualPackagePath": str(package)}, "expectedAssetPaths": ["Assets/Outfits/Dress.prefab"], "expectedAssetPathsComplete": True}}


def _medium_risk_facts() -> dict:
    return {
        "schema": "vrcforge.outfit_import_risk_facts.v1",
        "pathnameEvidenceComplete": True,
        "unsafePathnameCount": 0,
        "codePayloadCount": 1,
        "automaticCodeExecutionPlanned": False,
        "projectSettingsPathCount": 0,
        "packagesPathCount": 0,
        "unsupportedProjectPathCount": 0,
        "targetAbsenceChecked": True,
        "existingTargetPathCount": 0,
        "deleteRequested": False,
        "importQueueCount": 1,
        "mediumEligible": True,
        "recommendedRiskLevel": "medium",
        "reasonCodes": [],
    }


def _preparer(tmp_path: Path, plan: dict) -> PreparedOutfitImportPreparer:
    return PreparedOutfitImportPreparer(
        PreparedOutfitImportPreparerPorts(
            plan_outfit_import=lambda _arguments: plan,
            plan_error_type=RuntimeError,
            map_plan_error=lambda exc: exc,
            resolve_project_root=import_jobs._resolve_unity_project_root_for_import,
            capture_project_identity=import_jobs._prepared_import_project_identity,
            capture_regular_file=lambda path, label: capture_regular_file(path, label=label),
            capture_directory=lambda path, label: capture_directory(path, label=label),
            prepare_loose_import=prepare_loose_outfit_import,
            prepare_zip_member=prepare_zip_member_materialization,
            normalize_archive_name=composition.normalize_archive_name,
            digest=composition.shader_evidence_sha256,
            ensure_dict=backend_values.ensure_dict_payload,
            nonce_hex=secrets.token_hex,
            temp_parent=tmp_path / "isolated-import-temp",
        )
    )


def _prepare(tmp_path: Path, plan: dict, arguments: dict) -> tuple[dict, object]:
    return _preparer(tmp_path, plan).prepare(arguments, None)


def _embedded_package_fixture(tmp_path, extra_member=None):
    package = tmp_path / "expressions.unitypackage"
    root = "Packages/com.example.expressions"
    payloads = {root: None, root + "/package.json": b'{"name":"com.example.expressions"}',
                root + "/Editor/Bindings.cs": b"class Bindings {}"}
    extra_paths = (extra_member,) if isinstance(extra_member, str) else extra_member or ()
    for name in extra_paths:
        payloads[name] = None if name == "Assets/Missing.asset" else b"{}"
    with tarfile.open(package, "w:gz") as archive:
        for index, (pathname, payload) in enumerate(payloads.items(), 1):
            group = f"{index:032x}"
            members = {"pathname": pathname.encode()}
            if payload is not None:
                members.update({"asset": payload, "asset.meta": f"guid: {group}\n".encode()})
            for leaf, data in members.items():
                member = tarfile.TarInfo(f"./{group}/{leaf}")
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
    return package, root, payloads


@pytest.mark.parametrize("extra_member", [
    None, ("Packages/manifest.json", "Packages/packages-lock.json"), "Packages/../injected.asset", "Assets/Missing.asset",
    "Assets/Separate.asset",
])
def test_unmarked_embedded_package_root_preflight_and_approved_inventory(tmp_path, extra_member):
    from outfit_package_inspector import ArchiveInspectionIndex
    from outfit_import_receipt import package_preview_receipt
    from unity_import_checkpoint import prepare_import_asset_checkpoint

    project = _project(tmp_path)
    package, root, payloads = _embedded_package_fixture(tmp_path, extra_member)

    index = ArchiveInspectionIndex(tmp_path / "index.sqlite", "fixture")
    plan = build_outfit_import_plan(package, project_path=project, dependency_mode="selected_only",
                                    archive_index=index)
    assert plan["plan"]["readyToApply"] is (extra_member is None)
    receipt = package_preview_receipt(plan)
    assert receipt["decision"]["inferredPackageRoots"] == [root]
    assert {"pathname": root, "archiveGroup": "1".zfill(32), "hasAsset": False, "hasAssetMeta": False,
            "folderAsset": False} == {k: v for k, v in receipt["facts"]["exceptionItems"][0].items()
                                      if k != "packagePath"}
    arguments = {"packagePath": str(package), "projectPath": str(project)}
    if extra_member:
        if extra_member == "Assets/Missing.asset":
            assert receipt["facts"]["exceptionItems"][1]["pathname"] == extra_member
        with pytest.raises(RuntimeError) as error:
            _prepare(tmp_path, plan, arguments)
        details = error.value.external_error["details"]
        assert details["decision"]["readyToApply"] is False
        exceptions = details["facts"]["exceptionItems"]
        if isinstance(extra_member, tuple):
            assert {row["pathname"] for row in exceptions if row["pathname"] != root} == set(extra_member)
        elif ".." in extra_member:
            assert {"archiveGroup": "4".zfill(32), "pathname": extra_member,
                    "packagePath": package.name} in exceptions
        elif extra_member == "Assets/Separate.asset":
            assert {"pathname": extra_member} in exceptions
        return

    assert index.completed(package)["sourceRead"]["status"] == "complete"
    assert set(plan["plan"]["expectedAssetPaths"]) == set(payloads)
    prepared, _ = _prepare(tmp_path, plan, arguments)
    call, args = build_prepared_execution_plan(prepared)[0]
    assert call == "vrc_import_unitypackage"
    assert set(args["expectedAssetPaths"]) == set(payloads)
    checkpoint = prepare_import_asset_checkpoint(
        project, prepared, verify_project=import_jobs._verify_prepared_import_project_identity,
    )
    assert checkpoint["assetFootprint"]["archiveFiles"] == []
    assert checkpoint["assetFootprint"]["embeddedPackageRoots"] == [root]
    for pathname, payload in payloads.items():
        if payload is not None:
            target = project / pathname
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
    content = verify_unitypackage_asset_content(
        package, project, args["expectedAssetPaths"],
        lambda path, label: capture_regular_file(path, label=label),
        lambda path, label: capture_directory(path, label=label),
    )
    assert content["verified"] and content["checked"] == len(payloads)
    assert {"assetPath": root, "kind": "folder"} in content["assets"]


def test_preparer_reports_blocking_dependency_reason(tmp_path: Path) -> None:
    plan = {
        "plan": {
            "readyToApply": False,
            "dependencyPreflight": {
                "entries": [
                    {
                        "status": "missing",
                        "blockingBeforeImport": True,
                        "message": "Poiyomi is required by the selected prefab.",
                    }
                ]
            },
        }
    }

    with pytest.raises(RuntimeError, match="Poiyomi is required by the selected prefab"):
        _prepare(tmp_path, plan, {})


def test_preparer_reports_missing_unitypackage_payload_and_correction(tmp_path: Path) -> None:
    project = _project(tmp_path)
    package = tmp_path / "missing-png-payload.unitypackage"
    package.write_bytes(
        _unitypackage_missing_asset_payload_bytes(
            "Assets/VRCForgeHorizontalImport_20261029/Probe.png"
        )
    )
    plan = build_outfit_import_plan(
        package,
        project_path=project,
        dependency_mode="selected_only",
    )
    assert plan["plan"]["readyToApply"] is False
    assert plan["plan"]["expectedAssetPathsComplete"] is False

    with pytest.raises(RuntimeError) as caught:
        _prepare(
            tmp_path,
            plan,
            {"packagePath": str(package), "projectPath": str(project)},
        )

    message = str(caught.value)
    assert "without an asset payload or folder marker" in message
    assert "exact file inventory is incomplete" in message
    assert "Re-export or replace the UnityPackage" in message
    assert "every file GUID has its /asset payload" in message
    assert "rerun vrcforge_plan_outfit_import" in message


def _approved(
    *, timeout_seconds: float = 180.0, poll_seconds: float = 0.5,
    verify_imported_asset_content=None,
    supports_avatar_texture_refresh: bool = True,
) -> PreparedOutfitImportApprovedWriteService:
    return PreparedOutfitImportApprovedWriteService(
        PreparedOutfitImportApprovedWritePorts(
            digest=composition.shader_evidence_sha256,
            verify_project_identity=import_jobs._verify_prepared_import_project_identity,
            require_evidence=import_jobs._require_prepared_import_evidence,
            execute_loose_import=execute_loose_outfit_import,
            execute_zip_member=execute_zip_member_materialization,
            cleanup_zip_member=cleanup_owned_zip_materialization,
            verify_regular_file=lambda identity, digest, label: verify_regular_file(
                identity, digest, label=label
            ),
            verify_directory=lambda identity, label: verify_directory(identity, label=label),
            load_settings=lambda arguments: composition.load_dashboard_settings(
                workspace_connection.build_agent_connection_request(arguments)
            ),
            start_import=lambda settings, arguments: backend_values.ensure_dict_payload(
                backend_values.extract_tool_result_payload(
                    composition.invoke_unity_mcp(
                        settings, "vrc_import_unitypackage", arguments
                    )
                ),
                "prepared unitypackage import",
            ),
            poll_import=lambda settings, job_id: backend_values.ensure_dict_payload(
                backend_values.extract_tool_result_payload(
                    composition.invoke_unity_mcp(
                        settings,
                        "vrc_import_unitypackage",
                        {"jobId": job_id},
                        execution_context={"lane": "app_unitypackage_import_poll"},
                    )
                ),
                "prepared unitypackage import job",
            ),
            refresh_assets=lambda settings, arguments: backend_values.ensure_dict_payload(
                backend_values.extract_tool_result_payload(
                    composition.invoke_unity_mcp(
                        settings, "vrc_refresh_asset_database", arguments
                    )
                ),
                "prepared outfit import refresh",
            ),
            monotonic=time.monotonic,
            sleep=time.sleep,
            timeout_seconds=lambda: timeout_seconds,
            poll_seconds=lambda: poll_seconds,
            log=composition.DASHBOARD_LOGS.emit_log,
            map_error=to_http_exception,
            handled_errors=(RuntimeError, composition.UnityMcpError, ValueError),
            verify_imported_asset_content=verify_imported_asset_content,
            supports_avatar_texture_refresh=lambda _settings: supports_avatar_texture_refresh,
        )
    )


@pytest.mark.parametrize("fault", ["", "missing", "wrong_guid", "wrong_meta", "no_event", "core_failed", "missing_type", "nested_guid"])
def test_completed_import_reads_back_dependency_and_target(tmp_path, monkeypatch, fault):
    project = _project(tmp_path)
    paths = ["Assets/Coat.mat", "Assets/Coat.prefab"]
    queue = []
    receipts = {}
    for index, path in enumerate(paths):
        guid = f"{index + 10:032x}"
        package = tmp_path / f"{index}.unitypackage"
        meta = f"fileFormatVersion: 2\nguid: {guid}\n".encode()
        with tarfile.open(package, "w") as archive:
            for leaf, data in (("asset", b"original"), ("asset.meta", meta), ("pathname", path.encode())):
                member = tarfile.TarInfo(f"./{guid}/{leaf}")
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        queue.append(dict(actualPackagePath=str(package), role="target" if index else "dependency",
                          expectedAssetPaths=[path], expectedAssetPathsComplete=True))
        receipts[path] = dict(assetPath=path, guid=guid, assetType="UnityEngine.GameObject" if index else "UnityEngine.Material")
        if index or fault != "missing":
            (project / path).write_bytes(b"original" if index else b"reserialized")
            disk_meta = meta
            if not index and fault == "wrong_meta":
                disk_meta = b"guid: " + b"f" * 32
            if not index and fault == "nested_guid":
                disk_meta = b"Importer:\n  guid: " + guid.encode()
            (project / (path + ".meta")).write_bytes(disk_meta)
    plan = _plan(project, package)
    plan["plan"].update(kind="unitypackage_import_sequence", expectedAssetPaths=paths)
    plan["plan"]["source"]["importQueue"] = queue
    prepared, _ = _prepare(tmp_path, plan, {"packagePath": str(package), "projectPath": str(project)})
    monkeypatch.setattr(composition, "load_dashboard_settings", lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))

    def invoke(_settings, tool, arguments, **kwargs):
        if tool == "vrc_refresh_asset_database":
            return backend_values.McpResult(0, "", "", {"ok": True})
        path = arguments["expectedAssetPaths"][0]
        row = receipts[path]
        changes = {"expectedAssets": [row]}
        if path == paths[0]:
            if fault == "wrong_guid":
                row["guid"] = "f" * 32
            if fault == "missing_type":
                row["assetType"] = ""
            if fault == "no_event":
                changes.update(importCompletedObserved=False, importCompletionEvidence="")
            if fault == "core_failed":
                changes.update(ok=False, status="error", error="import failed")
        return _completed_import(arguments, job_id=row["guid"], overrides=changes)

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    verify = composition.PREPARED_OUTFIT_IMPORT_APPROVED_WRITE._ports.verify_imported_asset_content
    result = _approved(verify_imported_asset_content=verify).execute(prepared)
    if fault:
        assert result["ok"] is False and result["checkpointRecoveryRequired"] is True
        return
    assert result["ok"] is True and result["commitState"] == "complete"
    content = result["contentReadback"]
    assert content["checked"] == 2 and content["packageBytesMatch"] is False
    assert content["rewrittenOnImport"] == paths[:1]
    assert content["assets"][0]["packageSha256"] != content["assets"][0]["targetSha256"]


@pytest.mark.parametrize("variant", ["normal", "legacy_event", "shared_folder", "normalized_guid"])
def test_execute_uses_real_content_callback_after_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variant: str,
) -> None:
    project = _project(tmp_path)
    package = tmp_path / "candidate.unitypackage"
    folder = project / "Assets" / "Outfits" / "Folder"
    target = project / "Assets" / "Outfits" / "Dress.prefab"
    target.parent.mkdir(parents=True)
    folder.mkdir()
    content = b"persisted prefab bytes"
    target.write_bytes(content)
    folder_meta = b"fileFormatVersion: 2\nguid: " + b"b" * 32 + b"\nfolderAsset: yes\n"
    file_meta = b"fileFormatVersion: 2\nguid: " + b"a" * 32 + b"\n"
    folder_guid = ("c" if variant == "shared_folder" else "b") * 32
    Path(f"{folder}.meta").write_bytes(folder_meta.replace(b"b" * 32, folder_guid.encode()))
    disk = b"\xef\xbb\xbfguid:\t" + b"A" * 32 + b"\r\n" if variant == "normalized_guid" else file_meta
    Path(f"{target}.meta").write_bytes(disk)
    with tarfile.open(package, "w") as archive:
        entries = (
            ("folder/pathname", b"Assets/Outfits/Folder"),
            ("folder/asset.meta", folder_meta),
            ("file/pathname", b"Assets/Outfits/Dress.prefab"),
            ("file/asset.meta", file_meta),
            ("file/asset", content),
        )
        for name, data in entries:
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    plan = _plan(project, package)
    plan["plan"]["expectedAssetPaths"] = ["Assets/Outfits/Folder", "Assets/Outfits/Dress.prefab"]
    prepared, _ = _prepare(tmp_path, plan, {"packagePath": str(package), "projectPath": str(project)})
    monkeypatch.setattr(composition, "load_dashboard_settings", lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    start_arguments: dict = {}

    def invoke(_settings, tool, arguments, **_kwargs):
        if tool == "vrc_import_unitypackage" and "unityPackagePath" in arguments:
            start_arguments.update(arguments)
            return _pending_import(arguments)
        if tool == "vrc_import_unitypackage":
            event = {"importCompletionEvidence": "legacy_non_restored_async_readback"} if variant == "legacy_event" else {}
            return _completed_import(start_arguments, overrides={**event, "expectedAssets": [
                {"assetPath": "Assets/Outfits/Folder", "guid": folder_guid, "assetType": "UnityEditor.DefaultAsset"},
                {"assetPath": "Assets/Outfits/Dress.prefab", "guid": "a" * 32, "assetType": "UnityEngine.GameObject"},
            ]})
        return backend_values.McpResult(0, "", "", {"ok": True})

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    result = _approved(
        verify_imported_asset_content=composition.PREPARED_OUTFIT_IMPORT_APPROVED_WRITE._ports.verify_imported_asset_content,
    ).execute(prepared)
    assert result["ok"] is True
    assert result["mutationStarted"] is True
    assert result["committed"] is True
    assert result["commitState"] == "complete"
    assert result["commitStateKnown"] is True
    assert result["contentReadback"]["verified"] is True
    assert result["contentReadback"]["checked"] == 2
    assert result["readbackVerified"] is True
    public = composition.AGENT_GATEWAY._external_mcp_write_result(  # noqa: SLF001 - public projection regression.
        "vrcforge_import_outfit_package", {**result, "result": result}
    )
    assert public["committed"] is True
    assert public["status"] == public["outcome"]["status"] == "done"
    assert public["result"]["unityImports"] == result["unityImports"]


def test_unitypackage_content_readback_normalizes_dot_prefixed_members(tmp_path: Path) -> None:
    project = _project(tmp_path)
    package = tmp_path / "native-export.unitypackage"
    target = project / "Assets" / "Outfits" / "Probe.png"
    target.parent.mkdir(parents=True)
    content = b"persisted native UnityPackage payload"
    target.write_bytes(content)
    guid = "c" * 32

    with tarfile.open(package, "w:gz") as archive:
        root = tarfile.TarInfo(".")
        root.type = tarfile.DIRTYPE
        archive.addfile(root)
        directory = tarfile.TarInfo(f"./{guid}")
        directory.type = tarfile.DIRTYPE
        archive.addfile(directory)
        entries = (
            (f"./{guid}/pathname", b"Assets/Outfits/Probe.png"),
            (f"./{guid}/asset.meta", f"fileFormatVersion: 2\r\nguid: {guid}\r\n".encode()),
            # Some producers omit the leading ./ on an individual member.
            (f"{guid}/asset", content),
        )
        for name, data in entries:
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))

    result = verify_unitypackage_asset_content(
        package,
        project,
        ["Assets/Outfits/Probe.png"],
        lambda path, label: capture_regular_file(path, label=label),
    )

    assert result["verified"] is True
    assert result["checked"] == 1
    assert result["assets"][0]["assetPath"] == "Assets/Outfits/Probe.png"


def test_job_receipt_rejects_explicit_conflicting_commit_facts() -> None:
    arguments = {
        "projectPath": r"D:\\Unity\\Project",
        "unityPackagePath": r"D:\\Packages\\Dress.unitypackage",
        "expectedSha256": "a" * 64,
        "expectedSize": 7,
        "expectedAssetPaths": ["Assets/Outfits/Dress.prefab"],
    }
    payload = _completed_import(
        arguments,
        overrides={"committed": False, "commitState": "unknown"},
    ).payload
    with pytest.raises(RuntimeError, match="commit facts"):
        PreparedOutfitImportApprovedWriteService._job_receipt(
            payload,
            {"projectPath": arguments["projectPath"]},
            {"path": arguments["unityPackagePath"], "sha256": arguments["expectedSha256"], "size": 7},
            arguments["expectedAssetPaths"],
        )


def test_execute_rejects_file_entry_without_asset_payload_after_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    package = tmp_path / "missing-file-payload.unitypackage"
    target = project / "Assets" / "Outfits" / "Dress.prefab"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"persisted prefab bytes")
    with tarfile.open(package, "w") as archive:
        data = b"Assets/Outfits/Dress.prefab"
        member = tarfile.TarInfo("file/pathname")
        member.size = len(data)
        archive.addfile(member, io.BytesIO(data))
    prepared, _ = _prepare(tmp_path, _plan(project, package), {"packagePath": str(package), "projectPath": str(project)})
    monkeypatch.setattr(composition, "load_dashboard_settings", lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    start_arguments: dict = {}

    def invoke(_settings, tool, arguments, **_kwargs):
        if tool == "vrc_import_unitypackage" and "unityPackagePath" in arguments:
            start_arguments.update(arguments)
            return _pending_import(arguments)
        if tool == "vrc_import_unitypackage":
            return _completed_import(start_arguments)
        return backend_values.McpResult(0, "", "", {"ok": True})

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    result = _approved(
        verify_imported_asset_content=composition.PREPARED_OUTFIT_IMPORT_APPROVED_WRITE._ports.verify_imported_asset_content,
    ).execute(prepared)
    assert result["ok"] is False
    assert result["committed"] is True
    assert result["commitState"] == "partial"
    assert result["checkpointRecoveryRequired"] is True
    assert "asset payload is missing for file" in result["error"]
    assert result["why"] == result["error"]
    assert result["next"]["action"] == "follow_instruction"
    assert "Do not resubmit" in result["next"]["instruction"]


def test_preparer_seals_direct_unitypackage_and_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    prepared, _ = _prepare(
        tmp_path,
        _plan(project, package),
        {"packagePath": str(package), "projectPath": str(project)},
    )
    calls = build_prepared_execution_plan(prepared)
    assert calls[0] == (
        "vrc_import_unitypackage",
        {
            "projectPath": str(project.resolve()),
            "unityPackagePath": str(package.resolve()),
            "expectedAssetPaths": ["Assets/Outfits/Dress.prefab"],
            "interactive": False,
        },
    )
    assert calls[1][0] == "vrc_refresh_asset_database"
    assert "planSha256" not in prepared[PREPARED_UNITY_EXECUTION_ARGUMENT_KEY]["evidence"]


def test_prepared_outfit_risk_uses_frozen_effects_not_script_presence(tmp_path: Path) -> None:
    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    plan = _plan(project, package)
    plan["plan"]["riskFacts"] = _medium_risk_facts()

    prepared, _ = _prepare(
        tmp_path,
        plan,
        {"packagePath": str(package), "projectPath": str(project)},
    )

    assert classify_prepared_outfit_import_risk(prepared) == "medium"
    plan["plan"]["riskFacts"] = {**_medium_risk_facts(), "existingTargetPathCount": 1}
    high_prepared, _ = _prepare(
        tmp_path,
        plan,
        {"packagePath": str(package), "projectPath": str(project)},
    )
    assert classify_prepared_outfit_import_risk(high_prepared) == "high"


def test_prepared_outfit_confirmation_names_overwrite_risk_and_not_source_path(
    tmp_path: Path,
) -> None:
    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    plan = _plan(project, package)
    plan["plan"]["riskFacts"] = {
        **_medium_risk_facts(),
        "existingTargetPathCount": 3,
        "mediumEligible": False,
        "recommendedRiskLevel": "high",
        "reasonCodes": ["existing_asset_overwrite"],
    }
    prepared, preview = _prepare(
        tmp_path,
        plan,
        {"packagePath": str(package), "projectPath": str(project)},
    )

    reason = prepared_outfit_import_manual_confirmation_reason(prepared, preview)

    assert "affect 3 existing Unity paths or metadata" in reason
    assert "outside the selected project" not in reason
    generic_reason = composition.AGENT_GATEWAY.approval_transactions._write_auto_manual_approval_reason(  # noqa: SLF001
        "vrcforge_import_outfit_package",
        prepared,
        preview,
    )
    assert generic_reason == ""


def test_medium_import_fails_before_mutation_if_target_appears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    plan = _plan(project, package)
    plan["plan"]["riskFacts"] = _medium_risk_facts()
    prepared, _ = _prepare(
        tmp_path,
        plan,
        {"packagePath": str(package), "projectPath": str(project)},
    )
    target = project / "Assets" / "Outfits" / "Dress.prefab"
    target.parent.mkdir(parents=True)
    target.write_text("appeared after preparation", encoding="utf-8")
    invoked = []
    monkeypatch.setattr(
        composition,
        "invoke_unity_mcp",
        lambda *_args, **_kwargs: invoked.append(True),
    )

    result = _approved().execute(prepared)

    assert result["ok"] is False
    assert result["mutationStarted"] is False
    assert result["committed"] is False
    assert result["commitState"] == "not_started"
    assert "target now exists" in result["error"]
    assert invoked == []


def test_prepared_import_rejects_source_drift_before_core(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    prepared, _ = _prepare(
        tmp_path,
        _plan(project, package),
        {"packagePath": str(package), "projectPath": str(project)},
    )
    package.write_bytes(b"changed")
    calls = []
    def observe(_settings, tool, arguments, **kwargs):
        calls.append((tool, Path(arguments["unityPackagePath"]).read_bytes()))
        return backend_values.McpResult(0, "", "", {"ok": False, "error": "invalid package",
            "mutationStarted": False, "committed": False, "commitState": "not_started"})
    monkeypatch.setattr(composition, "invoke_unity_mcp", observe)
    result = _approved().execute(prepared)
    assert calls == [("vrc_import_unitypackage", b"changed")]
    assert result["ok"] is False and result["committed"] is False
    assert result["mutationStarted"] is False and result["commitState"] == "not_started"
    assert result["checkpointRecoveryRequired"] is False


def test_prepared_import_executes_exact_calls_and_verifies_receipts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    prepared, _ = _prepare(
        tmp_path,
        _plan(project, package),
        {"packagePath": str(package), "projectPath": str(project)},
    )
    monkeypatch.setattr(composition, "load_dashboard_settings", lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    calls: list[tuple[str, dict]] = []
    start_arguments: dict = {}

    def invoke(_settings, tool, arguments, **kwargs):
        calls.append((tool, arguments))
        if tool == "vrc_import_unitypackage" and "unityPackagePath" in arguments:
            start_arguments.update(arguments)
            pending = _pending_import(arguments)
            pending.payload["projectPath"] = pending.payload["projectPath"].replace("\\", "/")
            return pending
        if tool == "vrc_import_unitypackage":
            assert kwargs["execution_context"] == {"lane": "app_unitypackage_import_poll"}
            completed = _completed_import(start_arguments)
            completed.payload["projectPath"] = completed.payload["projectPath"].replace("\\", "/")
            return completed
        return backend_values.McpResult(0, "", "", {"ok": True})

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    result = _approved().execute(prepared)
    assert result["ok"] is True
    assert [call for call in calls if "unityPackagePath" in call[1] or call[0] == "vrc_refresh_asset_database"] == build_prepared_execution_plan(prepared)
    assert [call for call in calls if set(call[1]) == {"jobId"}] == [("vrc_import_unitypackage", {"jobId": JOB_ID})]


def test_job_receipt_accepts_windows_project_path_separator_difference() -> None:
    sha256 = hashlib.sha256(b"package").hexdigest()
    payload = {
        "jobId": JOB_ID,
        "projectPath": "E:/unity/Projects/Sapphy",
        "unityPackagePath": "E:/packages/Sapphy.unitypackage",
        "expectedSha256": sha256,
        "expectedSize": len(b"package"),
        "expectedAssetPaths": ["Assets/Voidcat/Sapphy.prefab"],
    }

    assert PreparedOutfitImportApprovedWriteService._job_receipt(
        payload,
        {"projectPath": r"E:\unity\Projects\Sapphy"},
        {
            "path": r"E:\packages\Sapphy.unitypackage",
            "sha256": sha256,
            "size": len(b"package"),
        },
        ["Assets/Voidcat/Sapphy.prefab"],
    ) == JOB_ID


def test_job_receipt_rejects_different_project_after_separator_normalization() -> None:
    sha256 = hashlib.sha256(b"package").hexdigest()
    payload = {
        "jobId": JOB_ID,
        "projectPath": "E:/unity/Projects/Other",
        "unityPackagePath": "E:/packages/Sapphy.unitypackage",
        "expectedSha256": sha256,
        "expectedSize": len(b"package"),
        "expectedAssetPaths": [],
    }

    with pytest.raises(RuntimeError, match="receipt project/path"):
        PreparedOutfitImportApprovedWriteService._job_receipt(
            payload,
            {"projectPath": r"E:\unity\Projects\Sapphy"},
            {
                "path": r"E:\packages\Sapphy.unitypackage",
                "sha256": sha256,
                "size": len(b"package"),
            },
            [],
        )


def test_prepared_import_rejects_wrong_sha_or_size_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    prepared, _ = _prepare(
        tmp_path,
        _plan(project, package),
        {"packagePath": str(package), "projectPath": str(project)},
    )
    monkeypatch.setattr(composition, "load_dashboard_settings", lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    monkeypatch.setattr(composition, "invoke_unity_mcp", lambda _settings, tool, arguments, **_kwargs: backend_values.McpResult(0, "", "", {**_pending_import(arguments).payload, "unityPackagePath": "different.unitypackage"}) if tool == "vrc_import_unitypackage" else backend_values.McpResult(0, "", "", {"ok": True}))
    result = _approved().execute(prepared)
    assert result["ok"] is False
    assert result["committed"] is True
    assert result["commitState"] == "unknown"
    assert result["checkpointRecoveryRequired"] is True
    assert result["failureLayer"] == "unity_core_receipt_validation"
    assert "receipt project/path" in result["error"]


def test_malformed_expected_size_after_core_requires_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    prepared, _ = _prepare(
        tmp_path,
        _plan(project, package),
        {"packagePath": str(package), "projectPath": str(project)},
    )
    monkeypatch.setattr(
        composition,
        "load_dashboard_settings",
        lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30),
    )

    def invoke(_settings, tool, arguments, **_kwargs):
        if tool == "vrc_import_unitypackage":
            return backend_values.McpResult(
                0,
                "",
                "",
                {**_pending_import(arguments).payload, "projectPath": None},
            )
        raise AssertionError("refresh must not run")

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    result = _approved().execute(prepared)
    assert result["ok"] is False
    assert result["committed"] is True
    assert result["commitState"] == "unknown"
    assert result["checkpointRecoveryRequired"] is True
    assert "receipt project/path" in result["error"]


def test_prepared_import_rejects_project_directory_identity_drift_before_core(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    prepared, _ = _prepare(
        tmp_path,
        _plan(project, package),
        {"packagePath": str(package), "projectPath": str(project)},
    )
    (project / "Packages").rmdir()
    (project / "Packages").mkdir()
    monkeypatch.setattr(composition, "invoke_unity_mcp", lambda *_args: (_ for _ in ()).throw(AssertionError("Core must not run")))
    result = _approved().execute(prepared)
    assert result["ok"] is False
    assert result["failureLayer"] == "project_identity_verification"
    assert result["mutationStarted"] is False
    assert result["committed"] is False
    assert result["commitState"] == "not_started"
    assert result["checkpointRecoveryRequired"] is False
    assert "identity drifted" in result["error"]


@pytest.mark.parametrize("preflight_failed", [False, True])
def test_prepared_import_second_core_uncertainty_requires_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preflight_failed: bool) -> None:
    project = _project(tmp_path)
    support, target = tmp_path / "Support.unitypackage", tmp_path / "Dress.unitypackage"
    support.write_bytes(b"support")
    target.write_bytes(b"target")
    plan = _plan(project, target)
    plan["plan"]["kind"] = "unitypackage_import_sequence"
    plan["plan"]["source"]["importQueue"] = [
        {
            "actualPackagePath": str(support),
            "role": "support",
            "order": 1,
            "expectedAssetPaths": ["Assets/Outfits/Support.mat"],
            "expectedAssetPathsComplete": True,
        },
        {
            "actualPackagePath": str(target),
            "role": "target",
            "order": 2,
            "expectedAssetPaths": ["Assets/Outfits/Dress.prefab"],
            "expectedAssetPathsComplete": True,
        },
    ]
    prepared, _ = _prepare(
        tmp_path,
        plan,
        {"packagePath": str(target), "projectPath": str(project)},
    )
    monkeypatch.setattr(composition, "load_dashboard_settings", lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    call_count = 0

    starts: list[dict] = []

    def invoke(_settings, tool, arguments, **_kwargs):
        nonlocal call_count
        if tool != "vrc_import_unitypackage":
            return backend_values.McpResult(0, "", "", {"ok": True})
        if set(arguments) == {"jobId"}:
            return _completed_import(starts[-1], arguments["jobId"])
        call_count += 1
        if call_count == 2:
            if preflight_failed:
                from vrchat_blendshape_agent import _unity_mcp_pre_route_error

                raise _unity_mcp_pre_route_error(
                    "VRCForge could not inspect the target Unity editor for a blocking Reload dialog. No Core tool was called.",
                    cause_code="unity_editor_window_probe_failed",
                    core_tool=tool,
                    failure_phase="editor_window_probe",
                    details={"editorBlocker": {"available": False, "probeError": {"message": "Unity control text timed out"}}},
                )
            raise composition.UnityMcpError("lost receipt")
        starts.append(dict(arguments))
        return _pending_import(arguments)

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    result = _approved().execute(prepared)
    assert result["ok"] is False
    assert result["committed"] is True
    assert result["commitState"] == "unknown"
    assert result["checkpointRecoveryRequired"] is True
    assert len(result["unityImports"]) == 1
    if preflight_failed:
        from backend.host.gateway import AgentGateway

        gateway = AgentGateway.__new__(AgentGateway)
        receipt = gateway._external_mcp_write_result("vrcforge_import_outfit_package", {"ok": False, "result": result})
        outcome = receipt["outcome"]
        assert outcome["error"]["code"] == "unity_editor_window_probe_failed"
        assert outcome["status"] == "partial"
        failed_call = outcome["diagnostics"]["sourceError"]
        assert failed_call["failurePhase"] == "editor_window_probe"
        assert failed_call["toolRoutingStarted"] is False
        assert outcome["diagnostics"]["editorBlocker"]["probeError"]["message"] == "Unity control text timed out"


def test_archive_preparation_rejection_preserves_core_stack_and_no_dispatch_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    prepared, _ = _prepare(tmp_path, _plan(project, package), {"packagePath": str(package), "projectPath": str(project)})
    monkeypatch.setattr(composition, "load_dashboard_settings", lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    calls = []
    error = "UnityPackage asset targets changed since approval: fixture/pathname => Assets/Foo."
    diagnostic = {"handlerException": {"stackTrace": "at VRCForge.Editor.UnityPackageImporterTool.PrepareImportArchive"}}

    def invoke(_settings, tool, arguments, **_kwargs):
        calls.append((tool, arguments))
        return backend_values.McpResult(0, "", "", {"structuredContent": {
            "success": False, "code": "unitypackage_archive_preparation_failed", "error": error,
            "data": {"pending": False, "status": "error", "jobId": JOB_ID, "mutationStarted": False,
                     "committed": False, "commitState": "not_started", "diagnostics": diagnostic},
        }})

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    result = _approved().execute(prepared)

    assert calls == [build_prepared_execution_plan(prepared)[0]]
    assert result["ok"] is False and result["failureLayer"] == "unitypackage_archive_preparation"
    assert result["mutationStarted"] is False and result["committed"] is False
    assert result["commitState"] == "not_started" and result["checkpointRecoveryRequired"] is False
    assert result["unityImports"] == []
    assert result["error"] == error and result["diagnostics"] == diagnostic


def test_prepared_import_timeout_never_retries_write_or_runs_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    prepared, _ = _prepare(
        tmp_path,
        _plan(project, package),
        {"packagePath": str(package), "projectPath": str(project)},
    )
    monkeypatch.setattr(composition, "load_dashboard_settings", lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    calls: list[tuple[str, dict]] = []

    def invoke(_settings, tool, arguments, **_kwargs):
        calls.append((tool, arguments))
        assert tool == "vrc_import_unitypackage" and "unityPackagePath" in arguments
        return _pending_import(arguments)

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    result = _approved(timeout_seconds=0.0).execute(prepared)
    assert result["ok"] is False
    assert result["commitState"] == "unknown"
    assert result["checkpointRecoveryRequired"] is True
    assert result["failureLayer"] == "unity_core_job_polling"
    assert result["unityJobState"] == {
        "jobId": JOB_ID,
        "status": "pending",
        "mutationStarted": True,
        "startedForThisJob": False,
        "restoredAfterDomainReload": True,
        "expectedAssetCount": 1,
        "readbackFailurePath": "Assets/Outfits/Dress.prefab",
        "readbackFailureCode": "unitypackage_restored_readback_pending",
        "readbackFailureReason": "asset readback is still pending",
    }
    assert calls == [build_prepared_execution_plan(prepared)[0]]


def test_prepared_import_nonterminal_failure_preserves_unity_job_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    prepared, _ = _prepare(
        tmp_path,
        _plan(project, package),
        {"packagePath": str(package), "projectPath": str(project)},
    )
    monkeypatch.setattr(
        composition,
        "load_dashboard_settings",
        lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30),
    )

    def invoke(_settings, tool, arguments, **_kwargs):
        assert tool == "vrc_import_unitypackage"
        if "unityPackagePath" in arguments:
            return _pending_import(arguments)
        return backend_values.McpResult(0, "", "", {
            "ok": False,
            "pending": False,
            "status": "readback_pending",
            "jobId": JOB_ID,
            "mutationStarted": True,
            "startedForThisJob": False,
            "restoredAfterDomainReload": True,
            "expectedAssetCount": 1,
            "readbackFailurePath": "Assets/Outfits/Dress.prefab",
            "readbackFailureCode": "unitypackage_restored_readback_pending",
            "readbackFailureReason": "asset type missing",
            "reason": "asset readback is still pending",
        })

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    result = _approved(poll_seconds=0.0).execute(prepared)
    assert result["ok"] is False
    assert result["failureLayer"] == "unity_core_job_polling"
    assert result["unityJobState"] == {
        "jobId": JOB_ID,
        "status": "readback_pending",
        "mutationStarted": True,
        "startedForThisJob": False,
        "restoredAfterDomainReload": True,
        "expectedAssetCount": 1,
        "readbackFailurePath": "Assets/Outfits/Dress.prefab",
        "readbackFailureCode": "unitypackage_restored_readback_pending",
        "readbackFailureReason": "asset type missing",
    }


def test_prepared_import_poll_transport_error_never_retries_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    prepared, _ = _prepare(
        tmp_path,
        _plan(project, package),
        {"packagePath": str(package), "projectPath": str(project)},
    )
    monkeypatch.setattr(composition, "load_dashboard_settings", lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    calls: list[tuple[str, dict]] = []

    def invoke(_settings, tool, arguments, **_kwargs):
        calls.append((tool, arguments))
        if "unityPackagePath" in arguments:
            return _pending_import(arguments)
        raise composition.UnityMcpError(
            "poll transport lost",
            cause_code="unity_core_connection_failed",
            retryable=False,
            core_tool="vrc_import_unitypackage",
        )

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    result = _approved(poll_seconds=0.0).execute(prepared)
    assert result["ok"] is False
    assert result["commitState"] == "unknown"
    assert result["checkpointRecoveryRequired"] is True
    assert result["failureLayer"] == "unity_core_job_polling"
    assert result["status"] == "transport_error"
    assert result["jobId"] == JOB_ID
    assert result["errorCode"] == "unity_core_connection_failed"
    assert result["requestMayHaveCommitted"] is True
    assert result["safeToRetry"] is False
    assert result["unityJobState"] == {
        "jobId": JOB_ID,
        "status": "pending",
        "mutationStarted": True,
        "startedForThisJob": False,
        "restoredAfterDomainReload": True,
        "expectedAssetCount": 1,
        "readbackFailurePath": "Assets/Outfits/Dress.prefab",
        "readbackFailureCode": "unitypackage_restored_readback_pending",
        "readbackFailureReason": "asset readback is still pending",
    }
    assert [call for call in calls if "unityPackagePath" in call[1]] == [build_prepared_execution_plan(prepared)[0]]
    assert all(call[0] != "vrc_refresh_asset_database" for call in calls)


@pytest.mark.parametrize("cause_code", ["unity_core_starting", "unity_core_timeout", "unity_core_connection_failed"])
def test_prepared_import_waits_for_an_already_submitted_job_after_a_transient_core_read_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause_code: str,
) -> None:
    from backend.diagnostics.dispatch_timing import dispatch_clock

    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    prepared, _ = _prepare(
        tmp_path,
        _plan(project, package),
        {"packagePath": str(package), "projectPath": str(project)},
    )
    monkeypatch.setattr(
        composition,
        "load_dashboard_settings",
        lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30),
    )
    starts: list[dict] = []
    polls = 0

    def invoke(_settings, tool, arguments, **_kwargs):
        nonlocal polls
        if tool == "vrc_refresh_asset_database":
            return backend_values.McpResult(0, "", "", {"ok": True})
        if "unityPackagePath" in arguments:
            starts.append(dict(arguments))
            return _pending_import(arguments)
        polls += 1
        if polls <= 2:
            raise composition.UnityMcpError(
                "The Core status read is temporarily unavailable.",
                cause_code=cause_code,
                retryable=cause_code != "unity_core_timeout",
                core_tool="vrc_import_unitypackage",
            )
        return _completed_import(starts[0], arguments["jobId"])

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    with dispatch_clock() as clock:
        result = _approved(poll_seconds=0.0).execute(prepared)

    assert result["ok"] is True
    assert len(starts) == 1
    assert polls == 3
    timing = clock.tool_timing()
    wait, = timing["jobWaits"]
    assert (wait["kind"], wait["jobId"]) == ("unityImport", JOB_ID)
    assert timing["includedCosts"]["importReadback"]["count"] == polls


def test_unitypackage_core_restores_active_job_across_domain_reload() -> None:
    source = (
        runtime_paths.ROOT_DIR
        / "Assets"
        / "VRCForge"
        / "Editor"
        / "OutfitPackageImporter.cs"
    ).read_text(encoding="utf-8")
    assert 'ActiveJobSessionKey = "VRCForge.UnityPackageImport.ActiveJob"' in source
    assert "RestorePersistedActiveJob();" in source
    assert "SessionState.SetString(ActiveJobSessionKey, job.jobId);" in source
    assert "persisted.ToObject<ImportJob>()" in source
    assert "SessionState.EraseString(ActiveJobSessionKey);" in source
    assert "job.restoredAfterDomainReload = true;" in source
    assert "TryCompletePendingReadback(activeJob);" in source
    restored_readback = source.split("private static void TryCompletePendingReadback", 1)[1].split(
        "private static void RecordPendingReadbackFailure", 1
    )[0]
    assert "!job.startedForThisJob" not in restored_readback
    assert "!job.mutationStarted" in restored_readback
    assert "job.expectedAssetPaths.Count == 0" not in source
    assert "expected asset path inventory is empty" in source
    assert "EditorApplication.isCompiling" in source
    assert "EditorApplication.isUpdating" in source
    assert '"restored_expected_asset_readback"' in source
    assert '"pending_expected_asset_readback"' in source
    assert 'job.status = "readback_pending"' in source
    assert 'job.status != "readback_pending"' in source
    assert "TimeSpan.FromMilliseconds(500)" in source
    assert "readbackFailurePath" in source
    assert "readbackFailureReason" in source


def test_unitypackage_event_binding_uses_the_actual_unity_event_name() -> None:
    source = (
        runtime_paths.ROOT_DIR
        / "Assets"
        / "VRCForge"
        / "Editor"
        / "OutfitPackageImporter.cs"
    ).read_text(encoding="utf-8")
    started = source.split("private static void OnImportStarted", 1)[1].split(
        "private static void OnImportCompleted", 1
    )[0]
    terminal = source.split("private static ImportJob ActiveJobForEvent", 1)[1].split(
        "private static void CompleteFailedJob", 1
    )[0]
    assert "MatchesExpectedPackageEvent(job, packageName)" not in started
    assert "MatchesExpectedPackageEvent(job, packageName)" not in terminal
    assert "job.mutationStarted" in started
    assert "string.Equals(importInvocationJobId, job.jobId, StringComparison.Ordinal)" in started
    assert "job.importEventPackageName = packageName" in started
    assert "job.startedForThisJob" in terminal
    assert "job.importEventPackageName" in terminal


def test_unitypackage_timeout_preserves_structured_readback_diagnostics() -> None:
    payload = {
        "projectPath": "Project",
        "ok": True,
        "pending": True,
        "status": "readback_pending",
        "jobId": "a" * 32,
        "mutationStarted": True,
        "startedForThisJob": False,
        "restoredAfterDomainReload": True,
        "expectedAssetCount": 165,
        "readbackFailurePath": "Assets/MANUKA/Prefab/MANUKA_lilToon.prefab",
        "readbackFailureCode": "unitypackage_restored_readback_pending",
        "readbackFailureReason": "asset type missing",
    }
    result = _approved(timeout_seconds=0.0)._wait_for_job(  # noqa: SLF001
        SimpleNamespace(), payload
    )

    assert result["failureLayer"] == "unity_core_job_polling"
    assert result["unityJobState"] == {
        "jobId": "a" * 32,
        "status": "readback_pending",
        "mutationStarted": True,
        "startedForThisJob": False,
        "restoredAfterDomainReload": True,
        "expectedAssetCount": 165,
        "readbackFailurePath": "Assets/MANUKA/Prefab/MANUKA_lilToon.prefab",
        "readbackFailureCode": "unitypackage_restored_readback_pending",
        "readbackFailureReason": "asset type missing",
    }


def test_prepared_import_rejects_unsafe_expected_asset_before_core(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    plan = _plan(project, package)
    plan["plan"]["expectedAssetPaths"] = ["Assets/../outside.prefab"]
    with pytest.raises(RuntimeError, match="expected asset path"):
        _prepare(
            tmp_path,
            plan,
            {"packagePath": str(package), "projectPath": str(project)},
        )


@pytest.mark.parametrize(
    ("paths", "complete", "message"),
    [
        ([], True, "at least one exact imported asset path"),
        ([], False, "complete exact imported asset paths"),
    ],
)
def test_preparer_rejects_import_without_verifiable_asset_inventory(
    tmp_path: Path,
    paths: list[str],
    complete: bool,
    message: str,
) -> None:
    project, package = _project(tmp_path), tmp_path / "Unknown.unitypackage"
    package.write_bytes(b"package")
    plan = _plan(project, package)
    plan["plan"]["expectedAssetPaths"] = paths
    plan["plan"]["expectedAssetPathsComplete"] = complete
    with pytest.raises(RuntimeError, match=message):
        _prepare(
            tmp_path,
            plan,
            {"packagePath": str(package), "projectPath": str(project)},
        )


def test_preparer_rejects_empty_inventory_for_one_queued_package(tmp_path: Path) -> None:
    project, package = _project(tmp_path), tmp_path / "Unknown.unitypackage"
    package.write_bytes(b"package")
    plan = _plan(project, package)
    plan["plan"]["kind"] = "unitypackage_import_sequence"
    plan["plan"]["source"]["importQueue"] = [
        {
            "actualPackagePath": str(package),
            "role": "target",
            "order": 1,
            "expectedAssetPaths": [],
            "expectedAssetPathsComplete": True,
        }
    ]

    with pytest.raises(RuntimeError, match="every queued package"):
        _prepare(
            tmp_path,
            plan,
            {"packagePath": str(package), "projectPath": str(project)},
        )


@pytest.mark.parametrize("asset_suffix", [".prefab", ".mat"])
def test_nested_zip_and_loose_branches_are_prepared_and_execute_exactly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, asset_suffix: str) -> None:
    project = _project(tmp_path)
    bundle = tmp_path / "bundle.zip"
    asset_path = "Assets/Outfits/Dress" + asset_suffix
    nested_package = _unitypackage_bytes(asset_path, b"asset bytes")
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("x.unitypackage", nested_package)
    zip_plan = build_outfit_import_plan(
        bundle,
        project_path=project,
        selected_unitypackage="x.unitypackage",
        dependency_mode="selected_only",
    )
    prepared, _ = _prepare(
        tmp_path,
        zip_plan,
        {"packagePath": str(bundle), "projectPath": str(project)},
    )
    nested_call = build_prepared_execution_plan(prepared)[0]
    assert nested_call[0] == "vrc_import_unitypackage"
    assert nested_call[1]["expectedAssetPaths"] == [asset_path]
    assert "expectedSha256" not in nested_call[1]
    assert nested_call[1]["expectedAssetPaths"]
    temporary_package = Path(nested_call[1]["unityPackagePath"])
    assert not temporary_package.exists()

    monkeypatch.setattr(composition, "load_dashboard_settings", lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))

    start_arguments: dict = {}

    def invoke(_settings, tool, arguments, **_kwargs):
        if tool == "vrc_import_unitypackage" and "unityPackagePath" in arguments:
            assert Path(arguments["unityPackagePath"]).read_bytes() == nested_package
            start_arguments.update(arguments)
            return _pending_import(arguments)
        if tool == "vrc_import_unitypackage":
            return _completed_import(start_arguments)
        return backend_values.McpResult(0, "", "", {"ok": True})

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    result = _approved().execute(prepared)
    assert result["ok"] is True
    assert "nextTool" not in result and "nextAction" not in result
    assert result["importedPrefabCount"] == int(asset_suffix == ".prefab")
    assert result["importedMaterialCount"] == int(asset_suffix == ".mat")
    assert not temporary_package.exists()

    loose = tmp_path / "loose"
    loose.mkdir()
    (loose / "Dress.prefab").write_bytes(b"prefab")
    loose_plan = {"plan": {"readyToApply": True, "kind": "loose_prefab_copy", "projectPath": str(project), "targetFolder": "Assets/VRCForge/ImportedOutfits", "source": {"path": str(loose)}}}
    prepared, _ = _prepare(
        tmp_path,
        loose_plan,
        {"packagePath": str(loose), "projectPath": str(project)},
    )
    assert build_prepared_execution_plan(prepared)[0][0] == "vrc_refresh_asset_database"
    result = _approved().execute(prepared)
    assert result["ok"] is True
    assert result["importedPrefabCandidates"] == ["Assets/VRCForge/ImportedOutfits/Dress.prefab"]
    assert "nextTool" not in result
    assert (project / "Assets" / "VRCForge" / "ImportedOutfits" / "Dress.prefab").read_bytes() == b"prefab"


def test_nested_zip_prepares_exact_inventory_for_every_queued_package(tmp_path: Path) -> None:
    project = _project(tmp_path)
    bundle = tmp_path / "bundle.zip"
    support = _unitypackage_bytes("Assets/Outfits/Materials/Dress.mat", b"material")
    target = _unitypackage_bytes("Assets/Outfits/Dress.prefab", b"prefab")
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("Product/Dress_Materials.unitypackage", support)
        archive.writestr("Product/Dress.unitypackage", target)

    plan = build_outfit_import_plan(bundle, project_path=project)
    assert plan["plan"]["readyToApply"] is True
    prepared, preview = _prepare(
        tmp_path,
        plan,
        {"packagePath": str(bundle), "projectPath": str(project)},
    )
    from chat_display_projection import display_approval
    card = display_approval({"targetTool": "vrcforge_import_outfit_package", "status": "pending", "preview": preview})
    assert card["preview"]["plan"]["source"] == {"path": str(bundle), "selectedUnityPackage": "Product/Dress.unitypackage"}
    assert preview["importSummary"] == {
        "targetFolders": ["Assets/Outfits"], "fileCount": 2, "overwriteFiles": [], "codePayloadPaths": [],
    }
    imports = [
        arguments
        for tool, arguments in build_prepared_execution_plan(prepared)
        if tool == "vrc_import_unitypackage"
    ]

    assert [item["expectedAssetPaths"] for item in imports] == [
        ["Assets/Outfits/Materials/Dress.mat"],
        ["Assets/Outfits/Dress.prefab"],
    ]


def test_loose_post_copy_identity_failure_returns_partial_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    loose = tmp_path / "loose"
    loose.mkdir()
    (loose / "Dress.prefab").write_bytes(b"prefab")
    plan = {
        "plan": {
            "readyToApply": True,
            "kind": "loose_prefab_copy",
            "projectPath": str(project),
            "targetFolder": "Assets/VRCForge/ImportedOutfits",
            "source": {"path": str(loose)},
        }
    }
    prepared, _ = _prepare(
        tmp_path,
        plan,
        {"packagePath": str(loose), "projectPath": str(project)},
    )
    original_verify = import_jobs._verify_prepared_import_project_identity
    verify_calls = 0

    def fail_second(identity):
        nonlocal verify_calls
        verify_calls += 1
        if verify_calls == 2:
            raise RuntimeError("post-copy identity drift")
        return original_verify(identity)

    monkeypatch.setattr(
        import_jobs,
        "_verify_prepared_import_project_identity",
        fail_second,
    )
    monkeypatch.setattr(
        composition,
        "invoke_unity_mcp",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("refresh must not run")
        ),
    )

    result = _approved().execute(prepared)

    assert result["ok"] is False
    assert result["committed"] is True
    assert result["commitState"] == "partial"
    assert result["checkpointRecoveryRequired"] is True
    assert "post-copy identity drift" in result["error"]
    assert (
        project / "Assets/VRCForge/ImportedOutfits/Dress.prefab"
    ).read_bytes() == b"prefab"


@pytest.mark.parametrize("failure", ["copy_conflict", "source_changed", "refresh_removed_files", "refresh_transport_error"])
def test_loose_import_reports_each_missing_file_as_partial(tmp_path, monkeypatch, failure):
    from agent_tool_result_contract import normalize_agent_tool_result

    project = _project(tmp_path)
    loose = tmp_path / "loose"
    loose.mkdir()
    for name in ("A.txt", "B.cs", "Z.prefab"):
        (loose / name).write_text(name, encoding="utf-8")
    destination = "Assets/VRCForge/ImportedOutfits"
    target = project / destination
    target.mkdir(parents=True)
    prepared, _ = _prepare(tmp_path, {"plan": {
        "readyToApply": True, "kind": "loose_prefab_copy", "projectPath": str(project),
        "targetFolder": destination, "source": {"path": str(loose)},
    }}, {"packagePath": str(loose), "projectPath": str(project)})
    if failure == "copy_conflict":
        (target / "Z.prefab").write_text("foreign", encoding="utf-8")
    elif failure == "source_changed":
        (loose / "A.txt").unlink()
        (loose / "B.cs").unlink()
        (loose / "new.data").write_text("added after approval", encoding="utf-8")

    refresh_calls = []

    def refresh(*_args, **_kwargs):
        refresh_calls.append(True)
        (target / "A.txt").unlink(missing_ok=True)
        (target / "Z.prefab").unlink()
        if failure == "refresh_transport_error":
            raise RuntimeError("Unity disconnected during refresh.")
        return backend_values.McpResult(0, "", "", {"ok": True})

    monkeypatch.setattr(composition, "invoke_unity_mcp", refresh)
    result = _approved().execute(prepared)
    outcome = normalize_agent_tool_result(result, write=True, fallback_summary="Load outfit folder")

    assert result["ok"] is False and result["status"] == outcome["status"] == "partial", result
    missing = {row["assetPath"]: row["reason"] for row in result["notImportedFiles"]}
    if failure == "copy_conflict":
        assert refresh_calls == []
        assert result["copiedFiles"] == []
        assert result["committed"] is False
        assert set(missing) == {f"{destination}/{name}" for name in ("A.txt", "B.cs", "Z.prefab")}
        assert "appeared" in missing[f"{destination}/Z.prefab"]
        assert (target / "Z.prefab").read_text(encoding="utf-8") == "foreign"
        assert not (target / "A.txt").exists()
        assert not (target / "B.cs").exists()
    elif failure == "source_changed":
        assert refresh_calls == []
        assert result["copiedFiles"] == [] and result["committed"] is False
        assert set(missing) == {f"{destination}/{name}" for name in ("A.txt", "B.cs", "Z.prefab", "new.data")}
        assert all("missing" in missing[f"{destination}/{name}"] for name in ("A.txt", "B.cs"))
        assert "not approved" in missing[f"{destination}/new.data"]
        assert list(target.iterdir()) == []
    else:
        assert refresh_calls == [True]
        assert set(missing) == {f"{destination}/A.txt", f"{destination}/Z.prefab"}
        assert result["copiedFiles"] == [f"{destination}/B.cs"]
        assert result["unityCodeFiles"] == [{"assetPath": f"{destination}/B.cs", "unityAction": "compile"}]
        assert (target / "B.cs").read_text(encoding="utf-8") == "B.cs"


@pytest.mark.parametrize("pre_route", [False, True, "window_probe"])
def test_completed_import_refresh_failure_has_explicit_partial_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pre_route: bool | str
) -> None:
    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    prepared, _ = _prepare(
        tmp_path,
        _plan(project, package),
        {"packagePath": str(package), "projectPath": str(project)},
    )
    monkeypatch.setattr(
        composition,
        "load_dashboard_settings",
        lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30),
    )

    def invoke(_settings, tool, arguments, **_kwargs):
        if tool == "vrc_import_unitypackage":
            return _completed_import(arguments)
        if pre_route == "window_probe":
            import vrchat_blendshape_agent as agent
            from test_approved_unity_execution import _descriptor, _settings

            _descriptor(project)
            monkeypatch.setattr(agent, "probe_unity_reload_dialog", lambda _: {
                "unityProcessId": 2044, "probeError": {"message": "[WinError 1400] Invalid window handle."},
            })
            return agent.invoke_unity_mcp(_settings(project), tool, {})
        if pre_route:
            from vrchat_blendshape_agent import _unity_mcp_pre_route_error

            raise _unity_mcp_pre_route_error(
                "The execution target changed during domain reload.",
                cause_code="unity_core_starting",
                core_tool=tool,
                failure_phase="domain_reload",
            )
        return backend_values.McpResult(
            0, "", "", {"ok": False, "error": "refresh failed"}
        )

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    result = _approved().execute(prepared)
    assert result["ok"] is False
    assert result["committed"] is True
    assert result["commitState"] == "partial"
    assert result["checkpointRecoveryRequired"] is True
    assert result["failureLayer"] == "unity_asset_database_refresh"
    assert result["completedImportJobIds"] == [JOB_ID]
    if pre_route:
        assert result["remainingRefresh"] == {"projectPath": str(project), "importCount": 1, "materializationCount": 0}
    else:
        assert "remainingRefresh" not in result
    if pre_route == "window_probe":
        assert "1400" in result["why"]
        assert "list_windows" in result["next"]["instruction"]
        assert "processId=2044" in result["next"]["instruction"]
        assert result["diagnostics"]["editorBlocker"]["unityProcessId"] == 2044
    elif pre_route:
        assert result["errorCode"] == "unity_core_starting"
        assert result["diagnostics"]["sourceError"]["toolRoutingStarted"] is False
    else:
        assert result["error"] == "refresh failed"


def test_loose_texture_import_completed_refresh_without_compilation_is_not_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    loose = tmp_path / "textures"
    loose.mkdir()
    (loose / "Body.png").write_bytes(b"isolated texture fixture")
    prepared, _ = _prepare(tmp_path, {"plan": {
        "readyToApply": True, "kind": "loose_prefab_copy", "projectPath": str(project),
        "targetFolder": "Assets/VRCForge/ImportedOutfits", "source": {"path": str(loose)},
    }}, {"packagePath": str(loose), "projectPath": str(project)})
    monkeypatch.setattr(composition, "load_dashboard_settings",
                        lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    raw = {"job_id": JOB_ID, "status": "done", "after": {
        "is_compiling": False, "is_updating": False,
        "compile": {"isCompiling": False, "captureComplete": False,
                    "errorCount": 0, "source": "compilation_pipeline", "capturedAt": ""},
    }}
    monkeypatch.setattr(composition, "invoke_unity_mcp", lambda *_args, **_kwargs:
                        backend_values.McpResult(0, "", "", import_jobs.normalize_refresh_asset_database_outcome(raw)))
    result = _approved().execute(prepared)
    assert result["ok"] is True
    assert result["assetDatabaseRefresh"]["verification"]["state"] == "unknown"
    assert result.get("checkpointRecoveryRequired") is not True
    assert (project / "Assets/VRCForge/ImportedOutfits/Body.png").read_bytes() == b"isolated texture fixture"


def test_completed_import_forwards_the_distinct_refresh_resume_call(tmp_path, monkeypatch):
    project, package = _project(tmp_path), tmp_path / "Dress.unitypackage"
    package.write_bytes(b"package")
    prepared, _ = _prepare(tmp_path, _plan(project, package),
                           {"packagePath": str(package), "projectPath": str(project)})
    monkeypatch.setattr(composition, "load_dashboard_settings",
                        lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    refresh_id = "c" * 32
    next_action = {"tool": "vrcforge_get_refresh_asset_database_status",
                   "arguments": {"jobId": refresh_id, "projectPath": str(project)}}

    def invoke(_settings, tool, arguments, **_kwargs):
        if tool == "vrc_import_unitypackage":
            return _completed_import(arguments)
        assert tool == "vrc_refresh_asset_database"
        return backend_values.McpResult(0, "", "", {"ok": False, "status": "pending",
                            "job_id": refresh_id, "nextAction": next_action})

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    result = _approved().execute(prepared)
    assert result["completedImportJobIds"] == [JOB_ID]
    assert result["commitState"] == "partial"
    assert result["nextAction"] == next_action


@pytest.mark.parametrize("outcome", ["verified", "missing_readback", "old_core"])
def test_new_avatar_texture_import_requires_streaming_readback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    from unity_import_checkpoint import prepare_import_asset_checkpoint

    project = _project(tmp_path)
    loose = tmp_path / "textures"
    loose.mkdir()
    (loose / "Body.png").write_bytes(b"avatar texture fixture")
    (loose / "Icon.png").write_bytes(b"unselected icon fixture")
    target = "Assets/VRCForge/ImportedOutfits/Body.png"
    prepared, preview = _prepare(tmp_path, {"plan": {
        "readyToApply": True, "kind": "loose_prefab_copy", "projectPath": str(project),
        "targetFolder": "Assets/VRCForge/ImportedOutfits", "source": {"path": str(loose)},
    }}, {
        "packagePath": str(loose), "projectPath": str(project),
        "avatarTexturePaths": ["Body.png"],
    })
    assert preview["plan"]["avatarTextureAssets"] == [target]
    assert build_prepared_execution_plan(prepared)[0][1]["avatarTextureAssets"] == [target]
    checkpoint = prepare_import_asset_checkpoint(
        project, prepared, verify_project=import_jobs._verify_prepared_import_project_identity,
    )
    assert checkpoint["ok"] is True
    assert {target, target + ".meta"} <= set(checkpoint["assetFootprint"]["archiveAbsentFiles"])
    monkeypatch.setattr(composition, "load_dashboard_settings",
                        lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    rows = [{
        "assetPath": target, "mipmapEnabled": True,
        "streamingMipmaps": True, "mipmapCount": 10,
    }]
    raw = {"ok": True, "after": {"avatarTextureReadback": rows if outcome == "verified" else []}}
    monkeypatch.setattr(composition, "invoke_unity_mcp", lambda *_args, **_kwargs:
                        backend_values.McpResult(0, "", "", raw))
    result = _approved(supports_avatar_texture_refresh=outcome != "old_core").execute(prepared)
    assert result["ok"] is (outcome == "verified")
    if outcome == "verified":
        assert result["avatarTextureReadback"] == rows
        assert "nextTool" not in result
    elif outcome == "missing_readback":
        assert result["checkpointRecoveryRequired"] is True
        assert result["failureLayer"] == "unity_avatar_texture_readback"
        assert "nextTool" not in result
    else:
        assert result["failureLayer"] == "unity_avatar_texture_preflight"
        assert result["mutationStarted"] is False
        assert not (project / target).exists()


def test_preparer_rejects_reserved_and_handler_is_bound() -> None:
    with pytest.raises(RuntimeError, match="reserved"):
        composition.PREPARED_OUTFIT_IMPORT_PREPARER.prepare(
            {PREPARED_UNITY_EXECUTION_ARGUMENT_KEY: None},
            None,
        )
    handler = composition.AGENT_GATEWAY._write_handlers["vrcforge_import_outfit_package"]  # noqa: SLF001
    assert handler.risk_level == "medium"
    assert handler.risk_level_resolver is classify_prepared_outfit_import_risk
    assert handler.manual_approval_resolver is prepared_outfit_import_manual_confirmation_reason
    assert handler.request_preparer == composition.PREPARED_OUTFIT_IMPORT_PREPARER.prepare
    assert handler.handler == composition.PREPARED_OUTFIT_IMPORT_APPROVED_WRITE.execute
    assert handler.requires_approved_execution_context is True
    assert handler.approved_execution_plan_builder is build_prepared_execution_plan
    assert handler.verification_profile == "unity_asset_write_console"
    assert handler.verification_prepare_handler is None
    assert handler.verification_finalize_handler is checkpoint_io.finalize_persisted_scene_console_verification


def test_unitypackage_core_source_holds_read_handle_and_echoes_bound_identity() -> None:
    source = (runtime_paths.ROOT_DIR / "Assets" / "VRCForge" / "Editor" / "OutfitPackageImporter.cs").read_text(encoding="utf-8")
    assert "new FileStream(staged, FileMode.Open, FileAccess.Read, FileShare.Read)" in source
    assert "AssetDatabase.ImportPackage(staged" in source
    assert "expectedAssetPaths" in source
    assert "AssetDatabase.GetMainAssetTypeAtPath(assetPath)" in source
    assert "AssetDatabase.AssetPathToGUID(assetPath)" in source
    assert "OnImportCompleted" in source
    assert "ReadExpectedAssets(job.expectedAssetPaths)" in source
    assert "!job.startedForThisJob" in source
    assert "expectedEventPackageName = Path.GetFileNameWithoutExtension(packagePath)" in source
    assert "MatchesExpectedPackageEvent" not in source
    assert "importInvocationJobId = job.jobId" in source
    assert "importInvocationJobId = \"\"" in source
    assert "job.mutationStarted" in source
    assert "job.importEventPackageName = packageName" in source
    assert "string.Equals(job.importEventPackageName, packageName ??" in source
    assert "ActiveJobForEvent(packageName)" in source
    assert 'JobPollLane = "app_unitypackage_import_poll"' in (runtime_paths.ROOT_DIR / "Assets" / "VRCForge" / "Editor" / "OutfitPackageImporter.cs").read_text(encoding="utf-8")

def test_import_review_uses_prepared_destinations_and_card_keeps_one_inventory(tmp_path):
    from backend.approval.review import review_auto_approval
    from chat_display_projection import display_approval

    project = _project(tmp_path)
    folder = project / "Assets" / "Outfits"
    folder.mkdir()
    (folder / "Old.mat").touch()
    (folder / "Old.mat.meta").touch()
    (folder / "New.prefab.meta").touch()
    package = tmp_path / "PrivateSource.unitypackage"
    code = [f"Assets/Outfits/Editor{i:02}.cs" for i in range(34)] + ["Assets/Outfits/Plugin.DLL"]
    files = ["Assets/Outfits/Old.mat", "Assets/Outfits/New.prefab", *code,
             *(f"Assets/Outfits/Texture{i}.png" for i in range(100))]
    with tarfile.open(package, mode="w:gz") as archive:
        for index, name in enumerate(["Assets/Outfits", *files]):
            payload = ("asset.meta", b"folderAsset: yes\n") if not index else ("asset", b"data")
            for key, data in (("pathname", name.encode()), payload):
                member = tarfile.TarInfo(f"{index:04}/{key}")
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
    plan = build_outfit_import_plan(package, project_path=project)
    prepared, preview = _prepare(tmp_path, plan, {"packagePath": str(package), "projectPath": str(project)})
    record = {"targetTool": "vrcforge_import_outfit_package", "riskLevel": "high", "status": "pending",
              "taskContext": {"objective": "Import this outfit"}, "arguments": prepared, "preview": preview,
              "approvedUnityExecutionPlan": {"calls": build_prepared_execution_plan(prepared)}}
    prompts = []
    review_auto_approval(record, lambda p: prompts.append(p) or '{"decision":"manual"}')
    preview["priorTargetWrites"] = [{"status": "denied"}]
    review_auto_approval(record, lambda p: prompts.append(p) or '{"decision":"manual"}')
    assert prompts[0] == prompts[1]
    evidence = json.loads(prompts[0].splitlines()[-1])
    assert evidence == {
        "approvalId": "", "tool": record["targetTool"], "risk": "high", "userObjective": "Import this outfit",
        "importSummary": {"targetFolders": ["Assets/Outfits"], "fileCount": len(files),
                          "overwriteFiles": ["Assets/Outfits/New.prefab.meta", "Assets/Outfits/Old.mat",
                                             "Assets/Outfits/Old.mat.meta"],
                          "existingDirectoryCount": 1, "codePayloadPaths": code},
    }
    card = display_approval(record)
    assert card["preview"]["plan"]["expectedAssetPaths"] == sorted(["Assets/Outfits", *files], key=str.casefold)
    assert json.dumps(card).count("Texture99.png") == 1
    assert card["preview"]["plan"]["source"] == {"path": str(package)}
    assert "approvedUnityExecutionPlan" in record and "_vrcforge_prepared_unity_execution" in prepared
    assert "preview" not in display_approval({**record, "status": "applied"})


def test_loose_import_review_uses_prepared_copy_manifest(tmp_path):
    project = _project(tmp_path)
    loose = tmp_path / "loose"
    loose.mkdir()
    for name in ("Dress.prefab", "Plugin.dll", "Editor.cs"):
        (loose / name).touch()
    plan = {"plan": {"readyToApply": True, "kind": "loose_prefab_copy", "projectPath": str(project),
                     "targetFolder": "Assets/Loose", "source": {"path": str(loose)}}}
    _, preview = _prepare(tmp_path, plan, {"packagePath": str(loose), "projectPath": str(project)})
    from chat_display_projection import display_approval
    card = display_approval({"targetTool": "vrcforge_import_outfit_package", "status": "pending", "preview": preview})
    assert card["preview"]["plan"]["source"] == {"path": str(loose)}
    assert preview["importSummary"] == {
        "targetFolders": ["Assets/Loose"], "fileCount": 3, "overwriteFiles": [],
        "codePayloadPaths": ["Assets/Loose/Editor.cs", "Assets/Loose/Plugin.dll"],
    }


@pytest.mark.parametrize("extension", ["png", "JPG", "jpeg"])
def test_standalone_texture_uses_turn_grant_and_current_project(tmp_path, monkeypatch, extension):
    project = _project(tmp_path)
    source = _project(tmp_path / "source")
    image = source / "Assets" / f"Body.{extension}"
    image.write_bytes(b"selected")
    meta = image.with_name(image.name + ".meta")
    meta.write_bytes(b"guid: original")
    sibling = image.with_name("Other.png")
    sibling.write_bytes(b"other")
    args = {"packagePath": str(image), "projectPath": str(project),
            "targetFolder": "Assets/New/Textures", "avatarTexturePaths": [image.name]}
    scope = composition.AGENT_GATEWAY.turns.scope
    loop = SimpleNamespace(session_id="test", project_root=str(project))
    plan = composition.WARDROBE_OUTFIT_WORKFLOWS.plan_outfit_import
    with scope._bind_runtime_skill_scope(loop, subagent_read_roots=(str(project), str(image))):
        with pytest.raises(PermissionError):
            plan({**args, "packagePath": str(sibling)})
        with pytest.raises(PermissionError):
            plan({**args, "projectPath": str(source)})
        assert not plan({**args, "targetFolder": "../Assets"})["ok"]
        target = f"Assets/New/Textures/{image.name}"
        assert plan(args)["plan"]["expectedAssetPaths"] == [target]
        prepared, preview = composition.PREPARED_OUTFIT_IMPORT_PREPARER.prepare(args, None)
    assert not (project / "Assets/New").exists()
    assert preview["plan"]["avatarTextureAssets"] == [target]
    rows = [{"assetPath": target, "mipmapEnabled": True, "streamingMipmaps": True, "mipmapCount": 10}]
    monkeypatch.setattr(composition, "load_dashboard_settings",
                        lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    monkeypatch.setattr(composition, "invoke_unity_mcp", lambda *_args, **_kwargs:
                        backend_values.McpResult(0, "", "", {"ok": True, "after": {"avatarTextureReadback": rows}}))
    result = _approved().execute(prepared)
    assert result["ok"], result
    assert result["avatarTextureReadback"] == rows
    assert list((project / target).parent.iterdir()) == [project / target]
    assert (project / target).read_bytes() == image.read_bytes() == b"selected"
    assert meta.read_bytes() == b"guid: original"
