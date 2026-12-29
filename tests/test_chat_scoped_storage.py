from backend.sessions import attachments as chat_attachments
from backend.sessions import project_index as chat_project_index
from backend.sessions import timeline as chat_timeline
from backend.sessions import transcripts
from backend.transport.http import chats as chat_routes

import asyncio
import json
from unittest.mock import AsyncMock, Mock
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient

from agent_runtime_event_projection import project_runtime_turn_event
from backend.common import atomic_io
import chat_transcript_archive as archive
from dashboard_api_models import SingleChatTranscriptRequest


def agent(item_id):
    return {"id": item_id, "type": "agent", "response": {
        "steps": [{"result": "result " * 12_000}],
        "plan": {"reply": "Done", "summary": "Done", "planner": "runtime", "shellNeeded": False},
    }}


def user(item_id):
    return {"id": item_id, "type": "user", "text": f"message {item_id}"}


def write_store(path, chats):
    packed, pending = archive.encode_chats(chats)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 2, "chats": packed}), encoding="utf-8")
    for digest, entry in pending.items():
        blob = archive.blob_path(path, digest)
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(entry["data"])
    return packed


@pytest.fixture
def chat_store(tmp_path, monkeypatch):
    from backend.host import composition as server

    app_path = tmp_path / "app" / "chat-transcripts.json"
    index_path = app_path.with_name("chat-projects.json")
    project = tmp_path / "project"
    project.mkdir()
    project_path = project / ".vrcforge" / "chat-transcripts.json"
    monkeypatch.setattr(chat_project_index, "chat_transcripts_path", lambda: app_path)
    monkeypatch.setattr(chat_project_index, "chat_project_index_path", lambda: index_path)
    monkeypatch.setattr(chat_project_index, "CHAT_REQUESTED_PROJECT_PATHS", {})
    monkeypatch.setattr(transcripts, "CHAT_SAVE_RECEIPTS", {})
    monkeypatch.setattr(server.chat_actions, "capture_memory", lambda *_: {})

    class FakeVault:
        def retain_chat(self, *_):
            return {}

    monkeypatch.setattr(chat_attachments, "chat_attachment_vault_store", FakeVault)
    archive_reads = []
    real_read_blob = archive._read_blob

    def read_blob(path, ref, **kwargs):
        archive_reads.append(ref["itemId"])
        return real_read_blob(path, ref, **kwargs)

    monkeypatch.setattr(archive, "_read_blob", read_blob)
    return TestClient(server.app), app_path, index_path, project, project_path, archive_reads


def test_catalog_and_pages_read_only_the_selected_page(chat_store):
    client, app_path, index_path, project, project_path, archive_reads = chat_store
    write_store(app_path, [{"id": "unopened", "title": "Unopened", "items": [agent("unopened-item")]}])
    recent = [user(str(index)) for index in range(13)]
    recent[-1].update(queueStatus="queued", clientTurnId="turn", queueEnvelope={"sessionId": "session"})
    reply = agent("latest-reply")
    write_store(project_path, [{
        "id": "selected", "title": "Selected", "isTestChat": True, "sessionReadOnly": True, "projectPath": "stale",
        "items": [agent("old-reply"), *recent, reply],
    }])
    before = {path: path.read_bytes() for path in (app_path, project_path)}

    catalog = client.get("/api/app/chats", params={"catalog": "1", "projectPath": str(project)}).json()
    assert not catalog["writeBlocked"]
    assert [(row["id"], row["sourceProjectPath"]) for row in catalog["entries"]] == [
        ("unopened", ""), ("selected", str(project)),
    ]
    assert catalog["entries"][1]["isTestChat"]
    assert "sessionReadOnly" not in catalog["entries"][1]
    assert catalog["pendingChatIds"] == ["selected"]
    assert archive_reads == []

    scope = {"chatId": "selected", "chatProjectPath": str(project)}
    first = client.get("/api/app/chats", params=scope).json()
    assert "sessionReadOnly" not in first["chats"][0]
    assert first["chats"][0]["items"][:-1] == recent[-11:]
    assert first["chats"][0]["items"][-1]["response"]["steps"] == [{"detailRef": {
        "chatId": "selected", "itemId": reply["id"], "projectPath": str(project), "stepIndex": 0}}]
    assert first["hasOlder"] and first["nextBefore"]
    assert archive_reads == ["latest-reply"]

    page = client.get("/api/app/chats", params={**scope, "before": first["nextBefore"], "snapshotPage": "1"}).json()
    older = json.loads(page["text"])
    assert older["chats"][0]["items"][1:] == recent[:2]
    assert older["chats"][0]["items"][0]["response"]["steps"][0]["detailRef"]["itemId"] == "old-reply"
    assert not older["hasOlder"] and older["nextBefore"] is None
    assert archive_reads == ["latest-reply", "old-reply"]

    full = client.get("/api/app/chats", params={**scope, "full": "1"}).json()
    assert full["chats"][0]["sessionReadOnly"] is True
    assert full["chats"][0]["items"] == [agent("old-reply"), *recent, reply]
    assert full["chatDigests"]["selected"] and full["chatMetadataShapes"]["selected"]
    assert archive_reads == ["latest-reply", "old-reply", "old-reply", "latest-reply"]
    assert not index_path.exists()
    assert app_path.read_bytes() == before[app_path]
    migrated = json.loads(project_path.read_bytes())
    assert migrated["chats"][0].pop("compactionRecoveryRefs") == []
    assert migrated == json.loads(before[project_path])


def test_browsing_in_both_directions_and_locating_a_message(chat_store):
    client, path, _, _, _, _ = chat_store
    write_store(path, [{"id": "long", "items": [user(str(index)) for index in range(50)]}])

    def load(cursor=None):
        query = {"chatId": "long"}
        if cursor is not None:
            query["before"] = cursor
        response = client.get("/api/app/chats", params=query)
        assert response.status_code == 200
        snapshot = response.json()
        return snapshot, [item["id"] for item in snapshot["chats"][0]["items"]]

    latest, ids = load()
    assert [turn["id"] for turn in latest["navigationTurns"]] == [str(index) for index in range(50)]
    assert all(set(turn) == {"id", "preview"} for turn in latest["navigationTurns"])
    assert ids == [str(index) for index in range(38, 50)] and latest["nextAfter"] is None
    older, ids = load(latest["nextBefore"])
    assert ids == [str(index) for index in range(26, 38)]
    assert older["lastActionable"] == {"editableUser": "49", "retry": "49"}
    assert load(older["nextAfter"])[1] == [str(index) for index in range(38, 50)]
    target, ids = load(json.dumps(["long", "4", "around"]))
    assert ids == [str(index) for index in range(4, 16)]
    assert load(target["nextBefore"])[1] == ["0", "1", "2", "3"]


def test_missing_indexed_project_allows_delete_of_its_app_owned_chat(chat_store):
    client, app_path, index_path, project, _, _ = chat_store
    project.rmdir()
    removed = {"id": "removed", "projectPath": str(project), "items": [agent("removed-item")]}
    survivor = {"id": "survivor", "items": [user("survivor-item")]}
    write_store(app_path, [removed, survivor])
    index_path.write_text(json.dumps({"version": 1, "projectPaths": [str(project)]}), encoding="utf-8")

    catalog = client.get("/api/app/chats", params={"catalog": "1"}).json()
    assert not catalog["writeBlocked"]
    assert catalog["recoveries"] == []
    assert [(entry["id"], entry["sourceProjectPath"]) for entry in catalog["entries"]] == [
        ("removed", ""), ("survivor", ""),
    ]
    selected = client.get("/api/app/chats", params={"chatId": "removed", "chatProjectPath": str(project), "full": "1"})
    assert selected.json()["chats"] == [removed]

    result = client.post("/api/app/chats/single", json={
        "chatId": "removed", "projectPath": str(project), "delete": True, "sourceRevisions": catalog["sources"],
    })
    assert result.status_code == 200, result.text
    assert result.json()["archiveCleanup"]["deletedCount"] == 1
    assert json.loads(app_path.read_text(encoding="utf-8"))["chats"] == [survivor]
    assert json.loads(index_path.read_text(encoding="utf-8"))["projectPaths"] == []
    assert not project.exists()


def test_missing_indexed_project_allows_whole_store_delete(chat_store):
    client, app_path, index_path, project, _, _ = chat_store
    project.rmdir()
    write_store(app_path, [{"id": "removed", "projectPath": str(project), "items": [user("removed-item")]}])
    index_path.write_text(json.dumps({"version": 1, "projectPaths": [str(project)]}), encoding="utf-8")

    loaded = client.get("/api/app/chats").json()
    assert not loaded["writeBlocked"]
    result = client.post("/api/app/chats", json={"chats": [], "sourceRevisions": loaded["sources"]})
    assert result.status_code == 200, result.text
    assert json.loads(app_path.read_text(encoding="utf-8"))["chats"] == []
    assert json.loads(index_path.read_text(encoding="utf-8"))["projectPaths"] == []
    assert not project.exists()


def test_single_delete_acknowledges_project_chat_already_removed_from_disk(chat_store):
    client, app_path, index_path, project, project_path, _ = chat_store
    write_store(project_path, [{"id": "gone", "items": [user("gone-item")]}])
    index_path.parent.mkdir()
    index_path.write_text(json.dumps({"version": 1, "projectPaths": [str(project)]}), encoding="utf-8")
    before = client.get("/api/app/chats", params={"catalog": "1"}).json()
    project_path.unlink()
    project_path.parent.rmdir()
    project.rmdir()

    result = client.post("/api/app/chats/single", json={
        "chatId": "gone", "projectPath": str(project), "delete": True, "sourceRevisions": before["sources"],
    })
    assert result.status_code == 200, result.text
    assert json.loads(index_path.read_text(encoding="utf-8"))["projectPaths"] == []
    assert not app_path.exists() and not project.exists()


