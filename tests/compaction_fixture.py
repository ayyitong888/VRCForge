"""Use the same scoped sources for compaction as the backend runtime."""
from backend.agent.compaction import TurnCompactor


def make_compactor(turn, model, gateway):
    return TurnCompactor(
        turn, getattr(model, "prepare", lambda: model), goal=gateway.goal, memory_access=gateway.memory_access,
        checkpoint_recovery=gateway.checkpoint_recovery, approval_transactions=gateway.approval_transactions,
        runtime_runs=gateway.runtime_runs,
    )
