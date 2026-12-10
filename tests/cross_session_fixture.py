"""Rebind the shared cross-session worker to the test's queue, ledger and event loop."""

from tests.app_turn_fixture import bind_app_turns


def bind_cross_session(monkeypatch, host, gateway):
    bind_app_turns(monkeypatch, host, gateway)
    monkeypatch.setattr(host.APP_TURNS, "events", host.EVENT_BUS)
    delivery = host.CROSS_SESSION
    monkeypatch.setattr(delivery, "_service", None)
    monkeypatch.setattr(delivery, "queue", gateway.turns.steering)
    monkeypatch.setattr(delivery, "runs", gateway.runtime_runs)
    monkeypatch.setattr(delivery, "questions", gateway.questions)
    monkeypatch.setattr(delivery, "approvals", gateway.approval_transactions)
    monkeypatch.setattr(delivery, "checkpoints", gateway.checkpoint_recovery)
    monkeypatch.setattr(delivery, "read_session", gateway.continuations.get_runtime_session)
    monkeypatch.setattr(delivery, "unfinished_handoff", gateway.progress_writes.unfinished_handoff)
    monkeypatch.setattr(delivery, "event_loop", host.EVENT_BUS.event_loop)
    monkeypatch.setattr(delivery, "broadcast", host.EVENT_BUS.broadcast_from_sync)
    monkeypatch.setattr(delivery, "execute", host.APP_TURNS.execute)
    monkeypatch.setattr(host.HANDOFF_ACTIONS, "instructions", gateway.instructions)