def test_unmounted_project_allows_healthy_writes_but_preserves_its_index_and_app_chat(chat_store, monkeypatch):
    from backend.host import composition as server

    client, app_path, index_path, project, _, _ = chat_store
    project.rmdir()
    unmounted_chat = {"id": "offline", "projectPath": str(project), "items": [user("offline-item")]}
    healthy_chat = {"id": "healthy", "items": [user("healthy-item")]}
    scoped_chat = {"id": "scoped", "items": [user("scoped-item")]}
    write_store(app_path, [unmounted_chat, healthy_chat, scoped_chat])
    index_path.write_text(json.dumps({"version": 1, "projectPaths": [str(project)]}), encoding="utf-8")
    real_classify = chat_project_index.classify_project_path
    monkeypatch.setattr(chat_project_index, "classify_project_path", lambda path: "unmounted" if path == project else real_classify(path))
    vault = Mock()
    monkeypatch.setattr(chat_attachments, "chat_attachment_vault_store", lambda: vault)

    loaded = client.get("/api/app/chats").json()
    assert not loaded["writeBlocked"]
    assert any(source.get("reason") == "project_unmounted" and source["indexed"] for source in loaded["sources"])
    assert client.post("/api/app/chats/single", json={
        "chatId": "offline", "projectPath": str(project), "delete": True, "sourceRevisions": loaded["sources"],
    }).status_code == 409
    scoped = client.post("/api/app/chats/single", json={
        "chatId": "scoped", "delete": True, "sourceRevisions": loaded["sources"],
    })
    assert scoped.status_code == 200, scoped.text
    loaded = client.get("/api/app/chats").json()
    result = client.post("/api/app/chats", json={"chats": [unmounted_chat], "sourceRevisions": loaded["sources"]})
    assert result.status_code == 200, result.text
    # Its app-owned copy was fully read and contains just one inline user item.
    assert json.loads(app_path.read_text(encoding="utf-8"))["chats"] == [
        {**unmounted_chat, "compactionRecoveryRefs": []},
    ]
    assert json.loads(index_path.read_text(encoding="utf-8"))["projectPaths"] == [str(project)]
    assert not project.exists()
    assert vault.mock_calls == [], "unreadable project chat attachments must remain retained"


def patch_request(loaded, *, title, project_path="", move_to=None):
    chat = loaded["chats"][0]
    operations = [{"op": "replace", "path": "/title", "value": title}]
    if move_to is not None:
        operations.append({"op": "add", "path": "/projectPath", "value": str(move_to)})
    return {
        "chatId": chat["id"], "projectPath": project_path, "sourceRevisions": [loaded["sourceRevision"]],
        "chatPatch": {"baseDigest": loaded["chatDigests"][chat["id"]], "metadataPatch": operations,
                      "itemOrder": [item["id"] for item in chat["items"]], "itemPatches": {}, "newItems": {}},
    }


def test_partial_owner_patches_title_and_visible_message_without_touching_unloaded_history(chat_store):
    client, app_path, _, _, _, _ = chat_store
    hidden = agent("tool-outside-window")
    hidden["response"]["steps"][0]["result"] = "unique fixture tool output " * 80000
    rows = [hidden, *[user(str(index)) for index in range(40)]]
    write_store(app_path, [{"id": "sparse", "title": "original", "items": rows}])
    scope = {"chatId": "sparse", "chatProjectPath": ""}
    owner = client.get("/api/app/chats", params={**scope, "owner": "1"}).json()
    full = client.get("/api/app/chats", params={**scope, "full": "1"}).json()
    assert owner["chatDigests"] == full["chatDigests"]
    assert owner["itemOrder"] == [item["id"] for item in rows]
    assert owner["chats"][0]["items"] == rows[-12:]
    assert "unique fixture" not in json.dumps(owner)
    request = patch_request(owner, title="renamed")
    request["displayPatch"] = True
    request["chatPatch"].update(itemOrder=[*owner["itemOrder"], "append"],
                                itemPatches={"38": [{"op": "replace", "path": "/text", "value": "edited"}]},
                                newItems={"append": user("append")})
    client.post("/api/app/chats/single", json=request).raise_for_status()
    restored = client.get("/api/app/chats", params={**scope, "full": "1"}).json()["chats"][0]
    assert restored["title"] == "renamed"
    assert restored["items"] == [*rows[:-2], {**rows[-2], "text": "edited"}, rows[-1], user("append")]
    print("HTTP owner/full JSON bytes", len(json.dumps(owner).encode()), len(json.dumps(full).encode()))


def test_owner_patch_updates_paired_tool_events_in_an_archived_reply(chat_store):
    client, app_path, _, _, _, _ = chat_store
    reply = agent("archived-reply")
    step = reply["response"]["steps"][0]
    step.update(actionId="action", kind="skill")
    reply["timeline"] = [
        *[{"id": f"phase-{index}", "kind": "phase", "sequence": index, "payload": {}} for index in range(24)],
        {"id": "call", "kind": "tool_call", "sequence": 24, "payload": {"actionId": "action"}},
        {"id": "result", "kind": "tool_result", "sequence": 25, "payload": {"actionId": "action"}},
    ]
    write_store(app_path, [{"id": "chat", "title": "original", "items": [reply]}])

    scope = {"chatId": "chat"}
    owner = client.get("/api/app/chats", params={**scope, "owner": "1"}).json()
    displayed = owner["chats"][0]["items"][0]
    call_index, result_index = len(displayed["timeline"]) - 2, len(displayed["timeline"]) - 1
    assert [event["payload"]["detailRef"]["stepIndex"] for event in displayed["timeline"][-2:]] == [0, 0]
    assert displayed["displaySource"] == displayed["response"]["timelineSource"]

    request = patch_request(owner, title="updated")
    request["displayPatch"] = True
    request["chatPatch"]["itemPatches"] = {reply["id"]: [
        {"op": "remove", "path": f"/timeline/{result_index}/payload/detailRef/stepIndex"},
        {"op": "remove", "path": f"/timeline/{call_index}/payload/detailRef/stepIndex"},
        {"op": "remove", "path": "/displaySource/projectPath"},
        {"op": "remove", "path": "/response/timelineSource/projectPath"},
        {"op": "add", "path": f"/timeline/{call_index}/payload/summary", "value": "Call preserved"},
    ]}
    saved = client.post("/api/app/chats/single", json=request)
    assert saved.status_code == 200, saved.text

    stored = client.get("/api/app/chats", params={**scope, "full": "1"}).json()["chats"][0]
    assert stored["title"] == "updated"
    assert stored["items"][0]["response"]["steps"] == [step]
    reply["timeline"][-2]["payload"]["summary"] = "Call preserved"
    assert stored["items"][0]["timeline"] == reply["timeline"]


@pytest.mark.parametrize("marked", [False, True], ids=["short-replay", "truncated-replay"])
def test_display_only_update_keeps_legacy_typed_tool_result(chat_store, marked):
    client, path, _, _, _, _ = chat_store
    receipt = {"ok": True, "readback": {"verified": True}}
    reply = {
        "id": "reply", "type": "agent",
        "response": {
            "sessionId": "session", "turnId": "turn", "clientTurnId": "request",
            "plan": {"reply": "Before", "summary": "Before", "planner": "runtime", "shellNeeded": False},
            "skill": {"ok": True, "tool": "inspect", "result": receipt},
            "write": {"ok": True, "tool": "apply", "result": receipt}, "result": receipt,
        },
    }
    write_store(path, [{"id": "chat", "title": "Chat", "sessionId": "session", "items": [reply]}])

    scope = {"chatId": "chat"}
    owner = client.get("/api/app/chats", params={**scope, "owner": "1"}).json()
    request = patch_request(owner, title="Chat")
    request["displayPatch"] = True
    request["chatPatch"]["itemPatches"] = {"reply": [
        {"op": "remove", "path": "/response/skill"},
        {"op": "remove", "path": "/response/write"},
        {"op": "replace", "path": "/response/plan/reply", "value": "Resumed"},
    ]}
    if marked:
        request["chatPatch"]["itemPatches"]["reply"].append({"op": "add", "path": "/response/displayTurn", "value": True})
    saved = client.post("/api/app/chats/single", json=request)
    assert saved.status_code == 200, saved.text

    stored = client.get("/api/app/chats", params={**scope, "full": "1"}).json()["chats"][0]["items"][0]["response"]
    assert stored["plan"]["reply"] == "Resumed"
    assert stored["skill"] == reply["response"]["skill"]
    assert stored["write"] == reply["response"]["write"]
    assert stored["result"] == receipt


def test_branch_edit_failure_recovers_removed_archived_and_inline_tools(chat_store):
    client, path, _, _, _, _ = chat_store
    legacy = agent("legacy")
    legacy["response"]["steps"] = [{"tool": "legacy", "result": "private legacy tool result"}]
    old = [user("kept"), user("edit"), agent("large"), legacy]
    write_store(path, [{"id": "branch", "title": "before", "items": old}])
    scope = {"chatId": "branch", "chatProjectPath": "", "owner": "1"}
    before = client.get("/api/app/chats", params=scope).json()
    req = patch_request(before, title="edited")
    req.update(displayPatch=True, branchEditId="retry-1")
    req["chatPatch"].update(itemOrder=["kept", "retry"], newItems={"retry": user("retry")})
    client.post("/api/app/chats/single", json=req).raise_for_status()
    working = client.get("/api/app/chats", params=scope).json()
    assert working["itemOrder"] == ["kept", "retry"]
    assert "private legacy tool result" not in json.dumps(working)
    restore = patch_request(working, title="before")
    restore.update(displayPatch=True, branchEditId="retry-1", restoreBranch=True)
    restore["chatPatch"].update(itemOrder=before["itemOrder"], newItems={
        item["id"]: item for item in before["chats"][0]["items"] if item["id"] != "kept"})
    client.post("/api/app/chats/single", json=restore).raise_for_status()
    restored = client.get("/api/app/chats", params={"chatId": "branch", "full": "1"}).json()["chats"][0]
    assert restored["items"] == old
    assert "branchUndo" not in json.loads(path.read_bytes())


