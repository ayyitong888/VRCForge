from fastapi import HTTPException
from tests.app_turn_fixture import bind_app_turns
from backend.transport.http import turns as turn_routes
from backend.sessions import history as session_history
from backend.sessions import project_index as chat_project_index
from backend.sessions import transcripts
from backend.transport.http import chats as chat_routes

import asyncio
import copy
import json

import pytest

from backend.common import atomic_io
from channel_runtime_adapter import ChannelRuntimeAdapter
import chat_transcript_archive as archive


def compacted_items():
    return [
        {"id": "compact-2", "type": "compact", "detail": "latest summary",
         "summarizedItemIds": ["compact-1", "user-1", "agent-1"]},
        {"id": "compact-1", "type": "compact", "detail": "obsolete summary",
         "summarizedItemIds": ["user-1", "agent-1"],
         "compactionRecovery": [{"summaryDigest": "digest", "sourceEntries": [{"text": "original"}]}]},
        {"id": "user-1", "type": "user", "text": "original request"},
        {"id": "agent-1", "type": "agent", "response": {"plan": {"reply": "original answer"}}},
        {"id": "user-2", "type": "user", "text": "recent request"},
    ]


EXPECTED = [{"role": "agent", "text": "latest summary"}, {"role": "user", "text": "recent request"}]


def test_runtime_history_after_reload_excludes_covered_dialogue_and_old_markers():
    items = json.loads(json.dumps(compacted_items()))
    items.extend([
        {"type": "user", "text": "Future work", "composerQueued": True},
        {"type": "user", "text": "Needs confirmation", "queueStatus": "paused"},
    ])
    before = copy.deepcopy(items)
    assert ChannelRuntimeAdapter._runtime_history(items) == EXPECTED
    assert items == before


def test_legacy_compact_and_uncovered_history_remain_in_projection():
    items = [
        {"id": "legacy", "type": "compact", "text": "legacy summary"},
        {"id": "user", "type": "user", "text": "hello"},
        {"id": "agent", "type": "agent", "response": {"plan": {"reply": "answer"}}},
        {"id": "error", "type": "error", "text": "existing error"},
    ]
    assert ChannelRuntimeAdapter._runtime_history(items) == [
        {"role": "agent", "text": "legacy summary"},
        {"role": "user", "text": "hello"},
        {"role": "agent", "text": "answer"},
        {"role": "agent", "text": "existing error"},
    ]


@pytest.mark.parametrize("system_trigger", [True, False])
def test_actual_relay_and_goal_transcript_sources_survive_channel_and_compaction(request, system_trigger):
    from context_compaction import compact_context
    from test_agent_goal_store import AgentGoalStoreTests
    from test_cross_session_conversation_service import Harness, trusted_context

    harness = Harness()
    harness.service().send_message({**trusted_context(), "chatId": "offscreen", "message": "Keep the blue outfit."})
    relay = harness.chats["offscreen"]["items"][-1]
    goal_fixture = AgentGoalStoreTests()
    goal_fixture.setUp()
    request.addfinalizer(goal_fixture.tearDown)
    _, delivery = goal_fixture.start_delivery(goal_fixture.make_store())
    goal_text = delivery["resumePrompt"]
    goal_row = {"id": delivery["userItemId"], "type": "user", "text": goal_text}
    if system_trigger:
        goal_row.update(type="system_trigger", source="goal", goalDeliveryId=delivery["deliveryId"])
    items = [
        relay,
        goal_row,
        {"id": delivery["agentItemId"], "type": "agent",
         "response": {"goalDeliveryId": delivery["deliveryId"], "plan": {"reply": "Goal still in progress."}}},
        {"type": "question_answer", "text": "Use navy blue."},
    ]
    history = ChannelRuntimeAdapter._runtime_history(items)
    assert history == [
        {"role": "runtime", "authorRole": "agent_relay", "text": relay["text"]},
        {"role": "runtime", "authorRole": "goal", "text": goal_text},
        {"role": "agent", "text": "Goal still in progress."},
        {"role": "user", "text": "Use navy blue."},
    ]
    pages = []
    result = compact_context(history, summarizer=lambda prompt: pages.append(prompt) or {"summary": "Test summary"})
    entries = json.loads(pages[0].split("REDACTED_ENTRIES=", 1)[1])
    assert entries == [
        {"role": "runtime", "text": relay["text"]},
        {"role": "runtime", "text": goal_text},
        {"role": "assistant", "text": "Goal still in progress."},
        {"role": "user", "text": "Use navy blue."},
    ]
    assert result["recovery"]["sourceEntries"] == entries
    assert harness.service()._history_before({"items": items}, "")[1] == history[1]


