from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.unity import editor as unity_editor
from backend.host.gateway import AgentGateway


def test_component_recovery_reads_the_core_property_value(monkeypatch, tmp_path):
    from backend.host import composition as server

    hint = {"gameObjectPath": "Avatar/Tail", "componentType": "UnityEngine.SkinnedMeshRenderer",
            "componentIndex": 0, "propertyPath": "enabled", "value": False}
    recovery = {"projectRoot": str(tmp_path), "targetTool": "vrcforge_set_property", "readbackHint": hint}
    monkeypatch.setattr(type(server.UNITY_STATUS), "build_unity_status_snapshot", lambda self, **_: {"connected": True})
    receipt = {"ok": True, "propertyPath": "enabled", "propertyValue": False, "valueIncomplete": False}
    monkeypatch.setattr(unity_editor, "read_component_property_sync", lambda _: receipt)
    assert server.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback(recovery)["status"] == "done"
    receipt["propertyValue"] = True
    assert server.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback(recovery)["status"] == "unknown"
    receipt.pop("propertyValue")
    hint["value"] = None
    assert server.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback(recovery)["status"] == "unknown"


def create_unity_project(root: Path) -> Path:
    project = root / "UnityProject"
    (project / "Assets").mkdir(parents=True)
    (project / "Packages").mkdir()
    (project / "ProjectSettings").mkdir()
    (project / "Assets" / "existing.txt").write_text("before", encoding="utf-8")
    (project / "Packages" / "manifest.json").write_text("{}", encoding="utf-8")
    (project / "ProjectSettings" / "ProjectVersion.txt").write_text(
        "m_EditorVersion: 2022.3",
        encoding="utf-8",
    )
    return project