def test_single_patch_in_place_reads_only_its_store_and_reuses_archive(chat_store, monkeypatch):
    from backend.host import composition as server

    client, _, index_path, project, project_path, _ = chat_store
    other = project.with_name("another_project")
    other.mkdir()
    other_path = other / ".vrcforge" / "chat-transcripts.json"
    write_store(project_path, [{"id": "selected", "title": "Selected", "items": [agent("prior")]}])
    write_store(other_path, [{"id": "other", "items": [agent("other")]}])
    index_path.parent.mkdir()
    index_path.write_text(json.dumps({"version": 1, "projectPaths": [str(project), str(other)]}))
    client.get("/api/app/chats", params={"catalog": "1"}).raise_for_status()
    loaded = client.get("/api/app/chats", params={
        "chatId": "selected", "chatProjectPath": str(project), "full": "1",
    }).json()

    read_source = transcripts._read_packed_chat_source
    visited = []

    def traced(target, *args, **kwargs):
        visited.append(target.path)
        return read_source(target, *args, **kwargs)

    def unexpected_decompression(*args, **kwargs):
        pytest.fail("the unchanged shard was already verified by the full read")

    monkeypatch.setattr(transcripts, "_read_packed_chat_source", traced)
    monkeypatch.setattr(archive.gzip, "GzipFile", unexpected_decompression)
    body = patch_request(loaded, title="Renamed", project_path=str(project))
    response = client.post("/api/app/chats/single", json=body)

    assert response.status_code == 200, response.text
    assert visited == [project_path, index_path]
    packed = json.loads(project_path.read_text())["chats"][0]
    assert packed["title"] == "Renamed"
    assert archive.is_archived_item(packed["items"][0])


def test_scoped_write_race_and_delete_preserve_unopened_records_and_archives(chat_store):
    client, app_path, _, _, _, archive_reads = chat_store
    original = write_store(app_path, [
        {"id": "selected", "title": "Selected", "items": [agent("selected-item"), *[user(str(i)) for i in range(13)]]},
        {"id": "unopened", "title": "Unopened", "items": [agent("unopened-item")]},
    ])
    unopened_ref = original[1]["items"][0][archive.REF_FIELD]
    unopened_blob = archive.blob_path(app_path, unopened_ref["digest"])
    original_blob = unopened_blob.read_bytes()
    page = client.get("/api/app/chats", params={"chatId": "selected"}).json()
    loaded = client.get("/api/app/chats", params={"chatId": "selected", "full": "1"}).json()
    assert page["nextBefore"]

    barrier = Barrier(2)

    def write(title):
        barrier.wait(timeout=5)
        return client.post("/api/app/chats/single", json=patch_request(loaded, title=title))

    with ThreadPoolExecutor(2) as executor:
        results = list(executor.map(write, ["First writer", "Second writer"]))
    assert sorted(result.status_code for result in results) == [200, 409]
    assert next(result for result in results if result.status_code == 409).json()["detail"]["code"] == "chat_store_snapshot_changed"
    success = next(result for result in results if result.status_code == 200).json()
    assert success["chatDigests"]["selected"] != loaded["chatDigests"]["selected"]
    assert client.get("/api/app/chats", params={"chatId": "selected", "before": page["nextBefore"]}).status_code == 200
    assert json.loads(app_path.read_text(encoding="utf-8"))["chats"][1] == original[1]
    assert unopened_blob.read_bytes() == original_blob

    removed = client.post("/api/app/chats/single", json={
        "chatId": "selected", "sourceRevisions": success["sourceRevisions"], "delete": True,
    })
    assert removed.status_code == 200
    assert removed.json()["archiveCleanup"]["deletedCount"] == 1
    assert json.loads(app_path.read_text(encoding="utf-8"))["chats"] == [original[1]]
    assert unopened_blob.read_bytes() == original_blob
    assert "unopened-item" not in archive_reads


def test_scope_move_uses_destination_revision_and_preserves_other_chat(chat_store):
    client, app_path, index_path, project, project_path, archive_reads = chat_store
    write_store(app_path, [{"id": "selected", "title": "Selected", "items": [agent("selected-item")]}])
    other = write_store(project_path, [{"id": "other", "items": [agent("other-item")]}])[0]
    loaded = client.get("/api/app/chats", params={"chatId": "selected", "full": "1"}).json()
    body = patch_request(loaded, title="Moved", move_to=project)
    assert client.post("/api/app/chats/single", json=body).status_code == 409
    assert len(json.loads(app_path.read_text(encoding="utf-8"))["chats"]) == 1
    assert json.loads(project_path.read_text(encoding="utf-8"))["chats"] == [other]

    catalog = client.get("/api/app/chats", params={"catalog": "1", "projectPath": str(project)}).json()
    body["sourceRevisions"] = catalog["sources"]
    moved = client.post("/api/app/chats/single", json=body)
    assert moved.status_code == 200
    assert json.loads(app_path.read_text(encoding="utf-8"))["chats"] == []
    assert json.loads(index_path.read_text(encoding="utf-8"))["projectPaths"] == [str(project)]
    rows = json.loads(project_path.read_text(encoding="utf-8"))["chats"]
    assert rows[0] == other and rows[1]["title"] == "Moved"
    full = client.get("/api/app/chats", params={"chatId": "selected", "chatProjectPath": str(project), "full": "1"}).json()
    assert full["chats"][0]["items"] == [agent("selected-item")]
    assert "other-item" not in archive_reads


def test_history_cursor_survives_other_chat_write_and_rejects_removed_anchor(chat_store):
    client, app_path, _, _, _, _ = chat_store
    items = [user(str(index)) for index in range(13)]
    write_store(app_path, [
        {"id": "selected", "title": "Selected", "items": items},
        {"id": "neighbor", "title": "Neighbor", "items": [user("neighbor")]},
    ])
    selected = {"chatId": "selected"}
    first = client.get("/api/app/chats", params=selected).json()
    older = {**selected, "before": first["nextBefore"]}
    neighbor = client.get("/api/app/chats", params={"chatId": "neighbor", "full": "1"}).json()
    assert client.post("/api/app/chats/single", json=patch_request(neighbor, title="Renamed neighbor")).status_code == 200
    response = client.get("/api/app/chats", params=older)
    assert response.status_code == 200
    assert response.json()["chats"][0]["items"] == items[:1]

    latest = client.get("/api/app/chats", params={**selected, "full": "1"}).json()
    compact = patch_request(latest, title="Compacted selected")
    compact["chatPatch"]["itemOrder"] = [item["id"] for item in items[2:]]
    assert client.post("/api/app/chats/single", json=compact).status_code == 200
    response = client.get("/api/app/chats", params=older)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "chat_store_snapshot_changed"


def test_cancelled_send_now_retries_do_not_push_conversation_out_of_history(chat_store):
    client, _, _, project, project_path, _ = chat_store
    prior = [user("older-page"), user("original-question"), agent("original-reply")]
    cancelled = [
        {**user(f"send-now-retry-{index}"), "queuedFrom": True, "composerQueued": True, "queueStatus": "cancelled"}
        for index in range(12)
    ]
    recent = [user(f"recent-{index}") for index in range(10)]
    items = prior + cancelled + recent
    write_store(project_path, [{"id": "selected", "title": "Selected", "items": items}])
    scope = {"chatId": "selected", "chatProjectPath": str(project)}

    latest = client.get("/api/app/chats", params=scope).json()
    assert [row["id"] for row in latest["chats"][0]["items"]] == [row["id"] for row in prior[1:] + recent]
    assert latest["chats"][0]["items"][-len(recent):] == recent
    older = client.get("/api/app/chats", params={**scope, "before": latest["nextBefore"]}).json()
    assert older["chats"][0]["items"] == prior[:1]
    assert older["nextBefore"] is None
    full = client.get("/api/app/chats", params={**scope, "full": "1"}).json()
    assert full["chats"][0]["items"] == prior + recent


def test_cancelled_queue_is_absent_from_saved_and_visible_history(chat_store):
    client, _, _, project, project_path, _ = chat_store
    cancelled = {**user("cancelled"), "clientTurnId": "followup", "queuedFrom": True, "composerQueued": True,
                 "queueStatus": "cancelled", "queueEnvelope": {"queueId": "followup_02"}}
    items = [user("sent"), cancelled]
    write_store(project_path, [{"id": "selected", "title": "Selected", "items": items}])
    page = client.get("/api/app/chats", params={"chatId": "selected", "chatProjectPath": str(project)}).json()
    assert page["chats"][0]["items"] == [user("sent")]
    assert page["lastActionable"] == {"editableUser": "sent", "retry": "sent"}


def test_cancelled_turn_and_queue_cannot_reappear_via_late_save(chat_store, tmp_path, monkeypatch):
    from backend.host import composition as server
    from backend.host.gateway import AgentGateway

    client, app_path, *_ = chat_store
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    owner = {"sessionId": "session", "clientTurnId": "active", "turnId": "server-turn"}
    gateway.runtime_runs.append({**owner, "event": "runtime_turn_completed", "status": "cancelled", "dispatchStopped": True})
    queue = gateway.turns.steering
    entry = queue.enqueue_runtime_followup({"sessionId": "chat", "clientTurnId": "queued", "message": "withdrawn"})
    assert queue.cancel_runtime_followup(entry["queueId"], "chat")
    prior = {**user("kept"), "clientTurnId": "prior", "text": "identical"}
    items = [prior, {**user("cancelled"), "clientTurnId": "active", "text": "identical"},
             {**user("queued"), "clientTurnId": "queued", "queueStatus": "queued", "text": "withdrawn"},
             {"type": "agent", "id": "late", "response": {**owner, "plan": {
                 "summary": "", "reply": "late reply", "shellNeeded": False, "planner": "runtime"}}}]
    chat = {"id": "chat", "sessionId": "session", "items": items}
    result = client.post("/api/app/chats/single", json={"chatId": "chat", "chat": chat})
    assert result.status_code == 200, result.text
    assert json.loads(app_path.read_text(encoding="utf-8"))["chats"][0]["items"] == [prior]
    items[-1]["response"]["steps"] = agent("archived")["response"]["steps"]
    items[-1]["compactionRecovery"] = [{"sourceDigest": "a", "summaryDigest": "b", "summarySource": "model",
                                       "sourceEntries": [{"role": "agent", "text": "late reply"}]}]
    packed = write_store(app_path, [chat])
    stale_ref = packed[0]["items"][-1][archive.REF_FIELD]
    for query in ({}, {"owner": "1"}, {"full": "1", "context": "1"}):
        loaded = client.get("/api/app/chats", params={"chatId": "chat", **query})
        assert loaded.json()["chats"][0]["items"] == [prior]
    assert json.loads(app_path.read_text(encoding="utf-8"))["chats"][0]["compactionRecoveryRefs"] == []
    assert transcripts._read_chat_compaction_recovery("chat", "", [stale_ref], session_id="session") == []
    assert transcripts.sanitize_chat_transcript({**chat, "id": "other", "sessionId": "other"})["items"] == items


