from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
import pytest

from backend.sessions import project_index as chat_project_index
from backend.sessions import repair as chat_repair
import dashboard_server
from backend.host.gateway import AgentGateway
from backend.tools.contracts import EXPOSURE_LAYER_EXECUTION, EXPOSURE_LAYER_PLANNING
from session_store_integrity import SessionStoreTarget, verify_session_store_repair
from tests.external_mcp_approval_support import review_external_proposal, target_effect_verified


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("damage", ["missing", "mismatch"])
def test_repair_readback_preserves_records_and_rejects_damaged_backup(tmp_path, partial, damage):
    project = _project(tmp_path)
    path = project / ".vrcforge" / "chat-transcripts.json"
    valid = {"id": "retained", "items": []}
    original = json.dumps({"version": 1, "chats": [valid, 17]}).encode() if partial else b'{"chats":['
    path.write_bytes(original)
    digest = hashlib.sha256(original).hexdigest()
    key = chat_project_index.normalize_chat_project_key(str(project))
    store_id = "session.chat.project." + hashlib.sha256(key.encode()).hexdigest()[:16]
    args = {"projectPath": str(project), "storeId": store_id, "expectedDigest": digest}
    result = chat_repair.repair_project_chat_store_sync(args)
    assert result["ok"] and result["verified"]
    assert target_effect_verified(result)
    assert result["status"] == ("repaired" if partial else "quarantined")
    if partial:
        assert json.loads(path.read_text())["chats"] == [valid]
    else:
        assert not path.exists()
    repeated = chat_repair.repair_project_chat_store_sync(args)
    assert repeated["status"] == "already_repaired" and repeated["verified"]
    assert target_effect_verified(repeated)
    backup = path.parent / result["backupBasename"]
    if damage == "missing":
        backup.unlink()
    else:
        backup.write_bytes(b"unexpected content")
    target = SessionStoreTarget(store_id, path, "project_owned", "json", required_list_field="chats", required_list_item_kind="chat")
    assert verify_session_store_repair(target, digest)["state"] == "failed"
    assert not chat_repair.repair_project_chat_store_sync(args)["ok"]


def _project(root: Path) -> Path:
    project = root / "UnityProject"
    for name in ("Assets", "Packages", "ProjectSettings", ".vrcforge"):
        (project / name).mkdir(parents=True)
    (project / "Packages" / "manifest.json").write_text("{}", encoding="utf-8")
    return project


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
def test_external_chat_repair_is_execution_only_and_keeps_real_approval_boundary(mode) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = _project(root)
        store = project / ".vrcforge" / "chat-transcripts.json"
        original = b'{"chats":['
        store.write_bytes(original)
        gateway = AgentGateway(root / "config" / "gateway.json", root / "audit")
        config = gateway.external_config.ensure_config()
        config.enabled = True
        config.execution_mode = mode
        gateway.external_config.save_config(config)
        gateway.approval_transactions.auto_approval_reviewer = lambda _: pytest.fail("Unexpected chat repair review")
        gateway.approval_transactions.register_write_handler(
            "vrcforge_repair_project_chat_store",
            "Repair a digest-bound project chat transcript store under the current permission mode.",
            "medium",
            chat_repair.repair_project_chat_store_sync,
            external_mcp_capability="digest_bound_chat_store_repair_v1",
        )
        name = "vrcforge_repair_project_chat_store"
        assert name not in {item["name"] for item in gateway.build_external_mcp_tools(EXPOSURE_LAYER_PLANNING, ["checkpoint"])}
        execution = gateway.build_external_mcp_tools(EXPOSURE_LAYER_EXECUTION, ["checkpoint"])
        descriptor = next(item for item in execution if item["name"] == name)
        assert descriptor["write"] is True
        assert descriptor["_meta"]["toolBlock"] == "checkpoint"
        assert set(descriptor["inputSchema"]["required"]) == {"expectedDigest", "storeId"}
        assert "projectPath" not in descriptor["inputSchema"]["required"]
        assert "executionTarget" not in descriptor["inputSchema"]["properties"]
        assert {"projectPath", "projectRoot", "expectedDigest", "storeId"} <= set(descriptor["inputSchema"]["properties"])

        key = chat_project_index.normalize_chat_project_key(str(project))
        store_id = "session.chat.project." + hashlib.sha256(key.encode()).hexdigest()[:16]
        arguments = {
            "projectRoot": str(project),
            "projectPath": str(project),
            "expectedDigest": hashlib.sha256(original).hexdigest(),
            "storeId": store_id,
        }
        first = gateway.external_tools.call_external_mcp_tool(name, arguments, agent_name="external-test")
        if mode == "roslyn_full_auto":
            assert not gateway.list_external_mcp_pending_confirmations()
            applied = first
        else:
            assert first["status"] == "awaiting_approval"
            assert first["confirmation"]["decisionSurface"] == "vrcforge_app"
            assert first["mutationStarted"] is False
            assert store.read_bytes() == original
            assert list(project.glob(".vrcforge/chat-transcripts.json.vrcforge-backup-*")) == []
            confirmation = review_external_proposal(gateway, first)
            applied = gateway.external_tools.call_external_mcp_tool(
                name,
                {**arguments, "confirmation": confirmation},
                agent_name="external-test",
            )
        assert applied["status"] == "done", applied
        assert target_effect_verified(applied)
        checkpoint, = gateway.checkpoint_recovery.list_checkpoints()["checkpoints"]
        assert checkpoint["targetTool"] == name
        assert not store.exists()
        backup = next(project.glob(".vrcforge/chat-transcripts.json.vrcforge-backup-*"))
        assert backup.read_bytes() == original
        assert gateway.build_health()["ok"] is True
