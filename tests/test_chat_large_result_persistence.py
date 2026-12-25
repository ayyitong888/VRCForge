"""Large complete tool evidence must survive the actual chat storage boundary."""


from dashboard_api_models import ChatTranscriptsRequest
from fastapi import HTTPException
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from backend.common import atomic_io
from backend.sessions import project_index as chat_project_index
from backend.sessions import transcripts
from backend.host import composition as server
from session_store_integrity import scan_session_store
import test_dashboard_server as _dashboard_fixture


@pytest.fixture
def storage():
    fixture = _dashboard_fixture.DashboardServerTests('test_chat_get_blocks_oversized_record_count_without_loading_unsavable_state')
    fixture.setUp()
    try:
        yield Path(fixture.tuning_store_dir.name)
    finally:
        fixture.tearDown()


def large_chat(project=''):
    result = {'ok': True, 'text': 'complete evidence ' * 160000 + 'LAST_FACT'}
    steps = [{'tool': 'read_fixture', 'status': 'executed', 'result': result,
              'modelInformation': {'payload': {'text': json.dumps(result)}}}]
    response = {'ok': True, 'plan': {'reply': 'Done', 'summary': 'Done',
                'planner': 'llm', 'shellNeeded': False, 'steps': steps}, 'steps': steps}
    return {'id': 'large-chat', 'projectPath': project,
            'items': [{'id': f'agent-{i}', 'type': 'agent', 'response': response} for i in range(2)]}


@pytest.mark.parametrize('project_owned', [False, True])
def test_complete_agent_items_over_index_limit_round_trip(storage, project_owned):
    project = storage / 'Project'
    project.mkdir()
    chat = large_chat(str(project) if project_owned else '')
    assert len(json.dumps(chat).encode()) > chat_project_index.CHAT_TRANSCRIPTS_MAX_BYTES
    saved, _, _ = transcripts.write_chat_transcripts_storage(ChatTranscriptsRequest(chats=[chat]))
    assert saved['ok']
    path = chat_project_index.project_chat_transcripts_path(str(project)) if project_owned else chat_project_index.chat_transcripts_path()
    target = transcripts.chat_store_target(path, scope='project' if project_owned else 'app', project_path=str(project))
    loaded, source, recovery = transcripts.load_chat_transcript_file(target, scope='project' if project_owned else 'app')
    assert recovery is None and source['status'] == 'ok'
    assert loaded == [{**chat, 'compactionRecoveryRefs': []}]
    assert path.stat().st_size < chat_project_index.CHAT_TRANSCRIPTS_MAX_BYTES
    # Old readers must identify an unsupported document, not quarantine new references.
    assert json.loads(path.read_text(encoding='utf-8'))['version'] == 2
    old_scan = scan_session_store(replace(target, known_document_versions=(1,)))
    assert old_scan['status'] == 'unsupported'


def test_archive_transaction_failure_leaves_no_new_payloads(storage):
    chat = large_chat()
    original_write = atomic_io.atomic_write_bytes
    index = chat_project_index.chat_project_index_path()
    def fail_index(path, data):
        if path == index:
            raise OSError('injected index write failure')
        return original_write(path, data)
    with patch.object(atomic_io, 'atomic_write_bytes', side_effect=fail_index):
        with pytest.raises(HTTPException) as error:
            transcripts.write_chat_transcripts_storage(ChatTranscriptsRequest(chats=[chat]))
    assert error.value.status_code == 500
    assert not chat_project_index.chat_transcripts_path().exists()
    assert not list(storage.rglob('*.gz'))


def test_storage_oserror_log_is_phase_and_errno_only(storage):
    chat = large_chat()
    index = chat_project_index.chat_project_index_path()
    events = []
    original_write = atomic_io.atomic_write_bytes

    def fail_index(path, data):
        if path == index:
            raise PermissionError(13, "denied", str(path))
        return original_write(path, data)

    def capture(level, scope, message, data=None, **kwargs):
        events.append((level, scope, message, data, kwargs))

    with patch.object(atomic_io, "atomic_write_bytes", side_effect=fail_index), \
         patch.object(server.DASHBOARD_LOGS.manager, "emit", side_effect=capture):
        with pytest.raises(HTTPException) as error:
            transcripts.write_chat_transcripts_storage(ChatTranscriptsRequest(chats=[chat]))

    assert error.value.status_code == 500
    assert len(events) == 1
    level, scope, message, data, kwargs = events[0]
    assert (level, scope, message) == (
        "error", "chat_storage", "Chat transcript storage write failed."
    )
    assert data == {
        "stage": "project_index_write",
        "exceptionType": "PermissionError",
        "errno": 13,
        "winerror": None,
    }
    assert kwargs == {"context": None, "essential": True}
    assert str(storage) not in repr(events)


def test_missing_archive_blocks_read_and_preserves_source(storage):
    from chat_transcript_archive import blob_path, REF_FIELD
    transcripts.write_chat_transcripts_storage(ChatTranscriptsRequest(chats=[large_chat()]))
    path = chat_project_index.chat_transcripts_path()
    snapshot = path.read_bytes()
    item = json.loads(snapshot)['chats'][0]['items'][0]
    blob_path(path, item[REF_FIELD]['digest']).unlink()
    loaded, source, recovery = transcripts.load_chat_transcript_file(transcripts.chat_store_target(path, scope='app'), scope='app')
    assert loaded == [] and source['status'] == 'needs_repair'
    assert recovery['reason'] == 'chat_archive_unavailable'
    assert path.read_bytes() == snapshot


def test_api_cannot_submit_stored_references(storage):
    from chat_transcript_archive import encode_chats
    packed, _ = encode_chats([large_chat()])
    with pytest.raises(HTTPException) as error:
        transcripts.write_chat_transcripts_storage(ChatTranscriptsRequest(chats=packed))
    assert error.value.status_code == 422
    assert not chat_project_index.chat_transcripts_path().exists()