def test_create_registers_new_project_and_rejects_cross_scope_duplicate(chat_store):
    client, app_path, index_path, project, project_path, archive_reads = chat_store
    body = {"chatId": "new", "projectPath": str(project), "chat": {
        "id": "new", "projectPath": str(project), "items": [user("message")],
    }}
    result = client.post("/api/app/chats/single", json=body)
    assert result.status_code == 200
    assert json.loads(index_path.read_text(encoding="utf-8"))["projectPaths"] == [str(project)]
    assert not app_path.exists()
    before = project_path.read_bytes()

    duplicate = client.post("/api/app/chats/single", json={
        **body, "projectPath": "", "chat": {**body["chat"], "projectPath": ""},
    })
    assert duplicate.status_code == 409 and duplicate.json()["detail"]["code"] == "chat_already_exists"
    assert project_path.read_bytes() == before and not app_path.exists() and not archive_reads

    deleted = client.post("/api/app/chats/single", json={
        "chatId": "new", "projectPath": str(project), "delete": True,
        "sourceRevisions": result.json()["sourceRevisions"],
    })
    assert deleted.status_code == 200
    assert json.loads(index_path.read_text(encoding="utf-8"))["projectPaths"] == []
    assert json.loads(project_path.read_text(encoding="utf-8"))["chats"] == []


@pytest.mark.parametrize("operation", ["create", "patch", "move", "delete"])
def test_single_save_replays_committed_receipt_without_repeating_side_effects(chat_store, monkeypatch, operation):
    from backend.host import composition as server

    client, app_path, _, project, _, _ = chat_store
    chat = {"id": "selected", "title": "Selected", "items": [user("message")]}
    if operation == "create":
        body = {"chatId": "selected", "chat": chat}
    else:
        write_store(app_path, [chat])
        loaded = client.get("/api/app/chats", params={"chatId": "selected", "full": "1"}).json()
        body = patch_request(loaded, title="Updated", move_to=project if operation == "move" else None)
        if operation == "move":
            body["sourceRevisions"] = client.get("/api/app/chats", params={"catalog": "1", "projectPath": str(project)}).json()["sources"]
        if operation == "delete":
            body.pop("chatPatch")
            body["delete"] = True
    body.update(chatOriginId="single-save-origin", chatSaveId=f"single-{operation}")
    broadcast = AsyncMock()
    capture = Mock(return_value={})
    vault = Mock()
    vault.retain_chat.return_value = {}
    monkeypatch.setattr(server.EVENT_BUS, "broadcast", broadcast)
    monkeypatch.setattr(server.chat_actions, "capture_memory", capture)
    monkeypatch.setattr(chat_attachments, "chat_attachment_vault_store", lambda: vault)

    committed = client.post("/api/app/chats/single", json=body)
    assert committed.status_code == 200, committed.text
    replayed = client.post("/api/app/chats/single", json=body)
    assert replayed.status_code == 200, replayed.text
    assert replayed.json() == committed.json()
    assert sum(call.args[0] == "chatStorageChanged" for call in broadcast.await_args_list) == 1
    assert capture.call_count == (0 if operation == "delete" else 1)
    vault.retain_chat.assert_called_once()
    vault.retain.assert_not_called()
    distinct = client.post("/api/app/chats/single", json={**body, "chatSaveId": "different-save"})
    assert distinct.status_code == 409, distinct.text


@pytest.mark.parametrize("evicted", [False, True], ids=["receipt-hit", "receipt-evicted"])
def test_late_single_save_after_retry_preserves_newer_message(chat_store, monkeypatch, evicted):
    client, app_path, *_ = chat_store
    write_store(app_path, [{"id": "selected", "title": "Initial", "items": [user("initial")]}])
    endpoint = "/api/app/chats/single"

    def append_request(message):
        loaded = client.get("/api/app/chats", params={"chatId": "selected", "full": "1"}).json()
        body = patch_request(loaded, title=message)
        body.update(chatOriginId="queue", chatSaveId=message)
        body["chatPatch"]["itemOrder"].append(message)
        body["chatPatch"]["newItems"][message] = user(message)
        return body

    original = append_request("A")
    entered, release = Event(), Event()
    commit = transcripts.commit_single_chat

    def pause_first_a(request):
        if request.chat_save_id == "A" and not entered.is_set():
            entered.set()
            assert release.wait(timeout=30), "Original A was never released"
        return commit(request)

    monkeypatch.setattr(transcripts, "commit_single_chat", pause_first_a)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.post, endpoint, json=original)
        try:
            assert entered.wait(timeout=10), "Original A did not reach commit"
            retry = client.post(endpoint, json=original)
            assert retry.status_code == 200, retry.text
            newer = client.post(endpoint, json=append_request("B"))
            assert newer.status_code == 200, newer.text
            [saved_b] = json.loads(app_path.read_bytes())["chats"]
            assert saved_b["title"] == "B"
            assert saved_b["items"] == [user("initial"), user("A"), user("B")]
            if evicted:
                # B is the first of the 32 saves that displace A.
                revisions = newer.json()["sourceRevisions"]
                for index in range(31):
                    assert ("queue", "A") in transcripts.CHAT_SAVE_RECEIPTS
                    other = f"other-{index}"
                    saved = client.post(endpoint, json={
                        "chatId": other, "chat": {"id": other, "items": [user(other)]},
                        "chatOriginId": "queue", "chatSaveId": other,
                        "sourceRevisions": revisions,
                    })
                    assert saved.status_code == 200, saved.text
                    revisions = saved.json()["sourceRevisions"]
                assert ("queue", "A") not in transcripts.CHAT_SAVE_RECEIPTS
        finally:
            release.set()
        late = pending.result(timeout=10)

    if evicted:
        assert late.status_code == 409, late.text
        assert late.json()["detail"]["code"] == "chat_store_snapshot_changed"
    else:
        assert late.status_code == 200, late.text
        assert late.json() == retry.json()
    stored = json.loads(app_path.read_bytes())["chats"]
    assert [chat for chat in stored if chat["id"] == "selected"] == [saved_b]


def test_single_save_returns_receipt_before_notifications(chat_store, monkeypatch):
    from backend.host import composition as server

    async def save():
        request = SingleChatTranscriptRequest(
            chatId="selected", chat={"id": "selected", "items": [user("message")]},
            chatOriginId="single-async-origin", chatSaveId="single-async-save",
        )
        broadcast = AsyncMock()
        capture = Mock(return_value={})
        monkeypatch.setattr(server.EVENT_BUS, "broadcast", broadcast)
        monkeypatch.setattr(server.chat_actions, "capture_memory", capture)
        tasks = BackgroundTasks()
        receipt = await chat_routes.write_single_chat(request, tasks)
        assert receipt["ok"] and receipt["chatDigests"]["selected"]
        broadcast.assert_not_awaited()
        capture.assert_not_called()
        await tasks()
        broadcast.assert_awaited_once()
        capture.assert_called_once()
        replay_tasks = BackgroundTasks()
        assert await chat_routes.write_single_chat(request, replay_tasks) == receipt
        assert replay_tasks.tasks == []

    asyncio.run(save())


def duplicate_chat_sources(chat_store, *, archived_project=True):
    client, app_path, index_path, project, project_path, archive_reads = chat_store
    selected = {"id": "selected", "title": "Selected", "projectPath": str(project),
                "items": [agent("selected-item")]}
    app_path.parent.mkdir(parents=True, exist_ok=True)
    app_path.write_text(json.dumps({"version": 1, "chats": [selected, {
        "id": "app-neighbor", "items": [user("app-message")],
    }]}), encoding="utf-8")
    project_chats = [selected, {"id": "project-neighbor", "items": [agent("unopened-item")]}]
    if archived_project:
        write_store(project_path, project_chats)
    else:
        project_path.parent.mkdir(parents=True, exist_ok=True)
        project_path.write_text(json.dumps({"version": 1, "chats": project_chats}), encoding="utf-8")
    index_path.write_text(json.dumps({"version": 1, "projectPaths": [str(project)]}), encoding="utf-8")
    return selected


def test_catalog_compares_duplicate_chat_content_across_archive_encodings(chat_store):
    client, _, _, _, _, archive_reads = chat_store
    duplicate_chat_sources(chat_store)
    legacy = client.get("/api/app/chats").json()
    archive_reads.clear()
    catalog = client.get("/api/app/chats", params={"catalog": "1"}).json()
    assert not legacy["writeBlocked"]
    assert not catalog["writeBlocked"], catalog["recoveries"]
    assert [entry["id"] for entry in catalog["entries"]].count("selected") == 1
    assert "unopened-item" not in archive_reads


@pytest.mark.parametrize("operation", ["patch", "move", "delete"])
@pytest.mark.parametrize("archived_project", [False, True])
def test_single_save_coalesces_equivalent_sources_without_resurrecting_chat(chat_store, operation, archived_project):
    client, app_path, _, project, project_path, archive_reads = chat_store
    selected = duplicate_chat_sources(chat_store, archived_project=archived_project)
    destination = project.with_name("destination")
    destination.mkdir()
    catalog = client.get("/api/app/chats", params={"catalog": "1", "projectPath": str(destination)}).json()
    loaded = client.get("/api/app/chats", params={"chatId": "selected", "full": "1"}).json()
    body = patch_request(loaded, title="Changed", move_to=destination if operation == "move" else None)
    body["sourceRevisions"] = catalog["sources"]
    if operation == "delete":
        body.pop("chatPatch")
        body["delete"] = True
    neighbors = [json.loads(path.read_text(encoding="utf-8"))["chats"][1] for path in (app_path, project_path)]
    archive_reads.clear()
    result = client.post("/api/app/chats/single", json=body)
    assert result.status_code == 200, result.text
    after = client.get("/api/app/chats", params={"catalog": "1"}).json()
    assert not after["writeBlocked"], after["recoveries"]
    entries = [entry for entry in after["entries"] if entry["id"] == "selected"]
    assert len(entries) == (0 if operation == "delete" else 1)
    assert all(record["id"] != "selected" for record in json.loads(app_path.read_text())["chats"])
    for path, neighbor in zip((app_path, project_path), neighbors):
        assert neighbor in json.loads(path.read_text(encoding="utf-8"))["chats"]
    if operation != "delete":
        owner = str(destination if operation == "move" else project)
        assert entries[0]["sourceProjectPath"] == owner
        full = client.get("/api/app/chats", params={"chatId": "selected", "chatProjectPath": owner, "full": "1"}).json()
        assert full["chats"][0]["title"] == "Changed"
        assert full["chats"][0]["items"] == selected["items"]
    assert "unopened-item" not in archive_reads


