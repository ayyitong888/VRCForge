from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from backend.tools.contracts import AgentGatewayError
from backend.memory.evidence import validated_memory_evidence_for_applied_write
from agent_gateway import AgentGateway


def create_unity_project(root: Path, name: str = "UnityProject") -> Path:
    project = root / name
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


def create_gateway(root: Path) -> AgentGateway:
    gateway = AgentGateway(root / "config" / "agent_gateway.json", root / "audit")
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
    return gateway


def approved_apply_request(gateway: AgentGateway, target_tool: str, project: Path) -> str:
    request = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": target_tool,
            "arguments": {"projectRoot": str(project)},
        }
    )
    approval_id = request["approval"]["id"]
    gateway.approval_transactions.approve(approval_id)
    return approval_id


class ConcurrentApplyWriteGuardTests(unittest.TestCase):
    def test_second_apply_is_blocked_while_first_write_is_in_flight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = create_unity_project(root)
            gateway = create_gateway(root)

            entered_write = threading.Event()
            release_write = threading.Event()
            slow_calls: list[dict] = []
            fast_calls: list[dict] = []

            def slow_write(args: dict) -> dict:
                slow_calls.append(args)
                Path(args["projectRoot"], "Assets", "slow-write.txt").write_text("slow", encoding="utf-8")
                entered_write.set()
                if not release_write.wait(timeout=30):
                    raise RuntimeError("Test release event was never set.")
                return {"ok": True, "committed": True, "readback": {"contents": Path(args["projectRoot"], "Assets", "slow-write.txt").read_text()}}

            def fast_write(args: dict) -> dict:
                fast_calls.append(args)
                Path(args["projectRoot"], "Assets", "fast-write.txt").write_text("fast", encoding="utf-8")
                return {"ok": True, "committed": True, "readback": {"contents": Path(args["projectRoot"], "Assets", "fast-write.txt").read_text()}}

            gateway.approval_transactions.register_write_handler("vrcforge_test_slow_write", "Slow write", "high", slow_write)
            gateway.approval_transactions.register_write_handler("vrcforge_test_fast_write", "Fast write", "high", fast_write)

            slow_id = approved_apply_request(gateway, "vrcforge_test_slow_write", project)
            fast_id = approved_apply_request(gateway, "vrcforge_test_fast_write", project)

            slow_result: dict = {}

            def run_slow_apply() -> None:
                slow_result.update(gateway.approval_transactions.apply_approved({"approval_id": slow_id}))

            worker = threading.Thread(target=run_slow_apply, daemon=True)
            worker.start()
            self.assertTrue(entered_write.wait(timeout=30), "slow write handler never started")
            self.assertFalse(
                gateway.approval_transactions.try_acquire_background_project_read("memory-review-background", str(project))
            )

            pool = ThreadPoolExecutor(1)
            self.addCleanup(pool.shutdown)
            self.addCleanup(release_write.set)
            queued = pool.submit(gateway.approval_transactions.apply_approved, {"approval_id": fast_id})
            with self.assertRaises(TimeoutError):
                queued.result(timeout=0.2)
            self.assertEqual(fast_calls, [])
            in_flight = list(gateway._in_flight_apply_writes.values())
            self.assertEqual(len(in_flight), 1)
            self.assertEqual(in_flight[0]["approvalId"], slow_id)
            self.assertEqual(in_flight[0]["targetTool"], "vrcforge_test_slow_write")
            checkpoints = gateway.checkpoint_recovery.list_checkpoints({"projectRoot": str(project)})
            self.assertEqual(checkpoints["count"], 1)
            self.assertEqual(checkpoints["checkpoints"][0]["approvalId"], slow_id)

            release_write.set()
            worker.join(timeout=30)
            self.assertFalse(worker.is_alive())
            self.assertEqual(slow_result["status"], "done", slow_result)
            self.assertEqual(queued.result(timeout=5)["status"], "done")
            self.assertEqual(len(fast_calls), 1)
            checkpoints = gateway.checkpoint_recovery.list_checkpoints({"projectRoot": str(project)})
            self.assertEqual(checkpoints["count"], 2)

    def test_background_project_read_lease_blocks_write_registration_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = create_unity_project(root)
            gateway = create_gateway(root)
            calls: list[dict] = []
            gateway.approval_transactions.register_write_handler(
                "vrcforge_test_write",
                "Test write",
                "high",
                lambda args: calls.append(args) or {"ok": True},
            )
            approval_id = approved_apply_request(gateway, "vrcforge_test_write", project)

            self.assertTrue(
                gateway.approval_transactions.try_acquire_background_project_read("memory-review-background", str(project))
            )
            with ThreadPoolExecutor(1) as pool:
                queued = pool.submit(gateway.approval_transactions.apply_approved, {"approval_id": approval_id})
                try:
                    with self.assertRaises(TimeoutError):
                        queued.result(timeout=0.2)
                    self.assertEqual(calls, [])
                finally:
                    self.assertTrue(gateway.approval_transactions.release_background_project_read("memory-review-background", str(project)))
                receipt = queued.result(timeout=5)
            self.assertEqual(receipt["approval"]["id"], approval_id)
            self.assertEqual(len(calls), 1)

    def test_background_project_read_lease_allows_other_project_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_a = create_unity_project(root, "UnityProjectA")
            project_b = create_unity_project(root, "UnityProjectB")
            gateway = create_gateway(root)
            gateway.approval_transactions.register_write_handler(
                "vrcforge_test_write",
                "Test write",
                "high",
                lambda args: {"ok": True, "committed": True, "readback": {"files": sorted(x.name for x in Path(args["projectRoot"], "Assets").iterdir())}},
            )
            approval_id = approved_apply_request(gateway, "vrcforge_test_write", project_b)

            self.assertTrue(
                gateway.approval_transactions.try_acquire_background_project_read(
                    "memory-review-background", str(project_a)
                )
            )
            try:
                applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
            finally:
                self.assertTrue(
                    gateway.approval_transactions.release_background_project_read(
                        "memory-review-background", str(project_a)
                    )
                )
            self.assertEqual(applied["status"], "done", applied)

    def test_only_allowlisted_applied_readback_emits_validated_memory_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = create_unity_project(root)
            gateway = create_gateway(root)
            def set_active(args):
                target = project / "Assets" / "hat-active.txt"
                target.write_text(str(args["active"]))
                observed = target.read_text() == "True"
                return {"ok": True, "action": "set_gameobject_active", "preview": False,
                        "newActive": observed, "committed": True, "persistedReadback": True,
                        "readback": {"active": observed}}

            gateway.approval_transactions.register_write_handler(
                "vrcforge_set_gameobject_active", "Set active", "low", set_active,
            )
            request = gateway.approval_transactions.create_apply_request(
                {
                    "target_tool": "vrcforge_set_gameobject_active",
                    "arguments": {
                        "projectRoot": str(project),
                        "gameObjectPath": "Avatar/Accessories/Hat",
                        "active": False,
                    },
                }
            )
            approval_id = request["approval"]["id"]
            gateway.approval_transactions.approve(approval_id)
            applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
            self.assertEqual(applied["status"], "done")
            self.assertFalse(applied["result"]["readback"]["active"])
            applied_event = next(
                event
                for event in reversed(gateway.approval_transactions.recent_audit_logs(limit=20))
                if event.get("event") == "approval_applied"
            )
            evidence = applied_event["memoryEvidence"]
            self.assertEqual(evidence["schema"], "vrcforge.memory_evidence.v1")
            self.assertTrue(evidence["applied"])
            self.assertTrue(evidence["validated"])
            self.assertEqual(evidence["sourceId"], approval_id)
            self.assertNotIn("gameObjectPath", evidence)
            self.assertRegex(evidence["objectRef"], r"^[0-9a-f]{16}$")
            self.assertIn(evidence["objectRef"], evidence["summary"])

            same_object = validated_memory_evidence_for_applied_write(
                {
                    "id": "appr_same",
                    "targetTool": "vrcforge_set_gameobject_active",
                    "appliedAt": evidence["completedAt"],
                },
                {
                    "projectRoot": str(project),
                    "game_object_path": "Avatar\\Accessories\\Hat",
                    "active": True,
                },
                {
                    "ok": True,
                    "action": "set_gameobject_active",
                    "preview": False,
                    "newActive": True,
                },
            )
            other_object = validated_memory_evidence_for_applied_write(
                {
                    "id": "appr_other",
                    "targetTool": "vrcforge_set_gameobject_active",
                    "appliedAt": evidence["completedAt"],
                },
                {
                    "projectRoot": str(project),
                    "gameObjectPath": "Avatar/Accessories/Glasses",
                    "active": False,
                },
                {
                    "ok": True,
                    "action": "set_gameobject_active",
                    "preview": False,
                    "newActive": False,
                },
            )
            self.assertIsNotNone(same_object)
            self.assertIsNotNone(other_object)
            self.assertEqual(same_object["objectRef"], evidence["objectRef"])
            self.assertNotEqual(same_object["summary"], evidence["summary"])
            self.assertNotEqual(other_object["objectRef"], evidence["objectRef"])
            self.assertIsNone(
                validated_memory_evidence_for_applied_write(
                    {
                        "id": "appr_missing",
                        "targetTool": "vrcforge_set_gameobject_active",
                        "appliedAt": evidence["completedAt"],
                    },
                    {"projectRoot": str(project), "active": False},
                    {
                        "ok": True,
                        "action": "set_gameobject_active",
                        "preview": False,
                        "newActive": False,
                    },
                )
            )

            gateway.approval_transactions.register_write_handler(
                "vrcforge_test_unvalidated",
                "Unvalidated write",
                "low",
                lambda _args: {"ok": True, "validated": True},
            )
            generic_id = approved_apply_request(gateway, "vrcforge_test_unvalidated", project)
            generic = gateway.approval_transactions.apply_approved({"approval_id": generic_id})
            self.assertEqual(generic["status"], "pending")
            generic_event = next(
                event
                for event in reversed(gateway.approval_transactions.recent_audit_logs(limit=20))
                if event.get("event") == "approval_applied"
                and event.get("approval", {}).get("id") == generic_id
            )
            self.assertNotIn("memoryEvidence", generic_event)

    def test_in_flight_registration_is_cleared_when_write_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = create_unity_project(root)
            gateway = create_gateway(root)

            def failing_write(args: dict) -> dict:
                raise RuntimeError("Write handler crashed mid-apply.")

            gateway.approval_transactions.register_write_handler("vrcforge_test_failing_write", "Failing write", "high", failing_write)

            approval_id = approved_apply_request(gateway, "vrcforge_test_failing_write", project)
            failed = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
            self.assertEqual(failed["status"], "unknown")
            self.assertIn("Write handler crashed mid-apply.", failed["why"])

            # finally 分支必须清空登记表；后续写不会被幽灵在飞写或恢复锁定挡下。
            self.assertEqual(gateway._in_flight_apply_writes, {})

            retry_id = approved_apply_request(gateway, "vrcforge_test_failing_write", project)
            retried = gateway.approval_transactions.apply_approved({"approval_id": retry_id})
            self.assertIn(retried["status"], {"not_executed", "unknown"})

    def test_apply_transition_io_failure_restores_retryable_approval(self) -> None:
        for failing_method in ("append_audit", "runtime_runs.append"):
            with self.subTest(failing_method=failing_method), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                project = create_unity_project(root)
                gateway = create_gateway(root)
                calls: list[dict] = []

                gateway.approval_transactions.register_write_handler(
                    "vrcforge_test_write",
                    "Test write",
                    "high",
                    lambda args: calls.append(args) or {"ok": True},
                )
                approval_id = approved_apply_request(gateway, "vrcforge_test_write", project)
                def fail_transition(*_args: object, **_kwargs: object) -> None:
                    raise OSError(f"simulated {failing_method} failure")

                if failing_method == "append_audit":
                    patch_target = gateway.approval_transactions
                    patch_name = "_ports"
                    patch_kwargs = {
                        "new": replace(
                            gateway.approval_transactions._ports,  # noqa: SLF001
                            append_audit=fail_transition,
                        )
                    }
                else:
                    patch_target = gateway.approval_transactions
                    patch_name = "_runtime_run_append"
                    patch_kwargs = {"side_effect": fail_transition}
                with (
                    patch.object(patch_target, patch_name, **patch_kwargs),
                    self.assertRaises(AgentGatewayError) as raised,
                ):
                    gateway.approval_transactions.apply_approved({"approval_id": approval_id})
                self.assertEqual(raised.exception.status_code, 500)
                self.assertEqual(gateway._approvals[approval_id]["status"], "approved")
                self.assertEqual(gateway._in_flight_apply_writes, {})
                self.assertEqual(calls, [])
                retried = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
                assert retried["status"] == "pending"
                assert retried["outcome"]["status"] == "pending"
                self.assertEqual(len(calls), 1)

    def test_recovery_writes_wait_for_the_live_write_to_finish(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = create_unity_project(root)
            gateway = create_gateway(root)

            entered_write = threading.Event()
            release_write = threading.Event()
            resolve_calls: list[dict] = []

            def slow_write(args: dict) -> dict:
                entered_write.set()
                if not release_write.wait(timeout=30):
                    raise RuntimeError("Test release event was never set.")
                return {"ok": True}

            gateway.approval_transactions.register_write_handler("vrcforge_test_slow_write", "Slow write", "high", slow_write)
            gateway.approval_transactions.register_write_handler(
                "vrcforge_resolve_interrupted_apply_recovery",
                "Resolve recovery",
                "medium",
                lambda args: resolve_calls.append(args) or {"ok": True},
            )

            slow_id = approved_apply_request(gateway, "vrcforge_test_slow_write", project)
            exempt_id = approved_apply_request(
                gateway, "vrcforge_resolve_interrupted_apply_recovery", project
            )

            worker = threading.Thread(
                target=lambda: gateway.approval_transactions.apply_approved({"approval_id": slow_id}), daemon=True
            )
            worker.start()
            self.assertTrue(entered_write.wait(timeout=30), "slow write handler never started")

            with ThreadPoolExecutor(1) as pool:
                queued = pool.submit(gateway.approval_transactions.apply_approved, {"approval_id": exempt_id})
                try:
                    with self.assertRaises(TimeoutError):
                        queued.result(timeout=0.2)
                    self.assertEqual(resolve_calls, [])
                finally:
                    release_write.set()
                self.assertEqual(queued.result(timeout=5)["approval"]["id"], exempt_id)
            worker.join(timeout=30)
            self.assertFalse(worker.is_alive())
            self.assertEqual(len(resolve_calls), 1)

    def test_project_write_lanes_allow_different_projects_to_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_a = create_unity_project(root, "UnityProjectA")
            project_b = create_unity_project(root, "UnityProjectB")
            gateway = create_gateway(root)
            entered_write = threading.Event()
            release_write = threading.Event()

            def slow_write(_args: dict) -> dict:
                entered_write.set()
                if not release_write.wait(timeout=30):
                    raise RuntimeError("Test release event was never set.")
                return {"ok": True, "persistent": False}

            gateway.approval_transactions.register_write_handler("vrcforge_test_slow_write", "Slow write", "high", slow_write)
            gateway.approval_transactions.register_write_handler("vrcforge_test_fast_write", "Fast write", "high", lambda _args: {"ok": True, "persistent": False})
            slow_id = approved_apply_request(gateway, "vrcforge_test_slow_write", project_a)
            fast_id = approved_apply_request(gateway, "vrcforge_test_fast_write", project_b)

            slow_result: dict = {}
            worker = threading.Thread(
                target=lambda: slow_result.update(
                    gateway.approval_transactions.apply_approved({"approval_id": slow_id})
                ),
                daemon=True,
            )
            worker.start()
            self.assertTrue(entered_write.wait(timeout=30), "slow write handler never started")

            fast_result: dict = {}
            fast_worker = threading.Thread(
                target=lambda: fast_result.update(
                    gateway.approval_transactions.apply_approved({"approval_id": fast_id})
                ),
                daemon=True,
            )
            fast_worker.start()
            fast_worker.join(timeout=30)
            self.assertFalse(fast_worker.is_alive())
            self.assertEqual(fast_result["status"], "done", fast_result)
            self.assertEqual(
                gateway.checkpoint_recovery.list_checkpoints({"projectRoot": str(project_b)})["count"],
                1,
            )

            release_write.set()
            worker.join(timeout=30)
            self.assertFalse(worker.is_alive())
            self.assertEqual(slow_result["status"], "done", slow_result)
            self.assertEqual(gateway._approvals[fast_id]["status"], "applied")


class CheckpointStorageIsolationTests(unittest.TestCase):
    def test_relocate_waits_for_checkpoint_registration_and_then_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = create_unity_project(root)
            gateway = create_gateway(root)
            append_entered = threading.Event()
            release_append = threading.Event()
            write_entered = threading.Event()
            release_write = threading.Event()
            relocate_finished = threading.Event()
            apply_result: dict = {}
            relocate_result: dict = {}

            def slow_write(_args: dict) -> dict:
                write_entered.set()
                if not release_write.wait(timeout=30):
                    raise RuntimeError("Test release event was never set.")
                return {"ok": True}

            gateway.approval_transactions.register_write_handler("vrcforge_test_slow_write", "Slow write", "high", slow_write)
            approval_id = approved_apply_request(gateway, "vrcforge_test_slow_write", project)
            original_append = gateway.checkpoint_recovery._append_checkpoint

            def pausing_append(_service: object, record: dict) -> None:
                if record.get("ok") and record.get("strategy") == "archive":
                    append_entered.set()
                    if not release_append.wait(timeout=30):
                        raise RuntimeError("Test checkpoint append was never released.")
                original_append(record)

            append_patch = patch.object(
                type(gateway.checkpoint_recovery),
                "_append_checkpoint",
                pausing_append,
            )
            append_patch.start()
            self.addCleanup(append_patch.stop)

            apply_worker = threading.Thread(
                target=lambda: apply_result.update(gateway.approval_transactions.apply_approved({"approval_id": approval_id})),
                daemon=True,
            )
            apply_worker.start()
            self.assertTrue(append_entered.wait(timeout=30), "archive was not created before registration")

            target_dir = root / "relocated-checkpoints"

            def relocate() -> None:
                relocate_result.update(gateway.checkpoint_recovery.relocate_checkpoint_archives(str(target_dir)))
                relocate_finished.set()

            relocate_worker = threading.Thread(target=relocate, daemon=True)
            relocate_worker.start()
            self.assertFalse(
                relocate_finished.wait(timeout=0.2),
                "relocation must not pass a checkpoint that has not reached its durable projection",
            )

            release_append.set()
            self.assertTrue(write_entered.wait(timeout=30), "write handler never started")
            self.assertTrue(relocate_finished.wait(timeout=30), "relocation did not resume")
            self.assertFalse(relocate_result["ok"])
            self.assertEqual(relocate_result["code"], "active_recovery")

            release_write.set()
            apply_worker.join(timeout=30)
            relocate_worker.join(timeout=30)
            self.assertFalse(apply_worker.is_alive())
            self.assertFalse(relocate_worker.is_alive())
            assert apply_result["status"] == "pending"
            checkpoint_id = apply_result["checkpoint"]["id"]
            self.assertTrue(gateway.checkpoint_recovery.preview_restore_checkpoint({"checkpointId": checkpoint_id})["ok"])


class CrossProjectCheckpointIsolationTests(unittest.TestCase):
    def test_checkpoints_are_scoped_per_project_and_restore_does_not_touch_other_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_a = create_unity_project(root, "UnityProjectA")
            project_b = create_unity_project(root, "UnityProjectB")
            gateway = create_gateway(root)

            def write_marker(args: dict) -> dict:
                Path(args["projectRoot"], "Assets", "marker.txt").write_text("written", encoding="utf-8")
                return {"ok": True}

            gateway.approval_transactions.register_write_handler("vrcforge_test_marker_write", "Marker write", "high", write_marker)

            approval_a = approved_apply_request(gateway, "vrcforge_test_marker_write", project_a)
            applied_a = gateway.approval_transactions.apply_approved({"approval_id": approval_a})
            assert applied_a["status"] == "pending"
            checkpoint_a = applied_a["checkpoint"]

            approval_b = approved_apply_request(gateway, "vrcforge_test_marker_write", project_b)
            applied_b = gateway.approval_transactions.apply_approved({"approval_id": approval_b})
            self.assertEqual(applied_b["status"], "pending")
            checkpoint_b = applied_b["checkpoint"]

            # 检查点记录各自归属自己的项目根，互不混淆。
            self.assertEqual(checkpoint_a["projectRoot"], str(project_a.resolve()))
            self.assertEqual(checkpoint_b["projectRoot"], str(project_b.resolve()))
            self.assertNotEqual(checkpoint_a["id"], checkpoint_b["id"])
            if checkpoint_a.get("strategy") == "archive":
                self.assertNotEqual(checkpoint_a["archivePath"], checkpoint_b["archivePath"])

            only_a = gateway.checkpoint_recovery.list_checkpoints({"projectRoot": str(project_a)})
            self.assertEqual(only_a["count"], 1)
            self.assertEqual(only_a["checkpoints"][0]["id"], checkpoint_a["id"])
            only_b = gateway.checkpoint_recovery.list_checkpoints({"projectRoot": str(project_b)})
            self.assertEqual(only_b["count"], 1)
            self.assertEqual(only_b["checkpoints"][0]["id"], checkpoint_b["id"])

            # 恢复 A 的检查点：A 回到写前状态，B 的写入结果原封不动。
            (project_b / "Assets" / "post-checkpoint.txt").write_text("keep-me", encoding="utf-8")
            restored = gateway.checkpoint_recovery.restore_checkpoint(
                {"checkpointId": checkpoint_a["id"], "preview": False}
            )
            self.assertTrue(restored["ok"])
            self.assertFalse((project_a / "Assets" / "marker.txt").exists())
            self.assertEqual(
                (project_a / "Assets" / "existing.txt").read_text(encoding="utf-8"), "before"
            )
            self.assertTrue((project_b / "Assets" / "marker.txt").exists())
            self.assertEqual(
                (project_b / "Assets" / "post-checkpoint.txt").read_text(encoding="utf-8"),
                "keep-me",
            )


if __name__ == "__main__":
    unittest.main()


def test_rejection_wakes_project_writer_before_reader_finishes(tmp_path):
    from time import monotonic, sleep
    project = create_unity_project(tmp_path)
    gateway = create_gateway(tmp_path)
    service = gateway.approval_transactions
    calls = []
    service.register_write_handler("vrcforge_test_write", "write", "high", lambda args: calls.append(args))
    aid = approved_apply_request(gateway, "vrcforge_test_write", project)
    assert service.try_acquire_background_project_read("reader", str(project))
    with ThreadPoolExecutor(1) as pool:
        queued = pool.submit(service.apply_approved, {"approvalId": aid})
        try:
            deadline = monotonic() + 3
            while not service._waiting_writes and monotonic() < deadline:
                sleep(.01)
            assert service._waiting_writes
            service.reject(aid)
            assert queued.result(timeout=2)["status"] == "denied"
            assert calls == []
        finally:
            service.release_background_project_read("reader", str(project))


def test_unscoped_desktop_write_can_resolve_busy_project_dialog(tmp_path):
    project = create_unity_project(tmp_path)
    gateway = create_gateway(tmp_path)
    service = gateway.approval_transactions
    calls = []
    service.register_write_handler("vrcforge_apply_unity_desktop_input", "click", "high",
                                   lambda args: calls.append(1) or {"changed": False, "readback": {"clicked": True}},
                                   pre_write_checkpoint_required=False)
    request = service.create_apply_request({"target_tool": "vrcforge_apply_unity_desktop_input", "arguments": {}}, internal_wrapper=True)
    aid = request["approval"]["id"]
    service.approve(aid)
    key, held = service._try_acquire_project_write(project)
    assert held
    with ThreadPoolExecutor(1) as pool:
        click = pool.submit(service.apply_approved, {"approvalId": aid})
        try:
            click.result(timeout=2)
            assert calls == [1]
        finally:
            service._release_project_write(key)


def test_partial_resume_can_be_rejected_or_revised_while_queued(tmp_path):
    from agent_task_loop import TASK_LOOP_SCHEMA
    project = create_unity_project(tmp_path)
    gateway = create_gateway(tmp_path)
    service = gateway.approval_transactions
    calls = []
    service.register_write_handler("vrcforge_test_write", "write", "high", lambda args: calls.append(args))
    for decision in ("reject", "revise"):
        request = service.create_apply_request({"target_tool": "vrcforge_test_write", "arguments": {"projectRoot": str(project)}},
                                               task_context={"sessionId": "owner", "schema": TASK_LOOP_SCHEMA, "objective": "write"})
        aid = request["approval"]["id"]
        service.approve(aid)
        service._ports.state.approvals[aid]["status"] = "partial"
        yielded = threading.Event()
        assert service.try_acquire_background_project_read("scan", str(project), yielded)
        with ThreadPoolExecutor(1) as pool:
            queued = pool.submit(service.apply_approved, {"approvalId": aid})
            try:
                assert yielded.wait(3)
                result = (service.reject(aid) if decision == "reject"
                          else service.request_approval_revision(aid, reason="change target"))
                assert result["ok"], result
                assert queued.result(timeout=.8)["status"] == ("denied" if decision == "reject" else "not_executed")
                assert not calls
            finally:
                service.release_background_project_read("scan", str(project))


def test_stop_wakes_queued_session_before_scan_releases(tmp_path):
    from agent_task_loop import TASK_LOOP_SCHEMA
    project = create_unity_project(tmp_path)
    gateway = create_gateway(tmp_path)
    service = gateway.approval_transactions
    calls = []
    service.register_write_handler("vrcforge_test_write", "write", "high", lambda args: calls.append(args))
    request = service.create_apply_request({"target_tool": "vrcforge_test_write", "arguments": {"projectRoot": str(project)}},
                                           task_context={"sessionId": "owner", "clientTurnId": "turn", "schema": TASK_LOOP_SCHEMA, "objective": "write"})
    aid = request["approval"]["id"]
    service.approve(aid)
    yielded = threading.Event()
    assert service.try_acquire_background_project_read("slow-scan", str(project), yielded)
    with ThreadPoolExecutor(1) as pool:
        queued = pool.submit(service.apply_approved, {"approvalId": aid})
        try:
            assert yielded.wait(3)
            gateway.request_runtime_cancel({"sessionId": "owner", "clientTurnId": "turn"})
            assert queued.result(timeout=2)["status"] == "not_executed"
            assert not calls
        finally:
            service.release_background_project_read("slow-scan", str(project))
