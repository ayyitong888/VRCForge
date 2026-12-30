import json
from copy import deepcopy
from types import SimpleNamespace

from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, native_runtime_observation
from backend.compaction.completion_facts import DRIVER_SCAN, FACE_TRACKING_EFFECT, RUNTIME_READ, completion, pinned_section
from backend.context.instructions import project_provider_history
from context_compaction import MODEL_HANDOFF_PREFIX


def test_only_current_host_milestone_replaces_the_matching_handoff_row():
    current = completion("Avatar", "face_tracking", "completed", "2026-12-11T10:00:00+00:00", "read-manager",
                         DRIVER_SCAN, evidence_stage=FACE_TRACKING_EFFECT)
    removed = completion("Avatar/Spare", "face_tracking", "invalidated", "2026-12-11T11:00:00+00:00", "spare-removed", RUNTIME_READ)
    note = "Original handoff narrative."
    handoff = {"role": "assistant", "content": MODEL_HANDOFF_PREFIX + pinned_section([current, removed]) + note}
    todos = [{"milestones": [current]}]
    slot = native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({"activeTodo": todos}))
    user = {"role": "user", "content": slot["content"]}
    metadata = SimpleNamespace(provider="chatgpt", provider_route="", thinking_level="none")
    history = [slot, handoff, user]
    original = deepcopy(history)

    sent = project_provider_history(metadata, history, todo_items=todos)
    projected_slot = native_runtime_observation(
        NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({"activeTodo": [{"confirmedReceiptRefs": ["read-manager"]}]}, separators=(",", ":"))
    )
    projected_handoff = {
        "role": "system",
        "content": NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(
            {"source": "runtime", "priorAssistantText": handoff["content"]},
            ensure_ascii=False,
            separators=(",", ":"),
        ),
    }
    assert sent == [projected_slot, projected_handoff, user]
    assert history == original

    cleared = native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({"activeTodo": []}))
    assert project_provider_history(metadata, [*history, cleared], todo_items=[]) == [projected_slot, projected_handoff, user, cleared]
    assert project_provider_history(metadata, [handoff, user], todo_items=todos) == [projected_handoff, user]
    newer = [{"milestones": [{**current, "observedAt": "2026-12-11T12:00:00+00:00", "receiptId": "fresh-read"}]}]
    assert project_provider_history(metadata, history, todo_items=newer) == [projected_slot, projected_handoff, user]