def test_single_save_checks_duplicate_source_revision_before_removing_copy(chat_store):
    client, app_path, _, _, project_path, _ = chat_store
    duplicate_chat_sources(chat_store, archived_project=False)
    catalog = client.get("/api/app/chats", params={"catalog": "1"}).json()
    loaded = client.get("/api/app/chats", params={"chatId": "selected", "full": "1"}).json()
    body = patch_request(loaded, title="Changed")
    body["sourceRevisions"] = catalog["sources"]
    document = json.loads(project_path.read_text())
    document["chats"][1]["title"] = "Concurrent neighbor edit"
    project_path.write_text(json.dumps(document), encoding="utf-8")
    before = {path: path.read_bytes() for path in (app_path, project_path)}
    result = client.post("/api/app/chats/single", json=body)
    assert result.status_code == 409, result.text
    assert result.json()["detail"]["code"] == "chat_store_snapshot_changed"
    assert {path: path.read_bytes() for path in before} == before


def test_single_delete_preserves_conflicting_same_id_sources(chat_store):
    client, app_path, _, _, project_path, _ = chat_store
    duplicate_chat_sources(chat_store, archived_project=False)
    document = json.loads(project_path.read_text())
    document["chats"][0]["title"] = "Different conversation content"
    project_path.write_text(json.dumps(document), encoding="utf-8")
    catalog = client.get("/api/app/chats", params={"catalog": "1"}).json()
    assert catalog["writeBlocked"]
    before = {path: path.read_bytes() for path in (app_path, project_path)}
    result = client.post("/api/app/chats/single", json={
        "chatId": "selected", "delete": True, "sourceRevisions": catalog["sources"],
    })
    assert result.status_code == 409, result.text
    assert result.json()["detail"]["code"] == "chat_store_duplicate_id_conflict"
    assert {path: path.read_bytes() for path in before} == before


def test_duplicate_source_coalescing_rolls_back_all_sources_on_write_failure(chat_store, monkeypatch):
    from backend.host import composition as server

    client, app_path, index_path, _, project_path, _ = chat_store
    duplicate_chat_sources(chat_store)
    catalog = client.get("/api/app/chats", params={"catalog": "1"}).json()
    loaded = client.get("/api/app/chats", params={"chatId": "selected", "full": "1"}).json()
    body = patch_request(loaded, title="Changed")
    body["sourceRevisions"] = catalog["sources"]
    before = {path: path.read_bytes() for path in (app_path, index_path, project_path)}
    write = atomic_io.atomic_write_bytes
    failed = False

    def fail_second_source(path, data):
        nonlocal failed
        if path == project_path and not failed:
            failed = True
            assert app_path.read_bytes() != before[app_path]
            raise OSError("Injected project source write failure")
        return write(path, data)

    monkeypatch.setattr(atomic_io, "atomic_write_bytes", fail_second_source)
    result = client.post("/api/app/chats/single", json=body)
    assert result.status_code == 500 and failed
    assert {path: path.read_bytes() for path in before} == before

def test_display_page_resolves_repeated_action_from_exact_archived_message(chat_store):
    client, _, _, project, path, reads = chat_store
    steps = [{"index": i, "kind": "tool", "actionId": "same", "tool": "tool",
              "result": {"value": f"detail-only-{i}" + "x" * 1_100_000}} for i in range(2)]
    events = [{"id": str(i), "kind": "tool_result", "sequence": i, "timestamp": "2026-12-05T00:00:00Z",
               "payload": {"actionId": "same", "summary": str(i)}} for i in range(2)]
    record = {"id": "reply", "type": "agent", "response": {"steps": steps, "timeline": events,
              "plan": {"summary": "done", "reply": "done", "planner": "runtime", "shellNeeded": False, "steps": steps}}, "timeline": events}
    write_store(path, [{"id": "chat", "title": "Chat", "items": [record]}])
    query = {"chatId": "chat", "chatProjectPath": str(project)}
    response = client.get("/api/app/chats", params=query)
    print("ordinary page bytes", len(response.content))
    assert response.status_code == 200 and b"detail-only" not in response.content
    item = response.json()["chats"][0]["items"][0]
    assert "timeline" not in item["response"] and len(item["timeline"]) == 2
    for i, event in enumerate(item["timeline"]):
        detail = client.post("/api/app/agent/tool-detail", json=event["payload"]["detailRef"])
        assert detail.status_code == 200 and detail.json()["step"]["result"] == steps[i]["result"]
        assert f"detail-only-{1-i}".encode() not in detail.content
        print("single detail bytes", len(detail.content))
    assert reads == ["reply"] * 3


def test_completed_real_gateway_turn_saves_from_light_response_and_reopens_exact_tool(chat_store, tmp_path, monkeypatch):
    from backend.host import composition as server
    from tests.test_native_runtime_gateway import call, run, setup_gateway

    client, path, _, _, _, _ = chat_store
    gateway, _, _ = setup_gateway(tmp_path, [
        call("fixture-call", "vrcforge_read_text_file", {"path": "my-input.txt"}),
        {"role": "assistant", "content": "Ready."},
    ])
    original = run(gateway, tmp_path)
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    recovered = client.get("/api/app/agent/session/native-session", params={"clientTurnId": "native-turn"})
    recovered.raise_for_status()
    response = recovered.json()["response"]
    assert response["displayTurn"] and "my-input.txt" not in json.dumps(response.get("observe"))
    result = next(event for event in response["timeline"] if event["kind"] == "tool_result" and event["payload"]["tool"] == "vrcforge_read_text_file")
    initial = client.post("/api/app/agent/tool-detail", json=result["payload"]["detailRef"]).json()["step"]
    assert initial["arguments"]["path"] == "my-input.txt" and "fixture-body" in json.dumps(initial["result"])
    assert "fixture-body" not in json.dumps(response)
    write_store(path, [{"id": "chat", "sessionId": "native-session", "title": "Chat", "items": [user("start")]}])
    current = client.get("/api/app/chats", params={"chatId": "chat", "owner": "1"}).json()
    request = patch_request(current, title="Chat")
    row = {"id": response["turnId"], "type": "agent", "timeline": response.pop("timeline"), "response": response}
    request.update(displayPatch=True)
    request["chatPatch"].update(itemOrder=["start", row["id"]], newItems={row["id"]: row})
    saved = client.post("/api/app/chats/single", json=request)
    assert saved.status_code == 200, saved.text
    page = client.get("/api/app/chats", params={"chatId": "chat"})
    assert b"fixture-body" not in page.content
    item = page.json()["chats"][0]["items"][-1]
    event = next(e for e in item["timeline"] if e["id"] == result["id"])
    assert event["payload"]["detailRef"]["chatId"] == "chat"
    reopened = client.post("/api/app/agent/tool-detail", json=event["payload"]["detailRef"]).json()["step"]
    assert reopened == initial
    raw = client.get("/api/app/chats", params={"chatId": "chat", "full": "1"}).json()["chats"][0]["items"][-1]["response"]
    assert raw["observe"] == original["observe"] and raw["plan"] == original["plan"]
    assert raw["steps"][initial["index"]]["result"] == original["steps"][initial["index"]]["result"]
    print("actual gateway raw/projection/after save detail", len(json.dumps(original).encode()), len(recovered.content),
          len(json.dumps(reopened).encode()))

def test_long_steps_only_legacy_chat_pages_keep_original_detail_ordinal(chat_store):
    client, path, *_ = chat_store
    steps = [{"kind": "skill", "actionId": "same", "tool": "reader", "result": {"text": f"private-{i}"}}
             for i in range(1030)]
    item = {"id": "row", "type": "agent", "response": {"steps": steps, "plan": {
        "summary": "Done", "reply": "Done", "planner": "test", "shellNeeded": False,
        "publicMessages": [{"id": "final", "text": "A final retained only in the plan", "phase": "final_answer"}]}}}
    write_store(path, [{"id": "chat", "title": "Chat", "items": [item]}])
    page = client.get("/api/app/chats", params={"chatId": "chat"})
    assert page.status_code == 200 and b"private-" not in page.content
    row = page.json()["chats"][0]["items"][0]
    assert len(row["timeline"]) == 24 and not row["response"].get("steps")
    assert row["timeline"][-1]["payload"]["summary"] == "A final retained only in the plan"
    source = row["response"]["timelineSource"]
    seen = []
    offset = 0
    while True:
        result = client.get("/api/app/agent/runs/timeline", params={**source, "afterSequence": offset}).json()
        seen.extend(result["events"])
        if not result["hasMore"]:
            break
        offset = result["nextSequence"]
    assert len(seen) == len({event["id"] for event in seen}) == 1031
    for idx in (0, 511, 1029):
        detail = client.post("/api/app/agent/tool-detail", json=seen[idx]["payload"]["detailRef"])
        assert detail.json()["step"]["result"] == steps[idx]["result"]


