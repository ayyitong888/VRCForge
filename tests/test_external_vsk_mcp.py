from __future__ import annotations

from backend.host.settings import configure_paths
import json
import shutil
import zipfile
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Iterator

import pytest

from backend.tools.contracts import AgentGatewayError
from backend.host import composition
from backend.external.config import AgentGatewayConfig
from agent_mcp_2026 import PROTOCOL_VERSION


@contextmanager
def isolated_external_vsk_gateway(mode: str = "full") -> Iterator[Path]:
    gateway = composition.AGENT_GATEWAY
    original_config_path = gateway.external_config.path
    original_audit_dir = gateway.audit_dir
    with TemporaryDirectory(prefix="vrcforge-external-vsk-test-") as temp_dir:
        root = Path(temp_dir)
        configure_paths(gateway, root / "config" / "agent_gateway.json", root / "audit")
        gateway.external_config.save_config(
            AgentGatewayConfig(
                enabled=True,
                require_token=False,
                execution_mode=mode,
                roslyn_risk_acknowledged=mode == "roslyn_full_auto",
            )
        )
        try:
            yield root
        finally:
            configure_paths(gateway, original_config_path, original_audit_dir)


def write_test_skill(root: Path, name: str = "external-vsk-roundtrip") -> Path:
    skill_dir = root / "skills" / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "\n".join(
            [
                "---",
                f"name: {name}",
                "title: External VSK Roundtrip",
                "description: Exercise the external VSK package boundary.",
                "permission-mode: read_only",
                "risk-level: low",
                "allowed-tools:",
                "  - vrcforge_health",
                "entrypoint-tool: vrcforge_health",
                "---",
                "",
                "Use this temporary Skill only for the isolated VSK roundtrip test.",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return skill_dir


def tool_map(layer: str) -> dict[str, dict[str, object]]:
    return {
        str(tool["name"]): tool
        for tool in composition.AGENT_GATEWAY.build_external_mcp_tools(
            layer,
            tool_blocks=["skills/vsk"],
        )
    }


def test_external_vsk_block_lazily_exposes_preview_write_import_and_state_tools() -> None:
    with isolated_external_vsk_gateway():
        planning = tool_map("planning")
        execution = tool_map("execution")
        assert set(planning) == {
            "vrcforge_compare_skill_versions",
            "vrcforge_preflight_skill_package",
            "vrcforge_preview_path_to_skill",
            "vrcforge_list_user_unity_tools",
        }
        assert set(execution) == {
            "vrcforge_compare_skill_versions",
            "vrcforge_preflight_skill_package",
            "vrcforge_preview_path_to_skill",
            "vrcforge_list_user_unity_tools",
            "vrcforge_install_user_unity_tools",
            "vrcforge_invoke_user_unity_tool",
            "vrcforge_import_skill_package",
            "vrcforge_save_personal_skill_fusion",
            "vrcforge_rollback_personal_skill_version",
            "vrcforge_export_skill_package",
            "vrcforge_set_skill_package_enabled",
            "vrcforge_write_path_to_skill",
        }

        export_schema = execution["vrcforge_export_skill_package"]["inputSchema"]
        assert export_schema["additionalProperties"] is False
        assert "privateKeyPath" in export_schema["properties"]
        assert "privateKeyPem" not in export_schema["properties"]
        rollback_schema = execution["vrcforge_rollback_personal_skill_version"]["inputSchema"]
        assert set(rollback_schema["required"]) == {"skillId", "packageVersion", "outputPath"}
        assert "allowDowngrade" not in rollback_schema["properties"]
        assert "devMode" not in rollback_schema["properties"]
        compare_schema = execution["vrcforge_compare_skill_versions"]["inputSchema"]
        assert set(compare_schema["required"]) == {"userSkillName"}
        assert {"packageId", "baseVersion"} <= set(compare_schema["properties"])
        fusion_schema = execution["vrcforge_save_personal_skill_fusion"]["inputSchema"]
        assert {"userSkillName", "userModifiedDigest", "captureMode"} <= set(fusion_schema["properties"])
        assert fusion_schema["properties"]["captureMode"]["enum"] == ["task"]
        assert "confirmed" not in fusion_schema["properties"]
        state_schema = execution["vrcforge_set_skill_package_enabled"]["inputSchema"]
        assert set(state_schema["required"]) == {"skillPackageId", "enabled"}
        assert "syncProjectedSkill" not in state_schema["properties"]

        index = composition.AGENT_GATEWAY.external_catalog.external_mcp_tool_block_index(
            {"block": "skills/vsk"}
        )
        assert index["selectedBlock"] == "skills/vsk"
        assert index["children"][0]["block"] == "skills"
        leaf = index["children"][0]["children"][0]
        assert leaf["block"] == "skills/vsk"
        assert set(leaf["toolNames"]) == set(execution)
        assert all(
            item["_meta"]["toolBlock"] == "skills/vsk"
            for item in composition.AGENT_GATEWAY.build_external_mcp_tools(
                "execution", tool_blocks=["skills/vsk"]
            )
        )


def test_external_vsk_export_rejects_inline_keys_and_existing_outputs_without_writing() -> None:
    from agent_tool_result_contract import normalize_agent_tool_result

    with isolated_external_vsk_gateway() as root:
        write_test_skill(root)
        output = root / "blocked.vsk"
        inline = composition.AGENT_GATEWAY.external_tools.call_external_mcp_tool(
            "vrcforge_export_skill_package",
            {
                "skillName": "external-vsk-roundtrip",
                "outputPath": str(output),
                "release": True,
                "privateKeyPem": "-----BEGIN PRIVATE KEY-----\nnot-a-key\n-----END PRIVATE KEY-----",
            },
        )
        assert inline["status"] == "not_executed"
        assert inline["errorCode"] == "external_tool_arguments_invalid"
        blocked_input = normalize_agent_tool_result(inline, fallback_summary="Export", write=True)
        assert blocked_input["mutationStarted"] is False
        assert blocked_input["persistenceState"] == "not_started"
        assert not output.exists()

        output.write_text("keep", encoding="utf-8")
        existing = composition.AGENT_GATEWAY.external_tools.call_external_mcp_tool(
            "vrcforge_export_skill_package",
            {
                "skillName": "external-vsk-roundtrip",
                "outputPath": str(output),
            },
        )
        assert existing["status"] == "not_executed"
        assert existing["errorDetails"]["errorCode"] == "vsk_output_exists"
        assert existing["outcome"]["mutationStarted"] is False
        assert existing["outcome"]["persistenceState"] == "not_started"
        assert output.read_text(encoding="utf-8") == "keep"

        release_output = root / "release.vsk"
        key_path = root / "release-key.pem"
        key_path.write_bytes(
            composition.SKILL_PACKAGES.skill_package_service().generate_signing_keypair().private_key_pem
        )
        released = composition.AGENT_GATEWAY.external_tools.call_external_mcp_tool(
            "vrcforge_export_skill_package",
            {
                "skillName": "external-vsk-roundtrip",
                "outputPath": str(release_output),
                "release": True,
                "privateKeyPath": str(key_path),
            },
        )
        assert released["status"] == "done"
        assert released["result"]["exported"]["signature_status"] == "signed"
        assert release_output.is_file()


def test_external_vsk_export_missing_user_skill_is_truthful_pre_route_rejection() -> None:
    with isolated_external_vsk_gateway() as root:
        output = root / "missing-user-skill.vsk"

        rejected = composition.AGENT_GATEWAY.external_tools.call_external_mcp_tool(
            "vrcforge_export_skill_package",
            {
                "skillName": "missing-user-skill",
                "outputPath": str(output),
            },
        )

        assert rejected["status"] == "not_executed"
        assert rejected["error"] == "User skill was not found: missing-user-skill"
        assert rejected["result"] is None
        assert rejected["errorDetails"]["errorCode"] == "vsk_user_skill_not_found"
        assert rejected["errorDetails"]["failureLayer"] == "pre_route"
        assert rejected["errorDetails"]["failurePhase"] == "user_skill_lookup"
        assert rejected["errorDetails"]["toolRoutingStarted"] is False
        assert rejected["errorDetails"]["mutationStarted"] is False
        assert rejected["errorDetails"]["committed"] is False
        assert rejected["errorDetails"]["mutationStarted"] is False
        assert rejected["writeFailure"]["mutationStarted"] is False
        assert rejected["writeFailure"]["committed"] is False
        assert rejected["writeFailure"]["mutationStarted"] is False
        assert not output.exists()


def test_external_vsk_dev_export_preflight_import_roundtrip_preserves_handler_results() -> None:
    with isolated_external_vsk_gateway() as root:
        write_test_skill(root)
        output = root / "roundtrip.vsk"

        exported = composition.AGENT_GATEWAY.external_tools.call_external_mcp_tool(
            "vrcforge_export_skill_package",
            {
                "skillName": "external-vsk-roundtrip",
                "outputPath": str(output),
            },
        )
        assert exported["status"] == "done"
        assert exported["result"]["ok"] is True
        assert Path(exported["result"]["exported"]["package_path"]) == output
        assert output.is_file()

        preflight = composition.AGENT_GATEWAY.external_tools.call_external_mcp_tool(
            "vrcforge_preflight_skill_package",
            {"packagePath": str(output)},
        )
        assert preflight["status"] == "ok"
        assert preflight["result"]["ok"] is True
        package_id = preflight["result"]["preview"]["manifest"]["id"]

        imported = composition.AGENT_GATEWAY.external_tools.call_external_mcp_tool(
            "vrcforge_import_skill_package",
            {
                "packagePath": str(output),
                "source": "external-vsk-blackbox-roundtrip",
                "projectToUserSkills": False,
            },
        )
        assert imported["status"] == "done"
        assert imported["result"]["ok"] is True
        assert imported["result"]["projectedSkill"] is None
        installed_path = Path(imported["result"]["imported"]["installed_path"])
        assert installed_path.is_dir()
        assert installed_path.joinpath("SKILL.md").is_file()

        registry_path = root / "skill-packages" / "registry.json"
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        assert registry["skills"][package_id]["id"] == package_id


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
def test_agent_can_compare_upgraded_official_and_save_confirmed_personal_fusion(mode: str) -> None:
    from tests.external_mcp_approval_support import review_external_proposal
    from tests.skill_evolution_support import export_official_skill

    with isolated_external_vsk_gateway(mode) as root:
        gateway = composition.AGENT_GATEWAY

        def write(tool, arguments, *, personal=False):
            call = gateway.external_tools.call_external_mcp_tool
            result = call(tool, arguments)
            if mode == "roslyn_full_auto":
                assert result["status"] == "done" and "confirmation" not in result, result
            elif personal or result["status"] == "awaiting_approval":
                assert result["status"] == "awaiting_approval" and result["reason"], result
                if personal:
                    assert not Path(arguments["outputPath"]).exists()
                confirmation = review_external_proposal(gateway, result)
                result = call(tool, {**arguments, "confirmation": confirmation})
            return result

        service = composition.SKILL_PACKAGES.skill_package_service()
        key_pair = service.generate_signing_keypair()
        service.designate_official_signer(
            key_pair.fingerprint, reason="isolated fusion integration test",
        )
        package_id = "community.examples.read-only-avatar-audit"
        skill_name = "read-only-avatar-audit"
        previous_body = "Previous official guidance for the old release."
        first = export_official_skill(root, service, key_pair.private_key_pem, "1.0.0", previous_body)
        old_import = write(
            "vrcforge_import_skill_package",
            {"packagePath": str(first), "source": "fusion-old-official"},
        )
        assert old_import["status"] == "done"

        projected = root / "skills" / skill_name / "SKILL.md"
        user_change = "User's explicitly chosen guidance must survive the update."
        projected.write_text(
            projected.read_text(encoding="utf-8") + "\n" + user_change + "\n",
            encoding="utf-8",
        )
        latest_body = "New official guidance for the upgraded release."
        latest = export_official_skill(root, service, key_pair.private_key_pem, "1.1.0", latest_body)
        upgraded = write(
            "vrcforge_import_skill_package",
            {"packagePath": str(latest), "source": "fusion-new-official"},
        )
        assert upgraded["status"] == "done", upgraded
        assert user_change in projected.read_text(encoding="utf-8")

        comparison_result = gateway.external_tools.call_external_mcp_tool(
            "vrcforge_compare_skill_versions",
            {"packageId": package_id, "baseVersion": "1.0.0", "userSkillName": skill_name},
        )
        assert comparison_result["status"] == "ok"
        comparison = comparison_result["result"]
        assert comparison["complete"] is True, comparison
        assert comparison["missing"] == []
        assert comparison["sources"]["previousOfficial"]["instructions"] == previous_body
        assert user_change in comparison["sources"]["userModified"]["instructions"]
        assert comparison["sources"]["userModified"]["modified"] is True
        assert comparison["sources"]["newOfficial"]["instructions"] == latest_body
        # The projection retains its true base version even when the archive loses the entrypoint.
        original = service.skill_store / package_id / "versions" / "1.0.0" / "SKILL.md"
        unavailable = original.rename(root / "held-back-archive.md")
        try:
            missing_base = gateway.external_tools.call_external_mcp_tool(
                "vrcforge_compare_skill_versions", {"userSkillName": skill_name},
            )["result"]
        finally:
            unavailable.rename(original)
        assert missing_base["complete"] is False
        assert missing_base["baseVersion"] == "1.0.0"
        assert missing_base["missing"] == ["previousOfficial"]
        assert missing_base["sources"]["previousOfficial"]["available"] is False
        assert user_change in missing_base["sources"]["userModified"]["instructions"]
        assert missing_base["sources"]["newOfficial"]["instructions"] == latest_body

        output = root / "personal-fusion.vsk"
        fusion = {
            "packageId": package_id,
            "baseVersion": "1.0.0",
            "mergedVersion": "1.1.0",
            "sourceSkillName": skill_name,
            "skillId": "read-only-avatar-audit-personal",
            "title": "Personal Avatar Audit",
            "description": "User-reviewed fusion of a verified official Skill and explicit edits.",
            "instructions": (
                "Keep the user's explicit preservation rule: " + user_change + "\r\n"
                "For this release, follow the updated official check: " + latest_body
            ),
            "userModifiedDigest": comparison["sources"]["userModified"]["projectionDigest"],
            "outputPath": str(output),
        }
        saved = write("vrcforge_save_personal_skill_fusion", fusion, personal=True)
        assert saved["status"] == "done"
        assert output.is_file()
        assert saved["result"]["official"] is False
        assert saved["result"]["derivedFrom"] == {
            "packageId": package_id, "baseVersion": "1.0.0", "mergedVersion": "1.1.0",
        }
        assert saved["result"]["rollback"]["availableVersions"] == ["1.0.0"]
        personal_package = service.list_installed(
            package_ids={"personal.read-only-avatar-audit-personal"},
        )[0]
        assert personal_package["official"] is False
        assert personal_package["verified"] is False
        assert personal_package["signature_status"] == "dev"

        installed = gateway.external_tools.call_external_mcp_tool(
            "vrcforge_read_installed_skill",
            {"name": "read-only-avatar-audit-personal"},
        )
        user_skills = gateway.external_tools.call_external_mcp_tool(
            "vrcforge_list_installed_skills", {"includeDisabled": True},
        )
        personal_skill = next(
            row for row in user_skills.get("result", {}).get("skills", [])
            if row.get("name") == "read-only-avatar-audit-personal"
        )
        assert installed["status"] == "ok", {
            "installed": installed,
            "personalSkill": {
                key: personal_skill.get(key)
                for key in ("enabled", "available", "availabilityReasons", "validation", "loadError")
            },
        }
        assert latest_body in installed["result"]["instructions"]
        assert user_change in installed["result"]["instructions"]
        assert previous_body not in installed["result"]["instructions"]
        assert installed["result"]["instructions"].splitlines() == fusion["instructions"].splitlines()
        exported = gateway.external_tools.call_external_mcp_tool(
            "vrcforge_preflight_skill_package",
            {"packagePath": str(output)},
        )
        assert exported["status"] == "ok"
        exported_manifest = exported["result"]["preview"]["manifest"]
        assert exported_manifest["derivedFrom"] == saved["result"]["derivedFrom"]
        assert "official" not in exported_manifest

        newer_body = "Second official upgrade guidance."
        personal_change = "The personal workflow keeps its selected review order."
        personal_projection = root / "skills" / "read-only-avatar-audit-personal" / "SKILL.md"
        personal_projection.write_text(
            personal_projection.read_text(encoding="utf-8") + "\n" + personal_change + "\n",
            encoding="utf-8",
        )
        newest = export_official_skill(root, service, key_pair.private_key_pem, "1.2.0", newer_body)
        newest_import = write(
            "vrcforge_import_skill_package",
            {"packagePath": str(newest), "source": "fusion-second-official-upgrade"},
        )
        assert newest_import["status"] == "done", newest_import
        second_comparison = gateway.external_tools.call_external_mcp_tool(
            "vrcforge_compare_skill_versions",
            {
                "packageId": package_id,
                "baseVersion": "1.1.0",
                "userSkillName": "read-only-avatar-audit-personal",
            },
        )["result"]
        second_output = root / "personal-fusion-v1.2.vsk"
        second_fusion = {
            **fusion,
            "baseVersion": "1.1.0",
            "userSkillName": "read-only-avatar-audit-personal",
            "mergedVersion": "1.2.0",
            "instructions": "Preserve the user's explicit rule: " + user_change
            + "\n" + personal_change + "\nUse the latest release update: " + newer_body,
            "userModifiedDigest": second_comparison["sources"]["userModified"]["projectionDigest"],
            "outputPath": str(second_output),
        }
        second_saved = write("vrcforge_save_personal_skill_fusion", second_fusion, personal=True)
        assert second_saved["status"] == "done", second_saved
        assert second_saved["result"]["rollback"]["availableVersions"] == ["1.0.0", "1.0.1"]
        re_fused = gateway.external_tools.call_external_mcp_tool(
            "vrcforge_read_installed_skill",
            {"name": "read-only-avatar-audit-personal"},
        )
        assert re_fused["status"] == "ok"
        assert personal_change in re_fused["result"]["instructions"]

        rollback_params = {
            "skillId": "read-only-avatar-audit-personal",
            "packageVersion": saved["result"]["readback"]["version"],
            "outputPath": str(root / "personal-fusion-rollback.vsk"),
        }
        rollback = write("vrcforge_rollback_personal_skill_version", rollback_params, personal=True)
        assert rollback["status"] == "done", rollback
        assert rollback["result"]["restoredVersion"] == "1.0.0"
        assert rollback["result"]["installedVersion"] == "1.0.2"
        with zipfile.ZipFile(rollback_params["outputPath"]) as archive:
            rolled_back_manifest = json.loads(archive.read("manifest.json"))
            assert rolled_back_manifest["version"] == "1.0.2"
            assert archive.read("references/audit-method.md").decode("utf-8").replace("\r\n", "\n") == (
                "Read only: " + latest_body + "\n"
            )
        restored = gateway.external_tools.call_external_mcp_tool(
            "vrcforge_read_installed_skill",
            {"name": "read-only-avatar-audit-personal"},
        )
        assert restored["status"] == "ok"
        assert newer_body not in restored["result"]["instructions"]
        assert latest_body in restored["result"]["instructions"]
        assert user_change in restored["result"]["instructions"]

        reexport_path = root / "personal-fusion-reexport.vsk"
        reexported = write(
            "vrcforge_export_skill_package",
            {
                "skillName": "read-only-avatar-audit-personal",
                "outputPath": str(reexport_path),
            },
        )
        assert reexported["status"] == "done", reexported
        assert reexport_path.is_file()
        reexport_preflight = gateway.external_tools.call_external_mcp_tool(
            "vrcforge_preflight_skill_package",
            {"packagePath": str(reexport_path)},
        )
        assert reexport_preflight["status"] == "ok", reexport_preflight
        assert reexport_preflight["result"]["preview"]["manifest"]["derivedFrom"] == (
            saved["result"]["derivedFrom"]
        )

        task_capture_output = root / "task-capture.vsk"
        task_capture = {
            "packageId": package_id,
            "baseVersion": "1.2.0",
            "mergedVersion": "1.2.0",
            "sourceSkillName": skill_name,
            "skillId": "task-learned-avatar-audit",
            "title": "Task Learned Audit",
            "description": "An explicit reusable lesson from a completed isolated task.",
            "instructions": "For a completed audit, preserve the user's exact intended output format before drafting the checklist.",
            "captureMode": "task",
            "outputPath": str(task_capture_output),
        }
        task_saved = write("vrcforge_save_personal_skill_fusion", task_capture, personal=True)
        assert task_saved["status"] == "done", task_saved
        assert task_saved["result"]["official"] is False
        assert task_saved["result"]["derivedFrom"] == {
            "packageId": package_id, "baseVersion": "1.2.0", "mergedVersion": "1.2.0",
        }
        assert task_capture_output.is_file()
        captured = gateway.external_tools.call_external_mcp_tool(
            "vrcforge_read_installed_skill",
            {"name": "task-learned-avatar-audit"},
        )
        assert captured["status"] == "ok"
        assert captured["result"]["instructions"] == task_capture["instructions"]
        with zipfile.ZipFile(task_capture_output) as archive:
            assert archive.read("references/audit-method.md").decode("utf-8").replace("\r\n", "\n") == (
                "Read only: " + newer_body + "\n"
            )


@pytest.mark.parametrize("scenario", ["saved", "task", "support"])
def test_next_upgrade_respects_saved_personal_version_and_unreviewed_edits(scenario):
    from tests.skill_evolution_support import export_official_skill

    with isolated_external_vsk_gateway() as root:
        packages = composition.SKILL_PACKAGES
        service = packages.skill_package_service()
        pair = service.generate_signing_keypair()
        service.designate_official_signer(pair.fingerprint, reason="isolated re-merge test")
        package = "community.examples.read-only-avatar-audit"
        name = "read-only-avatar-audit"

        def upgrade(version):
            path = export_official_skill(root, service, pair.private_key_pem, version, "Official " + version)
            packages.controller.import_package({"packagePath": str(path)})

        upgrade("1.0.0")
        initial = {"packageId": package, "sourceSkillName": name, "skillId": "my-audit",
                   "baseVersion": "1.0.0", "mergedVersion": "1.0.0", "captureMode": "task",
                   "instructions": "My selected audit order.", "outputPath": str(root / "first.vsk")}
        packages.save_personal_fusion_sync(initial)
        upgrade("1.1.0")
        personal = root / "skills" / "my-audit"
        target = personal / ("references/guide.md" if scenario == "support" else "SKILL.md")
        if scenario != "saved":
            target.write_text(target.read_text(encoding="utf-8") + "\nPreserve this local edit.\n", encoding="utf-8")
        before = target.read_bytes()
        compared = packages.compare_skill_versions_sync({"userSkillName": "my-audit"})
        assert compared["packageId"] == package and compared["baseVersion"] == "1.0.0"
        assert compared["sourceSkillName"] == name and compared["mergedVersion"] == "1.1.0"
        user = compared["sources"]["userModified"]
        assert compared["complete"] and user["instructions"].startswith(initial["instructions"])
        output = root / "second.vsk"
        request = {**initial, "mergedVersion": "1.1.0", "userSkillName": "my-audit",
                   "userModifiedDigest": user["projectionDigest"], "outputPath": str(output),
                   "instructions": initial["instructions"] + "\nOfficial 1.1.0"}
        if scenario != "task":
            request.pop("captureMode")
        if scenario == "saved":
            assert user["modified"]
            saved = packages.save_personal_fusion_sync(request)
            assert saved["derivedFrom"]["mergedVersion"] == "1.1.0"
            assert request["instructions"] in target.read_text(encoding="utf-8")
        else:
            with pytest.raises(AgentGatewayError, match="edits"):
                packages.save_personal_fusion_sync(request)
            assert target.read_bytes() == before
            assert not output.exists()


def test_external_vsk_roundtrip_crosses_stdio_and_reads_back_an_isolated_import(monkeypatch) -> None:
    from tools import vrcforge_agent_mcp_stdio as stdio

    gateway = composition.AGENT_GATEWAY

    class IsolatedBridge:
        def preflight(self) -> dict[str, object]:
            return {"runtimeOnline": True}

        def manifest(self, layer: str, tool_blocks: list[str], tool_names: list[str] | None = None) -> dict[str, object]:
            return {
                "tools": gateway.build_external_mcp_tools(
                    layer,
                    tool_blocks=tool_blocks,
                )
            }

        def call_tool(
            self,
            tool_name: str,
            arguments: dict[str, object],
            **_kwargs: object,
        ) -> dict[str, object]:
            return gateway.external_tools.call_external_mcp_tool(tool_name, arguments)

    captured: dict[str, object] = {}
    monkeypatch.setattr(
        stdio,
        "run_stdio_loop",
        lambda router: captured.setdefault("router", router),
    )

    with isolated_external_vsk_gateway() as root:
        write_test_skill(root)
        package_path = root / "external-roundtrip.vsk"
        stdio.run_stdio_server(
            IsolatedBridge(),
            protocol_profile="vrcforge-2026",
            exposure_layer="execution",
        )
        router = captured["router"]
        meta = {
            "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {
                "name": "external-vsk-blackbox-test",
                "version": "1",
            },
        }

        def call(request_id: int, name: str, arguments: dict[str, object]) -> dict[str, object]:
            response, status = router.handle(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "tools/call",
                    "params": {"_meta": meta, "name": name, "arguments": arguments},
                }
            )
            assert status == 200
            return response["result"]["structuredContent"]

        loaded = call(1, "vrcforge_load_tool_block", {"block": "skills/vsk", "toolNames": [
            "vrcforge_export_skill_package", "vrcforge_preflight_skill_package", "vrcforge_import_skill_package",
        ]})
        assert loaded["loadedBlocks"] == ["core", "project_environment/files"]
        assert loaded["block"] == "project_environment/files"
        assert loaded["activation"]["blocks"] == ["project_environment/files"]

        exported = call(
            2,
            "vrcforge_export_skill_package",
            {
                "skillName": "external-vsk-roundtrip",
                "outputPath": str(package_path),
            },
        )
        assert exported["status"] == "done"
        assert package_path.is_file()

        importer_root = root / "isolated-importer"
        configure_paths(gateway,
            importer_root / "config" / "agent_gateway.json",
            importer_root / "audit",
        )
        gateway.external_config.save_config(
            AgentGatewayConfig(
                enabled=True,
                require_token=False,
                execution_mode="full",
            )
        )

        preflight = call(
            3,
            "vrcforge_preflight_skill_package",
            {"packagePath": str(package_path)},
        )
        assert preflight["status"] == "ok"
        package_id = preflight["result"]["preview"]["manifest"]["id"]

        imported = call(
            4,
            "vrcforge_import_skill_package",
            {
                "packagePath": str(package_path),
                "source": "external-vsk-blackbox-roundtrip",
                "projectToUserSkills": False,
            },
        )
        assert imported["status"] == "done"
        installed_path = Path(imported["result"]["imported"]["installed_path"])
        assert installed_path.is_relative_to(importer_root)
        assert installed_path.joinpath("SKILL.md").is_file()

        registry_path = importer_root / "skill-packages" / "registry.json"
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        assert registry["skills"][package_id]["id"] == package_id