def test_control_context_keeps_recovery_separate_from_compact_model_history():
    items = compacted_items()
    context = ChannelRuntimeAdapter._control_context({"id": "chat", "items": items}, "")
    assert context["history"] == EXPECTED
    assert context["compactionRecovery"] == items[1]["compactionRecovery"]


def test_actual_adapter_submit_projects_compact_history_without_rewriting_store():
    class Store:
        def __init__(self):
            self.chats = [{"id": "chat", "sessionId": "session", "projectRoot": "", "items": compacted_items()}]

        async def load(self):
            return {"chats": copy.deepcopy(self.chats), "sourceRevisions": []}

        async def save(self, chats, revisions):
            self.chats = copy.deepcopy(chats)
            return {"ok": True}

    class Runtime:
        async def start_turn(self, session_id, client_turn_id, message, context):
            self.context = context
            self.started.set()
            await self.release.wait()
            return {"reply": "done"}

        async def cancel(self, *args):
            self.release.set()

    async def scenario():
        store, runtime = Store(), Runtime()
        runtime.started, runtime.release = asyncio.Event(), asyncio.Event()
        adapter = ChannelRuntimeAdapter(runtime, store, lambda event: None)
        try:
            outcome = await adapter.submit("chat", "new-turn", "continue", "")
            assert outcome["status"] == "started"
            await asyncio.wait_for(runtime.started.wait(), timeout=1)
            assert runtime.context["history"] == EXPECTED
            assert runtime.context["compactionRecovery"] == compacted_items()[1]["compactionRecovery"]
            assert store.chats[0]["items"][:-1] == compacted_items()
            assert store.chats[0]["items"][-1]["text"] == "continue"
        finally:
            await adapter.shutdown()

    asyncio.run(scenario())


def test_compact_marker_ids_survive_actual_chat_store_write_and_load():
    from pathlib import Path

    from backend.host import composition as server
    import test_dashboard_server as dashboard_fixture
    from dashboard_api_models import ChatTranscriptsRequest
    from session_store_integrity import is_valid_chat_record

    fixture = dashboard_fixture.DashboardServerTests(
        'test_chat_get_blocks_oversized_record_count_without_loading_unsavable_state'
    )
    fixture.setUp()
    try:
        items = compacted_items()
        for item in items:
            if item['type'] == 'compact':
                item['text'] = 'Context compacted'
            elif item['type'] == 'agent':
                item['response']['plan'].update(summary='original answer', planner='llm', shellNeeded=False)
        chat = {'id': 'compact-store-fixture', 'items': items}
        assert is_valid_chat_record(chat)
        path = chat_project_index.chat_transcripts_path()
        assert path.resolve().is_relative_to(Path(fixture.tuning_store_dir.name).resolve())
        result, _, _ = transcripts.write_chat_transcripts_storage(ChatTranscriptsRequest(chats=[chat]))
        assert result['ok'] is True
        loaded, source, recovery = transcripts.load_chat_transcript_file(
            transcripts.chat_store_target(path, scope='app'), scope='app'
        )
        assert source['status'] == 'ok' and recovery is None
        expected = {**chat, 'compactionRecoveryRefs': [
            loaded[0]['compactionRecoveryRefs'][0],
        ]}
        assert loaded == [expected]
        assert loaded[0]['items'][0]['summarizedItemIds'] == ['compact-1', 'user-1', 'agent-1']
        assert ChannelRuntimeAdapter._runtime_history(loaded[0]['items']) == EXPECTED
    finally:
        fixture.tearDown()


