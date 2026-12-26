"""Private records follow the session binding and native history deletion lifecycle."""
import json

from agent_native_history_store import NativeHistoryStore, project_native_binding


def append_request_details(directory, session_id, project, rows):
    # A single private copy survives history compaction. Approval snapshots never include it.
    path = NativeHistoryStore(directory).request_details_path(session_id, project_native_binding(project))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write("".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows))


def request_details(directory, session_id, project, chat_id, client_turn_id, dispatch_id=""):
    path = NativeHistoryStore(directory).request_details_path(session_id, project_native_binding(project))
    rows = []
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if (not isinstance(row, dict) or row.get("sessionId") != session_id
                        or row.get("chatId") != chat_id or row.get("clientTurnId") != client_turn_id):
                    continue
                if dispatch_id and row.get("localDispatchId") != dispatch_id:
                    continue
                if not dispatch_id:
                    row.pop("items", None)
                rows.append(row)
    except FileNotFoundError:
        pass
    return rows
