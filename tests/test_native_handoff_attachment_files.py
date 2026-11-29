import hashlib
import re
from threading import RLock

from agent_native_history_store import NativeHistoryStore
from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts, native_model_history
from agent_tool_result_reader import bind_tool_result_context, read_tool_result


def _state(store):
    return AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(
        shared_state_lock=RLock(), native_history_store=store,
    ))


def _read_owned_text(state, message_id):
    with bind_tool_result_context(
        "session", "turn", "isolated", [],
        handoff_lookup=lambda _key, identity: state.native_handoff_archive(
            "session", binding="route", message_id=identity,
        ),
    ):
        arguments = {"messageId": message_id}
        parts = []
        while True:
            page = read_tool_result(arguments, sanitize=lambda value, _limit: str(value))
            parts.append(page["text"])
            if not page["hasMore"]:
                return "".join(parts), len(parts)
            arguments = page["nextRequest"]["arguments"]


def test_ordinary_user_text_is_preserved_regardless_of_log_or_quote_shape(tmp_path):
    store = NativeHistoryStore(tmp_path / "history")
    state = _state(store)
    original = ("Use INFO as a heading for each entry in the final report.\n\n"
                + ("INFO " + "user-authored prose " * 10 + "\n") * 12
                + "\n> Keep this requirement verbatim.")
    first = state.begin_native_turn("session", binding="route", turn_id="turn", input_id="question", message=original)
    [sent] = native_model_history(first["messages"], handoff_snapshot=first)
    assert sent["content"] == original
    _, blocks = state.native_handoff_projection(first, character_budget=20_000)
    [projected] = blocks["taskInputs"]
    assert projected["text"] == original
    assert not list(store.directory.glob("*.attachments/*.txt"))


def test_oversized_user_text_is_scoped_and_reads_exact_file_pages_after_reopen(tmp_path):
    store = NativeHistoryStore(tmp_path / "history")
    state = _state(store)
    ask = "Which component failed to start?"
    body = "Unsupported component " + "原始纯文本\r\n" * 3500
    original = ask + "\r\n" + body
    first = state.begin_native_turn("session", binding="route", turn_id="turn", input_id="question", message=original)
    [sent] = native_model_history(first["messages"], handoff_snapshot=first)
    assert sent["content"].startswith(original[:180])
    assert "pasted-text-1.txt" in sent["content"] and "lines" in sent["content"] and "characters" in sent["content"]
    assert body not in sent["content"]
    attachment_id = re.search(r'messageId="(attachment:[^"]+)"', sent["content"])[1]
    saved = store.load("session", "route")["native"]
    record = saved["handoffArchive"][attachment_id]
    assert record["fileName"] == "pasted-text-1.txt" and "text" not in record
    [sidecar] = list(store.directory.glob("*.attachments/*.txt"))
    assert sidecar.read_bytes() == original.encode("utf-8")

    reopened = _state(store)
    assert reopened.native_handoff_archive("other-session", binding="route", message_id=attachment_id) is None
    assert reopened.native_handoff_archive("session", binding="other-route", message_id=attachment_id) is None
    content, pages = _read_owned_text(reopened, attachment_id)
    assert content == original and pages > 1
    assert _read_owned_text(reopened, "question")[0] == original

    steer = "Does this repeat?\n" + body
    state.append_native_user("session", binding="route", input_id="steer", message=steer)
    reopened = _state(store)
    [latest] = reopened.native_conversation("session", binding="route")["messages"][-1:]
    assert latest["content"].startswith("Does this repeat?\n") and body not in latest["content"]
    attachment_id = re.search(r'messageId="(attachment:[^"]+)"', latest["content"])[1]
    assert _read_owned_text(reopened, attachment_id)[0] == steer


def test_attachment_file_failure_falls_back_and_session_delete_preserves_unknown_file(tmp_path, monkeypatch):
    store = NativeHistoryStore(tmp_path / "history")
    state = _state(store)
    body = "log marker\r\n" * 6000
    write = store._write_atomic

    def unavailable(path, raw):
        if path.suffix == ".txt":
            raise PermissionError("fixture cannot write a text file")
        return write(path, raw)

    monkeypatch.setattr(store, "_write_atomic", unavailable)
    original = "What happened?\n" + body
    first = state.begin_native_turn("session", binding="route", turn_id="turn", input_id="question", message=original)
    attachment_id = re.search(r'messageId="(attachment:[^"]+)"', first["messages"][0]["content"])[1]
    assert _read_owned_text(_state(store), attachment_id)[0] == original

    monkeypatch.setattr(store, "_write_atomic", write)
    state.append_native_user("session", binding="route", input_id="follow-up", message="Continue")
    [sidecar] = list(store.directory.glob("*.attachments/*.txt"))
    unknown = sidecar.parent / (hashlib.sha256(b"unowned text").hexdigest() + ".txt")
    unknown.write_bytes(b"unowned text")
    store.delete("session")
    assert not sidecar.exists()
    assert unknown.read_bytes() == b"unowned text"