def test_cold_recovery_ref_survives_same_agent_item_rewrite_and_reload():
    import copy
    from pathlib import Path

    from backend.host import composition as server
    import test_dashboard_server as dashboard_fixture
    from dashboard_api_models import ChatTranscriptsRequest

    fixture = dashboard_fixture.DashboardServerTests(
        'test_chat_get_blocks_oversized_record_count_without_loading_unsavable_state'
    )
    fixture.setUp()
    try:
        source_text = 'preserved recovery detail ' * 5000
        items = [
            {'id': 'user-1', 'type': 'user', 'text': 'original request'},
            {'id': 'agent-1', 'type': 'agent', 'response': {
                'plan': {'summary': 'original', 'planner': 'runtime', 'shellNeeded': False,
                         'reply': 'original answer'},
            }},
            {'id': 'compact-1', 'type': 'compact', 'text': 'summary',
             'compactionRecovery': [{'sourceDigest': 'a' * 64,
                                     'sourceEntries': [{'role': 'user', 'text': source_text}]}]},
        ]
        items[1] = {**items[1], 'compactionRecovery': [{
            'sourceDigest': 'a' * 64,
            'sourceEntries': [{'role': 'user', 'text': source_text}],
        }]}
        chat = {'id': 'cold-recovery-rewrite', 'items': items}
        result, _, _ = transcripts.write_chat_transcripts_storage(ChatTranscriptsRequest(chats=[chat]))
        assert result['ok'] is True
        path = chat_project_index.chat_transcripts_path()
        loaded, _, recovery = transcripts.load_chat_transcript_file(
            transcripts.chat_store_target(path, scope='app'), scope='app'
        )
        assert recovery is None
        first = loaded[0]
        assert first['compactionRecoveryRefs'][0]['itemId'] == 'agent-1'
        assert first['compactionRecoveryRefs'][1]['itemId'] == 'compact-1'
        assert first['compactionRecoveryRefs'][1]['itemType'] == 'compact'
        assert first['items'][1]['compactionRecovery'][0]['sourceEntries'][0]['text'] == source_text
        recovered = transcripts._read_chat_compaction_recovery(
            first['id'], '', first['compactionRecoveryRefs']
        )
        assert len(recovered) == 1
        assert recovered[0]['sourceEntries'][0]['text'] == source_text

        fork = copy.deepcopy(first)
        fork['id'] = 'cold-recovery-fork'
        for item in fork['items']:
            item.pop('compactionRecovery', None)
        forked = session_history._restore_cold_recovery_items(fork, Path(chat_project_index.chat_transcripts_path()))
        assert all('compactionRecovery' not in item for item in forked['items'])

        rewritten = copy.deepcopy(first)
        rewritten['items'][1].pop('compactionRecovery')
        rewritten['items'][2].pop('compactionRecovery')
        rewritten['items'][1]['response']['plan']['reply'] = 'rewritten answer'
        result, _, _ = transcripts.write_chat_transcripts_storage(
            ChatTranscriptsRequest(chats=[rewritten], sourceRevisions=result['sourceRevisions'])
        )
        assert result['ok'] is True
        [roundtrip], _, recovery = transcripts.load_chat_transcript_file(
            transcripts.chat_store_target(path, scope='app'), scope='app'
        )
        assert recovery is None
        assert roundtrip['items'][1]['response']['plan']['reply'] == 'rewritten answer'
        assert roundtrip['items'][1]['compactionRecovery'][0]['sourceEntries'][0]['text'] == source_text
        assert roundtrip['compactionRecoveryRefs'][0]['itemId'] == 'agent-1'
    finally:
        fixture.tearDown()


@pytest.fixture
def legacy_chat(tmp_path, monkeypatch):
    from backend.host import composition as server
    from test_native_history_storage import recovery_record

    path = tmp_path / "chats.json"
    monkeypatch.setattr(chat_project_index, "chat_transcripts_path", lambda: path)
    monkeypatch.setattr(chat_project_index, "chat_project_index_path", lambda: tmp_path / "projects.json")
    rows = [recovery_record("same"), {**recovery_record("same"), "summarySource": "provider"}]
    def write(with_recovery=True):
        items = [{"id": "u", "type": "user", "text": "First request"}]
        for id_ in (["ordinary", "src"] if with_recovery else ["ordinary"]):
            item = {"id": id_, "type": "agent", "response": {"plan": {
                "reply": id_ * 75000, "summary": "reply", "planner": "runtime", "shellNeeded": False}}}
            if id_ == "src":
                item["compactionRecovery"] = [*rows, rows[0]]
            items.append(item)
        packed, blobs = archive.encode_chats([{"id": "chat", "sessionId": "s", "items": items}])
        for digest, blob in blobs.items():
            atomic_io.atomic_write_bytes(archive.blob_path(path, digest), blob["data"])
        atomic_io.atomic_write_json(path, {"version": 2, "chats": packed})
        return {item["id"]: item[archive.REF_FIELD] for item in packed[0]["items"]
                if archive.REF_FIELD in item}
    return server, path, rows, write


