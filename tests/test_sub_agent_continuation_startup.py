"""Exercise the app-owned continuation replay without opening a user profile."""
import asyncio
from backend.application.subagents import replay_sub_agent_parent_continuations
from threading import get_ident
from types import SimpleNamespace


def test_interrupted_sub_agent_notices_are_written_off_the_event_loop_in_order():
    event_loop_thread = get_ident()
    calls = []
    notices = []

    def record_notice(**notice):
        notices.append((get_ident(), notice))
        calls.append(notice["owned_id"])

    def replay_pending():
        calls.append("pending")
        return 1

    tasks = SimpleNamespace(
        interrupted_parent_continuations=lambda: [
            {"subAgentTaskId": "first", "taskSeed": {"sessionId": "chat"}},
            {"subAgentTaskId": "second"},
        ],
        replay_parent_continuations=replay_pending,
    )
    assert asyncio.run(replay_sub_agent_parent_continuations(
        tasks, record_notice, lambda: {"delivered": 0}, lambda: None, lambda *args: None,
    )) == 1
    assert calls == ["first", "second", "pending"]
    assert all(thread != event_loop_thread for thread, _ in notices)
    assert [notice["task_seed"] for _, notice in notices] == [{"sessionId": "chat"}, None]
