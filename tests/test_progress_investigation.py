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
def test_refining_a_work_item_keeps_its_status_hold_evidence_and_source(tmp_path, operation):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "owner", "projectRoot": str(tmp_path)}
    item = {"id": "review", "title": "Check appearance", "status": "in_progress", "deferSceneSave": True,
            "investigation": {"targetRefs": ["CoatA"], "currentQuestion": "Inspect coat"}}
    original = gateway.replace_agent_progress({**scope, "items": [item]})["items"][0]
    gateway._append_jsonl(gateway.agent_progress_log_path, "vrcforge.agent_progress.v1", {
        **scope, "progressId": "review", "event": "progress_updated", "pendingVisualReviewIds": ["review-A"]})
    source = {"name": "wardrobe", "file": "references/fit.md", "version": "1", "start": 27}
    cache = gateway._runtime_session_state.todo_knowledge_source
    cache("owner", str(tmp_path), {"review"}, original, delivered=source)
    investigation = {"targetRefs": ["CoatA/Mesh"], "currentQuestion": "Inspect sleeve"}
    if operation == "update":
        current = gateway.update_agent_progress("review", {**scope, "investigation": investigation})["progress"]
    else:
        current = gateway.replace_agent_progress({**scope, "items": [{"id": "review", "title": item["title"],
                                                                      "investigation": investigation}]})["items"][0]
    assert current["status"] == "in_progress" and current["deferSceneSave"]
    assert current["pendingVisualReviewIds"] == ["review-A"]
    assert gateway._scene_persistence_hold_reason("owner", str(tmp_path))
    assert cache("owner", str(tmp_path), {"review"}, current) == {
        "name": "wardrobe", "file": "references/fit.md", "version": "1", "offset": 27}


@pytest.mark.parametrize("replacement", ["new_id", "clear_and_reuse", "anonymous"])
def test_replacing_the_work_drops_its_evidence_and_source_even_with_a_shared_renderer(tmp_path, replacement):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "owner", "projectRoot": str(tmp_path)}
    common = {"title": "Check appearance", "completionChecks": [{"tool": "read_object", "result": {"ok": True}}]}
    first = {**common, "investigation": {"targetRefs": ["CoatA", "Body"]}, "status": "completed"}
    if replacement != "anonymous":
        first["id"] = "work-A"
    original, = gateway.replace_agent_progress({**scope, "items": [first]})["items"]
    old_id = original["progressId"]
    gateway._append_jsonl(gateway.agent_progress_log_path, "vrcforge.agent_progress.v1", {
        **scope, "progressId": old_id, "event": "progress_updated", "completionEvidence": {"0": "coat-A-receipt"}})
    source = {"name": "guide", "file": "SKILL.md", "version": "1"}
    cache = gateway._runtime_session_state.todo_knowledge_source
    cache("owner", str(tmp_path), {old_id}, original, delivered=source)
    second = {**common, "investigation": {"targetRefs": ["CoatB", "Body"]}}
    if replacement == "clear_and_reuse":
        gateway.replace_agent_progress({**scope, "items": []})
        second["id"] = old_id
    elif replacement == "new_id":
        second["id"] = "work-B"
    current, = gateway.replace_agent_progress({**scope, "items": [second]})["items"]
    assert current["status"] == "pending" and not current["completionEvidence"]
    assert (current["progressId"] == old_id) == (replacement == "clear_and_reuse")
    assert not cache("owner", str(tmp_path), {current["progressId"]}, current)
    if replacement == "clear_and_reuse":
        fresh = {**source, "file": "references/coat-B.md"}
        cache("owner", str(tmp_path), {old_id}, current, delivered=fresh)
        cache("owner", str(tmp_path), {old_id}, original, delivered=source)
        assert cache("owner", str(tmp_path), {old_id}, current) == fresh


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
            "candidates", "lastAttempt", "next", "deliveryRefs", "remaining", "useOutcomes"}