def test_incomplete_legacy_discovery_keeps_original_archive_across_load_send_and_save(legacy_chat, tmp_path, monkeypatch):
    from agent_native_history_store import project_native_binding
    from dashboard_api_models import AgentRuntimeMessageRequest, SingleChatTranscriptRequest
    from test_native_runtime_gateway import finish, setup_gateway
    from unittest.mock import patch

    server, path, rows, write = legacy_chat
    refs = write()
    archive.blob_path(path, refs["ordinary"]["digest"]).unlink()
    loaded = transcripts.read_single_chat("chat", "", before=None, full=True)
    chat = loaded["chats"][0]
    assert chat["compactionRecoveryRefsIncomplete"] and [r["itemId"] for r in chat["compactionRecoveryRefs"]] == ["src"]
    assert chat["items"][1]["code"] == "chat_archive_unavailable"
    from starlette.requests import Request
    legacy_view = chat_routes.read_chat_transcripts(Request({"type": "http", "query_string": b""}))
    assert not legacy_view["writeBlocked"] and legacy_view["chats"][0]["items"][1] == chat["items"][1]

    gateway, model, _ = setup_gateway(tmp_path, [finish, finish])
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    bind_app_turns(monkeypatch, server, gateway)
    request = AgentRuntimeMessageRequest(message="continue", chatId="chat", session_id="s", clientTurnId="first")
    with patch.object(archive, "_read_blob", wraps=archive._read_blob) as reads:
        asyncio.run(turn_routes.app_agent_runtime_message(request))
        assert [args.args[1]["itemId"] for args in reads.call_args_list] == ["src"]
        reads.reset_mock()
        asyncio.run(turn_routes.app_agent_runtime_message(request.model_copy(update={"client_turn_id": "next"})))
        assert reads.call_count == 0
    assert len(model.requests) == 2
    assert [row["summarySource"] for row in gateway.runtime_sessions.native_recovery_index(
        "s", binding=project_native_binding(""))] == ["fallback", "provider"]

    new = {"id": "after", "type": "user", "text": "next"}
    receipt, _, _ = transcripts.write_single_chat_storage(SingleChatTranscriptRequest(
        chatId="chat", sourceRevisions=[loaded["sourceRevision"]], chatPatch={
            "baseDigest": loaded["chatDigests"]["chat"], "metadataPatch": [], "itemOrder": ["u", "ordinary", "src", "after"],
            "itemPatches": {}, "newItems": {"after": new}}))
    assert receipt["ok"]
    persisted = json.loads(path.read_text())["chats"][0]
    assert persisted["items"][1][archive.REF_FIELD] == refs["ordinary"]
    assert persisted["items"][-1] == new and persisted["compactionRecoveryRefsIncomplete"]


