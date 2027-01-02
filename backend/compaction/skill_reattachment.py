"""Hand off source addresses and exact page coverage without reattaching document bodies."""
from agent_handoff_guidance import guidance_continuation
from backend.compaction.knowledge_pointers import compact_knowledge


def boundary_guidance(snapshot, blocks, continuation, result, tail, recovery, todos, epoch):
    archived = result.get("archivedGuidanceReads", ())
    if continuation.get("archivedGuidanceReads") or archived:
        continuation.update(guidance_continuation(
            continuation.get("archivedGuidanceReads", ()), archived, tail, need=result.get("_guidanceNeed"),
        ))
    ledger, sources = compact_knowledge(snapshot.get("knowledgeLedger", {}),
        continuation.get("archivedGuidanceReads", ()), recovery, todos, epoch)
    if ledger:
        blocks["knowledgeLedger"] = ledger
    if sources:
        continuation["knowledgeSources"] = sources
