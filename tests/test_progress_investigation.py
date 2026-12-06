import pytest

from agent_gateway import AgentGateway
from unity_tool_schema_projection import canonical_unity_read_tool_input_schema


@pytest.mark.parametrize("operation", ["update", "replace"])
def test_work_summary_replacement_keeps_task_ownership_and_explicit_clear_survives_replay(tmp_path, operation):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "owner", "projectRoot": str(tmp_path)}
    investigation = {"desired": "Arm remains visible", "feedbackRefs": ["question-1"], "targetRefs": ["Arm"],
                     "candidates": [{"controlRef": "sleeve", "purpose": "reveal arm"}],
                     "lastAttempt": {"actionRef": "capture-1", "effect": "sleeve blocks arm"}}
    original = gateway.create_agent_progress({**scope, "title": "Review", "investigation": investigation,
                                              "deferSceneSave": True})["progress"]
    assert original["investigation"] == investigation
    item_id = original["progressId"]

    def change(**fields):
        if operation == "update":
            result = gateway.update_agent_progress(item_id, {**scope, **fields})
            row = result["progress"]
        else:
            result = gateway.replace_agent_progress({**scope, "items": [{"id": item_id, "title": "Review arm", **fields}]})
            row = result["items"][0]
        assert result["readbackVerified"]
        return row

    assert change(title="Review arm")["investigation"] == investigation
    revised = {"targetRefs": ["Arm", "Sleeve"], "observed": "outer sleeve is visible"}
    assert change(investigation=revised)["investigation"] == revised
    assert change()["deferSceneSave"]
    for empty in (None, {}):
        assert "investigation" not in change(investigation=empty)
        reloaded = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
        [row] = reloaded.list_agent_progress(session_id="owner")["items"]
        assert "investigation" not in row and row["deferSceneSave"]
        change(investigation=revised)


@pytest.mark.parametrize("operation", ["update", "replace"])
def test_reused_id_and_title_for_new_target_start_with_fresh_evidence(tmp_path, operation):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "owner", "projectRoot": str(tmp_path)}
    old = {"id": "review", "title": "Check appearance", "status": "completed",
           "completionChecks": [{"tool": "read_object", "result": {"ok": True}}],
           "investigation": {"targetRefs": ["Avatar/Arm"], "remaining": ["observe arm"]}}
    gateway.replace_agent_progress({**scope, "items": [old]})
    gateway._append_jsonl(gateway.agent_progress_log_path, "vrcforge.agent_progress.v1", {
        **scope, "progressId": "review", "event": "progress_updated", "deferSceneSave": True,
        "completionEvidence": {"0": "arm-readback"}, "pendingVisualReviewIds": ["arm-question"],
        "rejectedVisualActionIds": ["arm-image"]})
    update = {"investigation": {"targetRefs": ["Avatar/Boot"]}, "completionChecks": old["completionChecks"]}
    if operation == "update":
        row = gateway.update_agent_progress("review", {**scope, **update})["progress"]
    else:
        row = gateway.replace_agent_progress({**scope, "items": [{"id": "review", "title": old["title"], **update}]})["items"][0]
    assert row["investigation"] == update["investigation"]
    assert row["status"] == "pending"
    assert not any(row.get(key) for key in ("deferSceneSave", "completionEvidence", "pendingVisualReviewIds",
                                             "rejectedVisualActionIds"))


def test_cleared_summary_and_renamed_task_keep_an_explicit_deferral(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    item = gateway.create_agent_progress({"title": "Inspect", "investigation": {"targetRefs": ["Arm"]},
                                         "deferSceneSave": True, "completionChecks": [
                                             {"tool": "read_arm", "result": {"visible": True}}]})["progress"]
    gateway.update_agent_progress(item["progressId"], {"investigation": None})
    renamed = gateway.update_agent_progress(item["progressId"], {"title": "Inspect the sleeve"})["progress"]
    assert renamed["deferSceneSave"] is True
    assert renamed["completionChecks"] == item["completionChecks"]
    assert "investigation" not in renamed


def test_reusing_an_id_after_removing_the_task_starts_without_its_investigation(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    item = {"id": "review", "title": "Review"}
    gateway.replace_agent_progress({"items": [{**item, "investigation": {"targetRefs": ["Arm"]}, "deferSceneSave": True}]})
    gateway.replace_agent_progress({"items": []})
    [row] = gateway.replace_agent_progress({"items": [item]})["items"]
    assert "investigation" not in row and not row.get("deferSceneSave")


def test_app_and_native_progress_inputs_preserve_update_omission(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import dashboard_server as dashboard

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    monkeypatch.setattr(dashboard, "AGENT_GATEWAY", gateway)
    route = "/api/app/agent/progress"
    scope = {"sessionId": "owner", "projectRoot": str(tmp_path)}
    with TestClient(dashboard.app) as client:
        row = client.post(route, json={**scope, "title": "Review", "status": "in_progress",
                                         "investigation": {"next": "capture close up"}, "deferSceneSave": True}).json()["progress"]
        path = route + "/" + row["progressId"]
        assert client.post(path, json={**scope, "summary": "Inspecting"}).json()["progress"]["investigation"] == row["investigation"]
        cleared = client.post(path, json={**scope, "investigation": None}).json()["progress"]
        assert "investigation" not in cleared and cleared["deferSceneSave"] and cleared["status"] == "in_progress"
    for name in ("create", "update", "replace"):
        schema = canonical_unity_read_tool_input_schema("vrcforge_progress_" + name)
        props = schema["properties"]["items"]["items"]["properties"] if name == "replace" else schema["properties"]
        assert set(props["investigation"]["properties"]) == {
            "desired", "feedbackRefs", "targetRefs", "observed", "currentQuestion",
            "candidates", "lastAttempt", "next", "deliveryRefs", "remaining"}