@pytest.mark.parametrize("changed_chat", ["chat", "other"])
def test_discovery_index_cas_conflict_returns_original_snapshot(legacy_chat, monkeypatch, changed_chat):
    from backend.host import composition as server
    from chat_snapshot_transport import chat_digests, chat_metadata_shapes
    from dashboard_api_models import SingleChatTranscriptRequest
    from session_store_integrity import scan_session_store

    server, path, _, write = legacy_chat
    write()
    document = json.loads(path.read_bytes())
    other = {"id": "other", "items": [{"id": "other-user", "type": "user", "text": "before"}]}
    document["chats"].append(other)
    atomic_io.atomic_write_json(path, document)
    original_revision = scan_session_store(transcripts.chat_store_target(path, scope="app"))
    original_source_revision = {"storeId": original_revision["storeId"], "scope": "app",
                                "exists": original_revision["exists"], "digest": original_revision["digest"],
                                "status": original_revision["status"]}

    scans = 0

    def scan_with_external_update(target, **kwargs):
        nonlocal scans
        scans += 1
        if scans == 2:
            changed = json.loads(path.read_bytes())
            row = next(chat for chat in changed["chats"] if chat["id"] == changed_chat)
            row["items"].append({"id": "external-update", "type": "user", "text": "new disk state"})
            atomic_io.atomic_write_json(path, changed)
        return scan_session_store(target, **kwargs)

    monkeypatch.setattr(transcripts, "scan_session_store", scan_with_external_update)
    loaded = transcripts.read_single_chat("chat", "", before=None, full=True)
    page = loaded["chats"][0]
    assert page["items"][-1]["id"] == "src"
    assert any(item.get("compactionRecovery") for item in page["items"])
    assert "compactionRecoveryRefs" not in page
    assert loaded["sourceRevision"] == original_source_revision
    assert loaded["chatDigests"] == chat_digests([page])
    assert loaded["chatMetadataShapes"] == chat_metadata_shapes([page])
    persisted = json.loads(path.read_bytes())
    changed = next(chat for chat in persisted["chats"] if chat["id"] == changed_chat)
    assert changed["items"][-1]["id"] == "external-update"
    if changed_chat == "chat":
        assert len(changed["items"]) == len(document["chats"][0]["items"]) + 1

    with pytest.raises(HTTPException) as stale_write:
        transcripts.write_single_chat_storage(SingleChatTranscriptRequest(
            chatId="chat", sourceRevisions=[loaded["sourceRevision"]], chatPatch={
                "baseDigest": loaded["chatDigests"]["chat"],
                "metadataPatch": [],
                "itemOrder": [item["id"] for item in page["items"]],
                "itemPatches": {},
                "newItems": {},
            }))
    assert stale_write.value.status_code == 409
    assert stale_write.value.detail["code"] == "chat_store_snapshot_changed"


def test_discovery_index_without_source_conflict_persists_index_and_revision(legacy_chat):
    from backend.host import composition as server
    from session_store_integrity import scan_session_store

    server, path, _, write = legacy_chat
    write()
    loaded = transcripts.read_single_chat("chat", "", before=None, full=True)
    disk_source = scan_session_store(transcripts.chat_store_target(path, scope="app"))
    assert loaded["chats"][0]["compactionRecoveryRefs"]
    assert not loaded["chats"][0].get("compactionRecoveryRefsIncomplete")
    assert loaded["sourceRevision"]["digest"] == disk_source["digest"]
    assert json.loads(path.read_bytes())["chats"][0]["compactionRecoveryRefs"] == loaded["chats"][0]["compactionRecoveryRefs"]


@pytest.mark.parametrize("failure", ["different_conflict", "other_http", "non_http"])
def test_discovery_index_only_ignores_the_source_snapshot_conflict(legacy_chat, monkeypatch, failure):
    from backend.host import composition as server

    server, path, _, write = legacy_chat
    write()
    document = json.loads(path.read_bytes())
    record = document["chats"][0]
    update = {**record, "compactionRecoveryRefs": [{"itemId": "src", "chatId": "chat"}]}
    target = transcripts.chat_store_target(path, scope="app")
    source = {"storeId": target.store_id, "scope": "app", "exists": True, "digest": "old", "status": "ok"}

    if failure == "different_conflict":
        error = HTTPException(status_code=409, detail={"code": "chat_store_recovery_required"})
        expected = HTTPException
    elif failure == "other_http":
        error = HTTPException(status_code=500, detail={"code": "chat_store_snapshot_changed"})
        expected = HTTPException
    else:
        error = ValueError("unexpected source validation failure")
        expected = ValueError

    def raise_validation_error(*args, **kwargs):
        raise error

    monkeypatch.setattr(transcripts, "_assert_chat_source_revision", raise_validation_error)
    with pytest.raises(expected) as propagated:
        transcripts._save_discovered_chat_refs(document, record, update, target, source)
    assert propagated.value is error