def test_following_send_recovers_lightweight_prior_turn_before_chat_ack(chat_store, tmp_path, monkeypatch):
    from backend.host import composition as server

    _, path, *_ = chat_store
    write_store(path, [{"id": "chat", "title": "Chat", "sessionId": "s", "items": [user("u")]}])
    owner = {"sessionId": "s", "turnId": "t", "clientTurnId": "c"}
    recovery = {"sourceDigest": "first", "summaryDigest": "second", "summarySource": "model",
                "sourceEntries": [{"role": "assistant", "text": "private-compaction-source"}]}
    raw = {**owner, "projectRoot": "", "observe": {}, "plan": {}, "contextCompaction": {"recovery": [recovery]}}
    ref = chat_timeline._desktop_turn(raw)["contextCompaction"]["recoveryTurn"]
    assert "private-compaction-source" not in json.dumps(ref)
    from tests.test_agent_runtime_run_ledger import make_ledger
    from types import SimpleNamespace
    ledger, _ = make_ledger(tmp_path)
    fields = ledger.retain_chat_fields(raw)
    ledger.append({**owner, "event": "runtime_turn_completed", "status": "completed", "chatTurnFields": fields})
    assert "private-compaction-source" not in ledger.log_path.read_text("utf8")
    monkeypatch.setattr(server, "AGENT_GATEWAY", SimpleNamespace(runtime_runs=ledger))
    assert transcripts._read_chat_compaction_recovery("chat", "", [ref], session_id="s") == [recovery]


@pytest.mark.parametrize("context", [False, True])
def test_fork_of_context_projection_owns_full_source_step_and_recovery(chat_store, context):
    client, path, *_ = chat_store
    old = agent("legacy")
    old["response"]["attachments"] = [{"id": "a1", "name": "a.txt", "type":"text/plain", "size":19, "text": "original attachment", "payloadKind":"text"}]
    old["compactionRecovery"] = [{"sourceDigest": "a", "summaryDigest": "b", "summarySource": "model",
                                  "sourceEntries": [{"role": "user", "text": "prior source"}]}]
    write_store(path, [{"id": "base", "title": "base", "items": [old]}])
    page = client.get("/api/app/chats", params={"chatId": "base", **({"full": "1", "context": "1"} if context else {})}).json()
    assert "chats" in page, page
    inherited = {**page["chats"][0]["items"][0], "forkInherited": True}
    assert "result " not in json.dumps(inherited) and "prior source" not in json.dumps(inherited)
    body = {"chatId": "fork", "sourceRevisions": [page["sourceRevision"]], "displayPatch": True,
            "chat": {"id": "fork", "title": "fork", "forkedFromChatId": "base", "items": [inherited]}}
    saved = client.post("/api/app/chats/single", json=body)
    assert saved.status_code == 200, saved.text
    raw = client.get("/api/app/chats", params={"chatId": "fork", "full": "1"}).json()["chats"][0]["items"][0]
    assert raw == {**old, "forkInherited": True}
    child = client.get("/api/app/chats", params={"chatId": "fork"}).json()["chats"][0]["items"][0]
    ref = child["response"]["steps"][0]["detailRef"]
    assert ref["chatId"] == "fork"
    assert client.post("/api/app/agent/tool-detail", json=ref).json()["step"]["result"] == old["response"]["steps"][0]["result"]


def test_display_page_does_not_load_compacted_model_history(chat_store):
    client, path, _, _, _, archive_reads = chat_store
    compact = {"id": "compact-1", "type": "compact", "text": "Compacted", "status": "completed",
               "detail": "Model-only context", "blockHandoff": True, "summarizedItemIds": ["first"]}
    write_store(path, [{"id": "separate", "title": "Separate", "items": [user("first"), compact]}])
    page = client.get("/api/app/chats", params={"chatId": "separate"}).json()
    assert [item["id"] for item in page["chats"][0]["items"]] == ["first", "compact-1"]
    assert "Model-only context" not in json.dumps(page)
    assert "compact-1" not in archive_reads
    context = client.get("/api/app/chats", params={"chatId": "separate", "full": "1", "context": "1"}).json()
    assert context["chats"][0]["items"][1]["detail"] == "Model-only context"
    assert "compact-1" in archive_reads


@pytest.mark.parametrize("resume_source", ["question_answered", "sub_agent_finished"])
def test_linked_chat_restores_continuation_that_parked_for_a_child(chat_store, tmp_path, monkeypatch, resume_source):
    from dataclasses import replace

    from backend.sessions import history
    from tests.test_agent_runtime_run_ledger import make_ledger
    from tests.test_cross_session_conversation_service import Harness, trusted_context

    client, path, *_ = chat_store
    harness = Harness()
    ledger, _ = make_ledger(tmp_path)
    monkeypatch.setattr(history, "_runtime_history", replace(history._runtime_history,
                                                           read_terminal_continuation=ledger.read_terminal_continuation,
                                                           cancelled_inputs=lambda session, _: ledger.cancelled_turns(session)))
    owner = {"sessionId": "offscreen-session", "clientTurnId": "resume", "turnId": "runtime-resume"}
    plan = {"summary": "", "planner": "runtime", "shellNeeded": False,
            "nextStep": "waiting_for_tool", "reason": "sub_agent_pending"}
    public_messages = [{"id": "visible", "phase": "commentary", "text": "I asked a subtask to inspect the build."}]
    original = {**owner, "continuationSource": resume_source, "plan": {**plan, "publicMessages": public_messages}}
    parked = project_runtime_turn_event(original)
    assert parked["continuationSource"] == "sub_agent_waiting"
    ledger.append({**owner, "event": "runtime_turn_parked", "status": "parked", "continuationEvent": parked})
    ledger.append({**owner, "event": "runtime_turn_completed", "status": "completed", "continuationEvent":
                   project_runtime_turn_event({**original, "plan": {"nextStep": "done", "reply": "Later result"}})})

    answer = {"id": "answer", "type": "question_answer", "questionId": "build-choice",
              "question": "Which build?", "text": "Test build"}
    preview = {"id": "reply", "type": "agent", "response": {**original, "timelineTruncated": True, "plan": plan}}
    harness.chats["offscreen"]["items"] = [answer, preview]
    write_store(path, [{**harness.chats["offscreen"], "projectPath": ""}])

    service = harness.service(restore_dialogue_item=history._restore_public_chat_item)
    linked = service.read_conversation({**trusted_context(), "chatId": "vrcforge://chat/offscreen"})
    assert [message["text"] for message in linked["messages"]] == [
        "Question: Which build?\nAnswer: Test build", public_messages[0]["text"],
    ]
    page = client.get("/api/app/chats", params={"chatId": "offscreen", "full": "1", "context": "1"})
    assert page.status_code == 200, page.text
    response = page.json()["chats"][0]["items"][1]["response"]
    assert response["continuationSource"] == resume_source
    assert response["plan"]["nextStep"] == "waiting_for_tool"
    assert response["plan"]["publicMessages"] == public_messages

    interrupted = {**owner, "continuationSource": "foreground_interrupted", "status": "interrupted",
                   "dispatchStopped": True, "plan": {"nextStep": "interrupted"}}
    ledger.append({**owner, "event": "runtime_turn_completed", "status": "interrupted",
                   "dispatchStopped": True, "continuationEvent": interrupted})
    ledger.append({**owner, "event": "runtime_turn_parked", "status": "parked", "continuationEvent": parked})

    # A stale archive and a stale parked event can both outlive the stopped turn.
    visible = client.get("/api/app/chats", params={
        "chatId": "offscreen", "full": "1", "context": "1",
    }).json()["chats"][0]["items"]
    assert visible == [answer]
    assert ledger.read_terminal_continuation(session_id=owner["sessionId"], client_turn_id=owner["clientTurnId"],
                                              turn_id=owner["turnId"], include_parked=True)["status"] == "interrupted"
    assert ledger.list_runtime_continuations()[0]["status"] == "interrupted"
    assert ledger.list_runs(session_id=owner["sessionId"])["runs"][0]["status"] == "interrupted"
    assert ledger.read_run_detail(session_id=owner["sessionId"], client_turn_id=owner["clientTurnId"],
                                  turn_id=owner["turnId"])["run"]["status"] == "interrupted"
    assert ledger.read_timeline(session_id=owner["sessionId"], client_turn_id=owner["clientTurnId"],
                                turn_id=owner["turnId"])["run"]["status"] == "interrupted"

    untrimmed = {**preview, "response": original}
    restored = history._restore_public_chat_item(untrimmed, owner["sessionId"])
    assert restored["response"]["status"] == "interrupted"
    assert public_messages[0]["text"] not in str(restored)


