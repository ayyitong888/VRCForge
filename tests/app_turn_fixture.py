"""Bind a test gateway's state and engine to the desktop turn entry point."""


def bind_app_turns(monkeypatch, host, gateway):
    turns = host.APP_TURNS
    monkeypatch.setattr(turns, "engine", gateway.turns)
    monkeypatch.setattr(turns, "read_session", gateway.continuations.get_runtime_session)
    monkeypatch.setattr(turns, "runs", gateway.runtime_runs)
    monkeypatch.setattr(turns, "queue", gateway.turns.steering)
    monkeypatch.setattr(turns, "desktop", gateway.desktop)
    monkeypatch.setattr(turns, "approvals", gateway.approval_transactions)
    monkeypatch.setattr(turns, "seed_handoff_progress", gateway.progress_writes.seed_handoff)
    monkeypatch.setattr(turns.completion, "runs", gateway.runtime_runs)


def bind_tool_blocks(monkeypatch, host, gateway):
    """Use the same catalog, permission profile and session state as the isolated planner."""
    blocks = host.INTERNAL_TOOL_BLOCKS
    planner = gateway.turns.runtime_planner
    monkeypatch.setattr(blocks, "catalog", planner.catalog_view.source)
    monkeypatch.setattr(blocks, "scope", planner.catalog_scope)
    monkeypatch.setattr(blocks, "sessions", gateway.runtime_sessions)
    monkeypatch.setattr(blocks, "desktop", gateway.desktop)
    monkeypatch.setattr(blocks, "build_registry", gateway.registry_projection.build_tool_registry)
    monkeypatch.setattr(blocks, "skill_scope", gateway.turns.scope._runtime_skill_scope)


def bind_manual_compaction(monkeypatch, manual, gateway):
    monkeypatch.setattr(manual, "planner", gateway.turns.runtime_planner)
    monkeypatch.setattr(manual, "history_binding", gateway.turns._scoped_history_binding)
    monkeypatch.setattr(manual, "sessions", gateway.runtime_sessions)
    monkeypatch.setattr(manual, "progress", gateway.progress)
    monkeypatch.setattr(manual, "goal", gateway.goal)
    monkeypatch.setattr(manual, "questions", gateway.questions)