class InterruptedApplyRecoveryTests(unittest.TestCase):
    def test_failed_write_creates_blocking_recovery_and_restore_clears_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = create_unity_project(root)
            gateway = AgentGateway(root / "config" / "agent_gateway.json", root / "audit")
            gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
            successful_calls: list[dict] = []

            def failing_write(args: dict) -> dict:
                project_root = Path(args["projectRoot"])
                (project_root / "Assets" / "generated-before-fail.txt").write_text("generated", encoding="utf-8")
                raise RuntimeError("Unity MCP disconnected after checkpoint")

            def successful_write(args: dict) -> dict:
                successful_calls.append(args)
                path = Path(args["projectRoot"], "Assets", "after-recovery.txt")
                path.write_text("ok", encoding="utf-8")
                return {"committed": True, "persistedReadback": True, "readback": {"value": path.read_text()}}

            gateway.approval_transactions.register_write_handler("vrcforge_test_failing_write", "Failing write", "high", failing_write)
            gateway.approval_transactions.register_write_handler("vrcforge_test_successful_write", "Successful write", "high", successful_write)

            request = gateway.approval_transactions.create_apply_request(
                {
                    "target_tool": "vrcforge_test_failing_write",
                    "arguments": {"projectRoot": str(project)},
                }
            )
            approval_id = request["approval"]["id"]
            gateway.approval_transactions.approve(approval_id)
            applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})

            self.assertEqual(applied["status"], "unknown")
            self.assertIn("disconnected", applied["why"])
            checkpoint_id = applied["checkpoint"]["id"]
            recoveries = gateway.checkpoint_recovery.list_interrupted_apply_recoveries()
            self.assertFalse(recoveries["blockingWrites"])
            self.assertEqual(recoveries["activeCount"], 1)
            recovery = recoveries["recoveries"][0]
            self.assertEqual(recovery["status"], "unknown")
            self.assertEqual(recovery["checkpointId"], checkpoint_id)
            self.assertTrue(applied["executionId"].startswith("exec_"))
            self.assertEqual(applied["outcome"]["executionId"], applied["executionId"])
            self.assertEqual(recovery["executionId"], applied["executionId"])
            self.assertEqual(applied["outcome"]["checkpointId"], checkpoint_id)
            self.assertEqual(applied["outcome"]["status"], "unknown")
            self.assertIn("read", str(applied["next"]).lower())

            preview = gateway.checkpoint_recovery.preview_interrupted_apply_recovery({"recoveryId": recovery["id"]})
            self.assertTrue(preview["ok"])
            self.assertTrue(preview["checkpointPreview"]["ok"])

            bundle = gateway.checkpoint_recovery.export_interrupted_apply_incident_bundle({"recoveryId": recovery["id"]})
            self.assertTrue(bundle["ok"])
            self.assertTrue(Path(bundle["path"]).is_file())

            restored = gateway.checkpoint_recovery.restore_checkpoint({"checkpointId": checkpoint_id, "preview": False})
            self.assertTrue(restored["ok"])
            self.assertIn("resolvedApplyRecoveries", restored)
            self.assertFalse((project / "Assets" / "generated-before-fail.txt").exists())
            self.assertFalse(gateway.checkpoint_recovery.list_interrupted_apply_recoveries()["blockingWrites"])

            unblocked_request = gateway.approval_transactions.create_apply_request(
                {
                    "target_tool": "vrcforge_test_successful_write",
                    "arguments": {"projectRoot": str(project)},
                }
            )
            unblocked_id = unblocked_request["approval"]["id"]
            gateway.approval_transactions.approve(unblocked_id)
            unblocked = gateway.approval_transactions.apply_approved({"approval_id": unblocked_id})
            self.assertEqual(unblocked["status"], "done")
            self.assertEqual(len(successful_calls), 1)

    def test_applying_recovery_survives_restart_and_can_be_manually_resolved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = create_unity_project(root)
            first_gateway = AgentGateway(root / "config" / "agent_gateway.json", root / "audit")
            first_gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
            approval = {"id": "approval-crash", "targetTool": "vrcforge_test_hanging_write", "riskLevel": "high"}
            arguments = {"projectRoot": str(project)}
            checkpoint = first_gateway.approval_transactions._create_pre_write_checkpoint(approval, arguments)
            self.assertIsNotNone(checkpoint)
            self.assertTrue(checkpoint["ok"])
            recovery = first_gateway.approval_transactions._start_apply_recovery(approval, arguments, checkpoint)

            restarted_gateway = AgentGateway(root / "config" / "agent_gateway.json", root / "audit")
            calls: list[dict] = []
            def write_after_restart(args):
                calls.append(args)
                path = project / "Assets" / "after.txt"
                path.write_text("after restart")
                return {"committed": True, "persistedReadback": True, "readback": {"value": path.read_text()}}

            restarted_gateway.approval_transactions.register_write_handler(
                "vrcforge_test_after_restart",
                "Write after restart",
                "high",
                write_after_restart,
            )
            restarted_gateway.approval_transactions.register_write_handler(
                "vrcforge_resolve_interrupted_apply_recovery",
                "Resolve recovery",
                "medium",
                lambda args: restarted_gateway.checkpoint_recovery.resolve_interrupted_apply_recovery(args),
            )

            recoveries = restarted_gateway.checkpoint_recovery.list_interrupted_apply_recoveries()
            self.assertFalse(recoveries["blockingWrites"])
            self.assertEqual(recoveries["recoveries"][0]["id"], recovery["id"])
            self.assertEqual(recoveries["recoveries"][0]["status"], "applying")

            request = restarted_gateway.approval_transactions.create_apply_request(
                {
                    "target_tool": "vrcforge_test_after_restart",
                    "arguments": {"projectRoot": str(project)},
                }
            )
            approval_id = request["approval"]["id"]
            restarted_gateway.approval_transactions.approve(approval_id)
            unblocked = restarted_gateway.approval_transactions.apply_approved({"approval_id": approval_id})
            self.assertEqual(unblocked["status"], "done")
            self.assertEqual(len(calls), 1)

            resolve_request = restarted_gateway.approval_transactions.create_apply_request(
                {
                    "target_tool": "vrcforge_resolve_interrupted_apply_recovery",
                    "arguments": {"recoveryId": recovery["id"], "preview": False},
                }
            )
            resolve_id = resolve_request["approval"]["id"]
            restarted_gateway.approval_transactions.approve(resolve_id)
            resolved = restarted_gateway.approval_transactions.apply_approved({"approval_id": resolve_id})
            self.assertEqual(resolved["status"], "done")
            self.assertEqual(restarted_gateway.checkpoint_recovery.list_interrupted_apply_recoveries()["activeCount"], 0)

    def test_unity_prepare_failure_falls_back_to_file_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = create_unity_project(root)
            gateway = AgentGateway(root / "config" / "agent_gateway.json", root / "audit")
            gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": False, "error": "Unity MCP unavailable"}

            def failing_write(args: dict) -> dict:
                project_root = Path(args["projectRoot"])
                (project_root / "Assets" / "generated-after-prepare-warning.txt").write_text("generated", encoding="utf-8")
                raise RuntimeError("Unity crashed after file checkpoint")

            gateway.approval_transactions.register_write_handler("vrcforge_test_prepare_fallback", "Prepare fallback write", "high", failing_write)
            request = gateway.approval_transactions.create_apply_request(
                {
                    "target_tool": "vrcforge_test_prepare_fallback",
                    "arguments": {"projectRoot": str(project)},
                }
            )
            approval_id = request["approval"]["id"]
            gateway.approval_transactions.approve(approval_id)
            applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})

            self.assertEqual(applied["status"], "unknown")
            self.assertIn("crashed", applied["why"])
            checkpoint = applied["checkpoint"]
            self.assertTrue(checkpoint["ok"])
            self.assertEqual(checkpoint["strategy"], "archive")
            self.assertEqual(checkpoint["unityPrepare"]["error"], "Unity MCP unavailable")
            self.assertIn("Unity prepare checkpoint failed", " ".join(checkpoint.get("warnings") or []))

            recoveries = gateway.checkpoint_recovery.list_interrupted_apply_recoveries()
            self.assertFalse(recoveries["blockingWrites"])
            self.assertEqual([(row["status"], row["checkpointId"]) for row in recoveries["recoveries"]],
                             [("unknown", checkpoint["id"])])
            restored = gateway.checkpoint_recovery.restore_checkpoint({"checkpointId": checkpoint["id"], "preview": False})
            self.assertTrue(restored["ok"])
            self.assertFalse((project / "Assets" / "generated-after-prepare-warning.txt").exists())

    def test_restore_recovery_persists_safety_backup_and_stops_after_three_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = create_unity_project(root)
            gateway = AgentGateway(root / "config" / "agent_gateway.json", root / "audit")
            gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
            prepare_calls: list[Path] = []
            gateway.checkpoint_recovery.checkpoint_restore_prepare_handler = (
                lambda path, *, checkpoint_files=None: prepare_calls.append(path) or {"ok": True, "scenes": [], "activeScenePath": ""}
            )
            gateway.checkpoint_recovery.checkpoint_restore_handler = (
                lambda _path, _context: {"ok": False, "error": "Unity reload is still blocked."}
            )
            approval = {"id": "approval-recovery-limit", "targetTool": "vrcforge_test_write", "riskLevel": "high"}
            arguments = {"projectRoot": str(project)}
            checkpoint = gateway.approval_transactions._create_pre_write_checkpoint(approval, arguments)
            self.assertTrue(checkpoint["ok"])
            recovery = gateway.approval_transactions._start_apply_recovery(approval, arguments, checkpoint)

            for expected_count in (1, 2, 3):
                result = gateway.checkpoint_recovery.restore_checkpoint(
                    {
                        "checkpointId": checkpoint["id"],
                        "recoveryId": recovery["id"],
                        "preview": False,
                    }
                )
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "restored_unity_reload_failed")
                current = gateway.checkpoint_recovery.list_interrupted_apply_recoveries()["recoveries"][0]
                self.assertEqual(current["restoreAttemptCount"], expected_count)
                safety_id = current["restoreSafetyCheckpointId"]
                self.assertTrue(safety_id)
                safety = current["restoreSafetyCheckpoint"]
                self.assertEqual(safety["id"], safety_id)
                self.assertTrue(Path(safety["archivePath"]).is_file())
                self.assertEqual(len(current["restoreSafetyCheckpointIds"]), expected_count)
                self.assertTrue(
                    all(
                        Path(item["archivePath"]).is_file()
                        for item in [
                            gateway.checkpoint_recovery._load_checkpoint(safety_checkpoint_id)
                            for safety_checkpoint_id in current["restoreSafetyCheckpointIds"]
                        ]
                        if item
                    )
                )

            blocked = gateway.checkpoint_recovery.restore_checkpoint(
                {
                    "checkpointId": checkpoint["id"],
                    "recoveryId": recovery["id"],
                    "preview": False,
                }
            )
            self.assertFalse(blocked["ok"])
            self.assertEqual(blocked["status"], "restored_unity_reload_failed")
            self.assertEqual(
                gateway.checkpoint_recovery.list_interrupted_apply_recoveries()["recoveries"][0]["restoreAttemptCount"],
                4,
            )
            self.assertEqual(len(prepare_calls), 4)

    def test_restore_recovery_limit_survives_gateway_reconstruction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = create_unity_project(root)
            config_path = root / "config" / "agent_gateway.json"
            audit_path = root / "audit"
            gateway = AgentGateway(config_path, audit_path)
            gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
            checkpoint = gateway.approval_transactions._create_pre_write_checkpoint(
                {"id": "approval-restart-limit", "targetTool": "vrcforge_test_write", "riskLevel": "high"},
                {"projectRoot": str(project)},
            )
            recovery = gateway.approval_transactions._start_apply_recovery(
                {"id": "approval-restart-limit", "targetTool": "vrcforge_test_write", "riskLevel": "high"},
                {"projectRoot": str(project)},
                checkpoint,
            )

            for expected_count in (1, 2, 3):
                gateway = AgentGateway(config_path, audit_path)
                gateway.checkpoint_recovery.checkpoint_restore_prepare_handler = (
                    lambda _path, *, checkpoint_files=None: {"ok": True, "scenes": [], "activeScenePath": ""}
                )
                gateway.checkpoint_recovery.checkpoint_restore_handler = (
                    lambda _path, _context: {"ok": False, "error": "Unity reload is still blocked."}
                )
                result = gateway.checkpoint_recovery.restore_checkpoint(
                    {
                        "checkpointId": checkpoint["id"],
                        "recoveryId": recovery["id"],
                        "preview": False,
                    }
                )
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "restored_unity_reload_failed")
                current = gateway.checkpoint_recovery.list_interrupted_apply_recoveries()["recoveries"][0]
                self.assertEqual(current["restoreAttemptCount"], expected_count)
                self.assertEqual(len(current["restoreSafetyCheckpointIds"]), expected_count)
                for safety_id in current["restoreSafetyCheckpointIds"]:
                    safety = gateway.checkpoint_recovery._load_checkpoint(safety_id)
                    self.assertIsNotNone(safety)
                    self.assertTrue(Path(safety["archivePath"]).is_file())

            gateway = AgentGateway(config_path, audit_path)
            prepare_calls: list[Path] = []
            gateway.checkpoint_recovery.checkpoint_restore_prepare_handler = (
                lambda path, *, checkpoint_files=None: prepare_calls.append(path) or {"ok": True}
            )
            gateway.checkpoint_recovery.checkpoint_restore_handler = (
                lambda _path, _context: {"ok": True}
            )
            blocked = gateway.checkpoint_recovery.restore_checkpoint(
                {
                    "checkpointId": checkpoint["id"],
                    "recoveryId": recovery["id"],
                    "preview": False,
                }
            )
            self.assertTrue(blocked["ok"], blocked)
            self.assertEqual(len(prepare_calls), 1)

    def test_external_prepare_marker_cannot_skip_real_unity_prepare(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = create_unity_project(root)
            gateway = AgentGateway(root / "config" / "agent_gateway.json", root / "audit")
            gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
            prepare_calls: list[Path] = []
            gateway.checkpoint_recovery.checkpoint_restore_prepare_handler = (
                lambda path, *, checkpoint_files=None: prepare_calls.append(path) or {"ok": True, "scenes": [], "activeScenePath": ""}
            )
            gateway.checkpoint_recovery.checkpoint_restore_handler = (
                lambda _path, _context: {"ok": False, "error": "Unity reload is still blocked."}
            )
            approval = {"id": "approval-marker-bound", "targetTool": "vrcforge_test_write", "riskLevel": "high"}
            arguments = {"projectRoot": str(project)}
            checkpoint = gateway.approval_transactions._create_pre_write_checkpoint(approval, arguments)
            recovery = gateway.approval_transactions._start_apply_recovery(approval, arguments, checkpoint)

            result = gateway.checkpoint_recovery.restore_checkpoint(
                {
                    "checkpointId": checkpoint["id"],
                    "recoveryId": recovery["id"],
                    "preview": False,
                    "_restorePrepareForRecovery": {"ok": True, "scenes": ["forged-scene"]},
                }
            )
            self.assertFalse(result["ok"])
            self.assertEqual(result["status"], "restored_unity_reload_failed")
            self.assertEqual(len(prepare_calls), 1)
            self.assertNotEqual(result["unityRestorePrepare"]["scenes"], ["forged-scene"])

    def test_injected_auto_restore_marker_without_active_incident_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = create_unity_project(root)
            gateway = AgentGateway(root / "config" / "agent_gateway.json", root / "audit")
            checkpoint = gateway.approval_transactions._create_pre_write_checkpoint(
                {"id": "approval-unbound-marker", "targetTool": "vrcforge_test_write", "riskLevel": "high"},
                {"projectRoot": str(project)},
            )
            result = gateway.checkpoint_recovery.restore_checkpoint(
                {
                    "checkpointId": checkpoint["id"],
                    "preview": False,
                    "_vrcforge_incident_restore_auto": True,
                }
            )
            self.assertFalse(result["ok"])
            self.assertEqual(result["errorCode"], "recovery_incident_unbound")

    def test_restore_backup_failure_does_not_start_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = create_unity_project(root)
            gateway = AgentGateway(root / "config" / "agent_gateway.json", root / "audit")
            gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
            gateway.checkpoint_recovery.checkpoint_restore_prepare_handler = (
                lambda _path, *, checkpoint_files=None: {"ok": True, "scenes": [], "activeScenePath": ""}
            )
            gateway.checkpoint_recovery.checkpoint_restore_handler = (
                lambda _path, _context: {"ok": True}
            )
            approval = {"id": "approval-backup-failure", "targetTool": "vrcforge_test_write", "riskLevel": "high"}
            arguments = {"projectRoot": str(project)}
            checkpoint = gateway.approval_transactions._create_pre_write_checkpoint(approval, arguments)
            gateway.approval_transactions._start_apply_recovery(approval, arguments, checkpoint)
            with patch.object(
                type(gateway.checkpoint_recovery),
                "_create_archive_checkpoint",
                return_value={"ok": False, "error": "safety backup unavailable"},
            ):
                result = gateway.checkpoint_recovery.restore_checkpoint(
                    {
                        "checkpointId": checkpoint["id"],
                        "preview": False,
                        "_vrcforge_incident_restore_auto": True,
                    }
                )
            self.assertFalse(result["ok"])
            self.assertEqual(result["errorCode"], "recovery_safety_backup_failed")
            self.assertEqual(result["status"], "restore_safety_backup_failed")
            self.assertFalse((project / "Assets" / "generated-before-fail.txt").exists())

    def test_nonrecoverable_unity_prepare_failure_blocks_before_archive_or_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = create_unity_project(root)
            gateway = AgentGateway(root / "config" / "agent_gateway.json", root / "audit")
            gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {
                "ok": False,
                "blocking": True,
                "code": "unsaved_open_scene",
                "error": "Save every open scene before an App-approved write.",
            }
            calls: list[dict] = []

            gateway.approval_transactions.register_write_handler(
                "vrcforge_test_unsaved_scene_write",
                "Unsaved scene write",
                "high",
                lambda arguments: calls.append(arguments) or {"ok": True},
            )
            request = gateway.approval_transactions.create_apply_request(
                {
                    "target_tool": "vrcforge_test_unsaved_scene_write",
                    "arguments": {"projectRoot": str(project)},
                }
            )
            approval_id = request["approval"]["id"]
            gateway.approval_transactions.approve(approval_id)
            applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})

            self.assertEqual(applied["status"], "not_executed")
            checkpoint = applied["checkpoint"]
            self.assertFalse(checkpoint["ok"])
            self.assertTrue(checkpoint["blocking"])
            self.assertEqual(checkpoint["status"], "failed")
            self.assertEqual(checkpoint["code"], "unsaved_open_scene")
            self.assertNotIn("strategy", checkpoint)
            self.assertEqual(
                applied["outcome"]["error"]["code"],
                "unsaved_open_scene",
            )
            self.assertIn(
                "Save every open scene",
                applied["outcome"]["summary"],
            )
            self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