def test_overview_and_background_projection_from_same_large_tools(chat_store, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from backend.host import composition as server
    from tests.test_agent_runtime_run_ledger import make_ledger

    client, *_ = chat_store
    ledger, _ = make_ledger(tmp_path)
    ident = {"sessionId": "sample", "clientTurnId": "call", "turnId": "server"}
    steps = [{"actionId": "same", "tool": "reader", "result": {"value": f"detail-only-{i}" + "x" * 1_100_000}}
             for i in range(2)]
    timeline = [{"id": f"e{i}", "sequence": i, "timestamp": "2026-12-05T00:00:00Z", "kind": "tool_result",
                 "payload": {"actionId": "same", "tool": "reader", "summary": f"Read {i}"}} for i in range(260)]
    completion = {**ident, "ok": True, "continuationSource": "sub_agent_finished", "steps": steps,
                  "plan": {"reply": "Done", "summary": "Done", "planner": "agent", "nextStep": "done"}, "timeline": timeline}
    ledger.append({**ident, "event": "runtime_turn_completed", "status": "completed", "steps": steps,
                   "continuationEvent": project_runtime_turn_event(completion)})
    monkeypatch.setattr(server, "AGENT_GATEWAY", SimpleNamespace(runtime_runs=ledger))
    monkeypatch.setattr(server.TURN_COMPLETION, "runs", ledger)
    monkeypatch.setattr(server.TURN_COMPLETION, "observe_continuation", None)
    monkeypatch.setattr(server.TURN_COMPLETION, "notify_available", lambda: None)
    published = {}
    monkeypatch.setattr(server.TURN_COMPLETION, "events", SimpleNamespace(broadcast_from_sync=published.__setitem__))
    before_overview = ledger.list_runs(session_id="sample")
    overview = client.get("/api/app/agent/runs", params={"sessionId": "sample"})
    before_event = project_runtime_turn_event(completion)
    server.TURN_COMPLETION.publish(completion)
    after_event = published["agentRuntimeTurn"]
    wire = lambda row: json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()
    print("overview before/after", len(wire(before_overview)), len(overview.content),
          "background before/after", len(wire(before_event)), len(wire(after_event)))
    assert b"detail-only" in wire(before_overview) and b"detail-only" not in overview.content
    assert "detail-only" not in json.dumps(after_event) and len(after_event["timeline"]) == 24

def test_expanded_history_uses_each_invocations_original_detail_source(chat_store):
    client, path, *_ = chat_store
    owner = {"sessionId": "s", "clientTurnId": "reused", "turnId": "server"}
    events = [{"id": f"phase-{i}", "kind": "phase", "sequence": i, "payload": {}} for i in range(24)]
    for name in ("ledger", "embedded", "stored"):
        for kind in ("tool_call", "tool_result"):
            events.append({"id": f"{name}-{kind}", "kind": kind, "sequence": len(events),
                           "payload": {"actionId": "same", "tool": "reader"}})
    events[-3]["payload"]["result"] = {"value": "embedded"}
    step = {"kind": "tool", "actionId": "same", "tool": "reader", "callEventId": "stored-tool_call",
            "resultEventId": "stored-tool_result", "result": {"value": "stored"}}
    item = {"type": "agent", "id": "row", "timeline": events, "response": {
        **owner, "steps": [step], "plan": {"summary": "Done", "planner": "test", "shellNeeded": False}}}
    write_store(path, [{"id": "chat", "title": "Chat", "items": [item]}])
    page = client.get("/api/app/chats", params={"chatId": "chat"}).json()
    row = page["chats"][0]["items"][0]
    source = row["response"]["timelineSource"]
    expanded = client.get("/api/app/agent/runs/timeline", params={**source, "afterSequence": 24}).json()["events"]
    assert expanded == row["timeline"][-6:]
    refs = [event["payload"]["detailRef"] for event in expanded]
    assert refs[:2] == [{**owner, "eventId": event["id"]} for event in events[24:26]]
    for ref, value in zip(refs[2:], ("embedded", "embedded", "stored", "stored"), strict=True):
        assert ref["chatId"] == "chat"
        detail = client.post("/api/app/agent/tool-detail", json=ref)
        assert detail.json()["step"]["result"] == {"value": value}


def test_archived_truncated_timeline_keeps_archive_source_and_public_messages(chat_store):
    client, path, *_ = chat_store
    events = [{"id": f"phase-{i}", "kind": "phase", "sequence": i,
               "payload": {"phase": "running_tool"}} for i in range(40)]
    messages = []
    for index, message_id, phase, text in (
        (1, "opening", "commentary", "Starting the review."),
        (20, "middle", "commentary", "The first result needs another check."),
        (39, "final", "final_answer", "Review complete."),
    ):
        events[index] = {"id": f"assistant-{message_id}", "kind": "assistant", "sequence": index,
                         "payload": {"messageId": message_id, "authorRole": "model", "phase": phase}}
        messages.append({"id": message_id, "text": text, "phase": phase})
    item = {"id": "archived-turn", "type": "agent", "timeline": events, "response": {
        "timelineTruncated": True, "sessionId": "session", "clientTurnId": "client", "turnId": "turn",
        "plan": {"summary": "Review complete", "reply": "Review complete.", "planner": "test",
                 "shellNeeded": False, "publicMessages": messages}}}
    write_store(path, [{"id": "chat", "title": "Chat", "items": [item]}])

    loaded_response = client.get("/api/app/chats", params={"chatId": "chat", "owner": "1"})
    assert loaded_response.status_code == 200, loaded_response.text
    loaded = loaded_response.json()
    row = loaded["chats"][0]["items"][0]
    source = row["response"].get("timelineSource")
    assert source == {"chatId": "chat", "itemId": "archived-turn", "projectPath": ""}
    visible = row["timeline"]
    assert [event["payload"].get("messageId") for event in visible if event["kind"] == "assistant"] == [
        "opening", "middle", "final",
    ]
    assert row["response"]["plan"]["publicMessages"] == messages
    from chat_display_projection import project_response
    runtime_projection = project_response(item["response"], events=events)
    assert runtime_projection["timelineTruncated"] is True
    assert "timelineSource" not in runtime_projection
    page = client.get("/api/app/agent/runs/timeline", params={**source, "afterSequence": 0, "limit": 24}).json()
    assert page["ok"] and page["hasMore"] and page["nextSequence"] == 24
    assert [event["id"] for event in page["events"]] == [event["id"] for event in events[:24]]


def test_archived_truncated_timeline_binds_details_by_stable_event_ids(chat_store):
    client, path, *_ = chat_store
    events = []
    steps = []
    for index, (call_id, result_id, value) in enumerate((
        ("call-first", "result-first", "first exact receipt"),
        ("call-second", "result-second", "second exact receipt"),
    )):
        events.extend([
            {"id": call_id, "kind": "tool_call", "sequence": index * 2,
             "payload": {"actionId": "reused", "tool": "reader"}},
            {"id": result_id, "kind": "tool_result", "sequence": index * 2 + 1,
             "payload": {"actionId": "reused", "tool": "reader", "status": "completed"}},
        ])
        steps.append({"kind": "tool", "actionId": "reused", "tool": "reader", "callEventId": call_id,
                      "resultEventId": result_id, "result": {"value": value}})
    events.extend({"id": f"later-{index}", "kind": "phase", "sequence": index + len(events),
                   "payload": {"phase": "running_tool"}} for index in range(30))
    item = {"id": "bound-turn", "type": "agent", "timeline": events, "response": {
        "timelineTruncated": True, "steps": steps,
        "plan": {"summary": "Complete", "reply": "Complete.", "planner": "test", "shellNeeded": False}}}
    write_store(path, [{"id": "chat", "title": "Chat", "items": [item]}])
    row = client.get("/api/app/chats", params={"chatId": "chat", "owner": "1"}).json()["chats"][0]["items"][0]
    source = row["response"]["timelineSource"]
    full_page = client.get("/api/app/agent/runs/timeline", params={**source, "afterSequence": 0, "limit": 200}).json()
    results = [event for event in full_page["events"] if event["kind"] == "tool_result"]
    assert [event["payload"]["detailRef"]["stepIndex"] for event in results] == [0, 1]
    for event, value in zip(results, ("first exact receipt", "second exact receipt"), strict=True):
        detail = client.post("/api/app/agent/tool-detail", json=event["payload"]["detailRef"])
        assert detail.status_code == 200
        assert detail.json()["step"]["result"] == {"value": value}

    # Without archived step evidence the archive source remains authoritative,
    # and no coincidental actionId can manufacture a step binding.
    item["response"]["steps"] = [{"kind": "tool", "actionId": "reused", "tool": "reader",
                                    "result": {"value": "ambiguous, do not bind"}} for _ in steps]
    write_store(path, [{"id": "chat", "title": "Chat", "items": [item]}])
    row = client.get("/api/app/chats", params={"chatId": "chat", "owner": "1"}).json()["chats"][0]["items"][0]
    page = client.get("/api/app/agent/runs/timeline", params={**row["response"]["timelineSource"], "afterSequence": 0}).json()
    result = next(event for event in page["events"] if event["kind"] == "tool_result")
    ref = result["payload"]["detailRef"]
    assert ref["chatId"] == "chat" and "stepIndex" not in ref
    ambiguous_detail = client.post("/api/app/agent/tool-detail", json=ref)
    assert ambiguous_detail.status_code == 404


def test_archived_file_target_ids_survive_repeated_paths_and_page_boundaries(chat_store):
    client, path, *_ = chat_store
    paths = ["Assets/A/controller.mat", "Assets/A/controller.mat", "Assets/B/controller.mat"]
    events = []
    steps = []
    for index, target in enumerate(paths):
        call_id, result_id = f"file-call-{index}", f"file-result-{index}"
        events.append({"id": call_id, "kind": "tool_call", "sequence": index,
                       "payload": {"actionId": f"file-{index}", "tool": "vrcforge_read_text_file"}})
        steps.append({"kind": "tool", "actionId": f"file-{index}", "tool": "vrcforge_read_text_file",
                      "callEventId": call_id, "resultEventId": result_id,
                      "arguments": {"path": target}, "result": {"path": target, "contents": "fixture"}})
    events.extend({"id": f"filler-{index}", "kind": "phase", "sequence": index + 3,
                   "payload": {"phase": "running_tool"}} for index in range(198))
    for index in range(3):
        events.append({"id": f"file-result-{index}", "kind": "tool_result", "sequence": 201 + index,
                       "payload": {"actionId": f"file-{index}", "tool": "vrcforge_read_text_file", "status": "completed"}})
    item = {"id": "file-target-turn", "type": "agent", "timeline": events, "response": {
        "timelineTruncated": True, "steps": steps,
        "plan": {"summary": "Read files", "reply": "Read files.", "planner": "test", "shellNeeded": False}}}
    write_store(path, [{"id": "chat", "title": "Chat", "items": [item]}])
    row = client.get("/api/app/chats", params={"chatId": "chat", "owner": "1"}).json()["chats"][0]["items"][0]
    source = row["response"]["timelineSource"]
    first = client.get("/api/app/agent/runs/timeline", params={**source, "afterSequence": 0, "limit": 200}).json()
    second = client.get("/api/app/agent/runs/timeline", params={**source, "afterSequence": first["nextSequence"], "limit": 200}).json()
    call_ids = [event["payload"]["fileTargetId"] for event in first["events"] if event.get("id", "").startswith("file-call-")]
    result_ids = [event["payload"]["fileTargetId"] for event in second["events"] if event.get("id", "").startswith("file-result-")]
    assert call_ids == [0, 0, 2]
    assert result_ids == call_ids
    assert all("path" not in event["payload"] for event in (*first["events"], *second["events"]))


def test_summary_only_tool_results_keep_their_own_input_and_error(chat_store):
    client, path, *_ = chat_store
    events = []
    def add(kind, action, **data):
        events.append({"id": str(len(events)), "sequence": len(events), "kind": kind,
                       "payload": {"tool": "reader", "actionId": action, **data}})
    add("tool_result", "a", status="not_executed", summary="Dispatch declined")
    add("tool_call", "b", arguments={"path": "one", "_private": 1})
    add("tool_result", "b", status="failed", summary="Rejected")
    add("tool_call", "b", arguments={"path": "two"})
    add("tool_result", "b", status="failed", summary="Read failed", error="Detailed failure")
    add("tool_result", "c", status="completed")
    item = {"type": "agent", "id": "row", "timeline": events, "response": {
        "plan": {"summary": "Done", "planner": "test", "shellNeeded": False}}}
    write_store(path, [{"id": "chat", "title": "Chat", "items": [item]}])

    def read(event, **extra):
        return client.post("/api/app/agent/tool-detail", json={
            "chatId": "chat", "itemId": "row", "eventId": event, **extra})
    assert read("0").json()["step"] == events[0]["payload"]
    assert read("2").json()["step"] == {**events[2]["payload"], "arguments": {"path": "one"}}
    assert read("4").json()["step"] == {**events[4]["payload"], "arguments": {"path": "two"}}
    assert read("5").status_code == read("missing").status_code == read("0", stepIndex=99).status_code == 404


def test_ledger_rejection_without_step_keeps_public_call_input(tmp_path):
    from backend.application.runtime_timeline import read_tool_detail
    from tests.test_agent_runtime_run_ledger import make_ledger

    ledger, _ = make_ledger(tmp_path)
    owner = {"sessionId": "s", "clientTurnId": "client", "turnId": "turn"}
    for kind, extra in [("tool_call", {"chatToolInput": {"path": "requested"}}), ("tool_result", {})]:
        payload = {"actionId": "one", "tool": "reader"}
        if kind == "tool_result":
            payload.update(status="not_executed", summary="Request declined")
        ledger.append({**owner, "event": "runtime_turn_timeline_event", **extra,
                       "timelineEvent": {"id": kind, "kind": kind, "payload": payload}})
    ledger.append({**owner, "event": "runtime_turn_completed", "status": "completed", "steps": []})
    detail = read_tool_detail({**owner, "eventId": "tool_result"}, runtime_ledger=lambda: ledger,
                              live_tool_step=lambda: None)
    assert detail["step"] == {**payload, "arguments": {"path": "requested"}}


def test_old_timeline_only_tool_detail_and_trimmed_public_message_patch(chat_store):
    client, path, *_ = chat_store
    owner = {"sessionId": "s", "clientTurnId": "reused", "turnId": "server"}
    messages = [{"id": str(i), "text": f"Visible {i}", "phase": "commentary"} for i in range(60)]
    item = {"type": "agent", "id": "row", "timeline": [
        {"id": "event", "kind": "tool_result", "timestamp": "", "sequence": 1,
         "payload": {"tool": "legacy", "actionId": "same", "result": {"value": "history-only"}}}],
        "response": {**owner, "plan": {"summary": "Done", "planner": "test", "shellNeeded": False,
                                      "publicMessages": messages}}}
    write_store(path, [{"id": "chat", "title": "Chat", "items": [item]}])
    loaded = client.get("/api/app/chats", params={"chatId": "chat", "owner": "1"}).json()
    row = loaded["chats"][0]["items"][0]
    source = row["response"]["timelineSource"]
    timeline = client.get("/api/app/agent/runs/timeline", params=source).json()["events"]
    event = next(e for e in timeline if e["id"] == "event")
    detail = client.post("/api/app/agent/tool-detail", json=event["payload"]["detailRef"])
    assert detail.status_code == 200 and detail.json()["step"]["result"] == {"value": "history-only"}
    shown = row["response"]["plan"]["publicMessages"]
    assert 0 < len(shown) < len(messages)
    patch = patch_request(loaded, title="Chat")
    patch["displayPatch"] = True
    patch["chatPatch"]["itemPatches"] = {"row": [
        {"op": "replace", "path": "/response/plan/publicMessages", "value": [*shown[:-1], {**shown[-1], "text": "Updated"}]}]}
    saved = client.post("/api/app/chats/single", json=patch)
    assert saved.status_code == 200, saved.text
    full = client.get("/api/app/chats", params={"chatId": "chat", "full": "1"}).json()["chats"][0]["items"][0]
    assert full["response"]["plan"]["publicMessages"] == [*messages[:-1], {**messages[-1], "text": "Updated"}]
    assert full["timeline"] == item["timeline"]


def test_archived_large_agent_items_pack_into_single_display_page(chat_store):
    from chat_transcript_pages import packed_chat_page

    client, path, *_ = chat_store
    items = [
        {"id": f"big-{i}", "type": "agent", "response": {
            "steps": [{"result": "result " * 400_000}],
            "plan": {"reply": f"Done {i}", "summary": f"Done {i}", "planner": "runtime", "shellNeeded": False},
        }}
        for i in range(12)
    ]
    packed_chats = write_store(path, [{"id": "big-chat", "title": "Big", "items": items}])
    raw_chat, raw_start = packed_chat_page(packed_chats[0], len(items), projected=False)
    assert len(raw_chat["items"]) == 1 and raw_start > 0
    loaded = client.get("/api/app/chats", params={"chatId": "big-chat"}).json()
    assert [entry["id"] for entry in loaded["chats"][0]["items"]] == [f"big-{i}" for i in range(12)]
    assert loaded["hasOlder"] is False


def test_display_projection_keeps_earlier_captures_and_full_duration_when_truncated():
    from chat_display_projection import PREVIEW_EVENTS, display_chat_item

    capture_uri = "vrcforge://scene-capture-preview/11111111-1111-4111-8111-111111111111?context=runtime%3As&revision=1&store=" + ("a" * 32)
    timeline = [
        {"id": f"e-{i}", "sequence": i, "kind": "tool_result",
         "timestamp": f"2026-12-20T12:{i // 6:02d}:{(i % 6) * 10:02d}Z",
         "payload": {
             "tool": "vrcforge_capture_screenshot" if i == 5 else "vrcforge_find_files",
             **({"captures": [{"angle": "front", "preview": {
                 "schema": "vrcforge.scene_capture_preview.v1",
                 "mimeType": "image/png",
                 "captureId": "11111111-1111-4111-8111-111111111111",
                 "resourceUri": capture_uri,
             }}]} if i == 5 else {}),
         }}
        for i in range(50)
    ]
    item = {
        "id": "turn-1",
        "type": "agent",
        "elapsedSeconds": 28,
        "timeline": timeline,
        "response": {"sessionId": "s", "clientTurnId": "c", "turnId": "t", "plan": {"reply": "Check please"}},
    }
    projected = display_chat_item(item, {"id": "chat-1", "projectPath": ""})
    assert len(projected["timeline"]) <= PREVIEW_EVENTS
    assert any(row["id"] == "e-5" and row["payload"].get("captures") for row in projected["timeline"])
    assert projected["response"]["startedAt"] == "2026-12-20T12:00:00Z"
    assert projected["response"]["completedAt"] == "2026-12-20T12:08:10Z"
    assert projected["elapsedSeconds"] == 490

@pytest.mark.parametrize("prefix, action", [(False, "edit"), (True, "retry")])
def test_saved_branch_owns_latest_replacement_at_app_dispatch(chat_store, monkeypatch, prefix, action):
    from types import SimpleNamespace
    from backend.host import composition as server

    client, path, *_ = chat_store
    previous = {**user("source"), "clientTurnId": "source-turn", "attachments": [
        {"id": "x", "name": "asset.txt", "type": "text/plain", "size": 5, "text": "asset", "payloadKind": "text"}]}
    kept = [user("prior")] if prefix else []
    write_store(path, [{"id": "branch", "sessionId": "session", "title": "before",
                        "items": [*kept, previous, agent("old-reply")]}])
    scope = {"chatId": "branch", "owner": "1"}
    before = client.get("/api/app/chats", params=scope).json()
    new_id = action + "-new"
    req = patch_request(before, title="edited")
    req.update(displayPatch=True, branchEditId=new_id)
    req["chatPatch"].update(itemOrder=[*(row["id"] for row in kept), "new"],
                            newItems={"new": {**user("new"), "clientTurnId": new_id}})
    client.post("/api/app/chats/single", json=req).raise_for_status()
    requests = []
    def capture(params, **kwargs):
        requests.append(params)
        return {"ok": True, "sessionId": "session", "clientTurnId": new_id, "turnId": "turn",
                "status": "completed", "plan": {"nextStep": "done"}}
    monkeypatch.setattr(server.APP_TURNS, "engine", SimpleNamespace(run_turn=capture))
    body = {"chatId": "branch", "session_id": "session", "clientTurnId": new_id, "message": "Where are we?"}
    old_approval = {"id": "previous", "status": "pending", "taskContext": {
        "sessionId": "session", "clientTurnId": "source-turn"}}
    monkeypatch.setattr(server.APP_TURNS, "approvals", SimpleNamespace(list_approvals=lambda: [old_approval]))
    for status in ("pending", "approved", "applying", "partial"):
        old_approval["status"] = status
        assert client.post("/api/app/agent/message", json=body).status_code == 409
    old_approval["sessionId"] = old_approval.pop("taskContext")["sessionId"]
    assert client.post("/api/app/agent/message", json=body).status_code == 409
    assert requests == []
    if action == "retry":
        from unity_import_recovery import COMPLETED_IMPORT_READBACK_FAILED
        old_approval["resultSummary"] = {
            "error": COMPLETED_IMPORT_READBACK_FAILED, "failureLayer": "unity_core_job_polling",
            "mutationStarted": True, "commitState": "unknown", "jobId": "a" * 32,
        }
    else:
        old_approval["status"] = "applied"
    client.post("/api/app/agent/message", json=body).raise_for_status()
    assert requests[-1]["_humanUserMessageSource"]["replacesClientTurnId"] == "source-turn"
    assert requests[-1]["history"] == []
    assert client.post("/api/app/agent/message", json={**body, "session_id": "other"}).status_code == 409
    client.post("/api/app/agent/message", json={**body, "clientTurnId": "unrelated"}).raise_for_status()
    assert "replacesClientTurnId" not in requests[-1]["_humanUserMessageSource"]