def test_required_archive_failure_uses_matching_body_and_identifies_unresolved_ref(legacy_chat):
    server, path, rows, write = legacy_chat
    refs = write()
    # A previous release had the message locator but no recovery identity projection.
    old = json.loads(path.read_bytes())
    old["chats"][0]["compactionRecoveryRefs"] = [refs["src"]]
    atomic_io.atomic_write_json(path, old)
    loaded = transcripts.read_single_chat("chat", "", before=None, full=True)
    assert [r["itemId"] for r in loaded["chats"][0]["compactionRecoveryRefs"]] == ["src"]
    before = path.read_bytes()
    assert not json.loads(before)["chats"][0].get("compactionRecoveryRefsIncomplete")
    archive.blob_path(path, refs["src"]["digest"]).unlink()
    assert transcripts._read_chat_compaction_recovery("chat", "", carried=rows) == rows
    with pytest.raises(HTTPException) as blocked:
        transcripts._read_chat_compaction_recovery("chat", "", carried=[rows[0]])
    assert blocked.value.status_code == 409
    assert blocked.value.detail["chatId"] == "chat" and blocked.value.detail["itemId"] == "src"
    assert blocked.value.detail["ref"] == refs["src"]["digest"]
    assert path.read_bytes() == before


def test_legacy_unknown_is_distinct_from_confirmed_empty(legacy_chat):
    server, path, _, write = legacy_chat
    refs = write(False)
    original = path.read_bytes()
    blob = archive.blob_path(path, refs["ordinary"]["digest"])
    body = blob.read_bytes()
    blob.unlink()
    assert transcripts._read_chat_compaction_recovery("chat", "") == []
    assert transcripts.read_single_chat("chat", "", before=None, full=True)["chats"][0]["items"][1]["type"] == "error"
    assert path.read_bytes() == original
    blob.write_bytes(body)
    loaded = transcripts.read_single_chat("chat", "", before=None, full=True)
    assert loaded["chats"][0]["compactionRecoveryRefs"] == []
    assert json.loads(path.read_text())["chats"][0]["compactionRecoveryRefs"] == []
    blob.unlink()
    assert transcripts._read_chat_compaction_recovery("chat", "") == []

def test_exact_old_ref_after_same_item_rewrite_and_incomplete_recovery_body(legacy_chat):
    server, path, rows, write = legacy_chat
    refs = write()
    loaded = transcripts.read_single_chat("chat", "", before=None, full=True)["chats"][0]
    original_index = loaded["compactionRecoveryRefs"][0]
    changed = loaded["items"][-1]
    changed.pop("compactionRecovery")
    [packed], blobs = archive.encode_chats([loaded])
    for digest, blob in blobs.items():
        atomic_io.atomic_write_bytes(archive.blob_path(path, digest), blob["data"])
    current = packed["items"][-1][archive.REF_FIELD]
    packed["compactionRecoveryRefs"] = []
    atomic_io.atomic_write_json(path, {"version": 2, "chats": [packed]})
    assert transcripts._read_chat_compaction_recovery("chat", "", [refs["src"]]) == rows
    with pytest.raises(HTTPException) as missing:
        transcripts._read_chat_compaction_recovery("chat", "", [current])
    assert missing.value.detail["ref"] == current["digest"]

    # The file is readable, but one of the identities in the owning index has no body.
    changed["compactionRecovery"] = rows[0]
    [packed], blobs = archive.encode_chats([loaded])
    for digest, blob in blobs.items():
        atomic_io.atomic_write_bytes(archive.blob_path(path, digest), blob["data"])
    current = packed["items"][-1][archive.REF_FIELD]
    packed["compactionRecoveryRefs"] = [{**current, "recoveryKeys": original_index["recoveryKeys"]}]
    atomic_io.atomic_write_json(path, {"version": 2, "chats": [packed]})
    with pytest.raises(HTTPException) as missing:
        transcripts._read_chat_compaction_recovery("chat", "")
    assert missing.value.detail["itemId"] == "src"
    assert transcripts._read_chat_compaction_recovery("chat", "", carried=[rows[1]]) == [rows[1], rows[0]]
    # An old message blob may already be pruned. Its projected identities
    # can still be supplied by the rewritten item plus a carried body.
    archive.blob_path(path, original_index["digest"]).unlink()
    recovered = transcripts._read_chat_compaction_recovery("chat", "", [original_index], carried=[rows[1]])
    assert recovered == [rows[1], rows[0]]
