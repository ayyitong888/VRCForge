"""Contract completed task branches while retaining their sources and external dependencies."""

from collections import defaultdict
from graphlib import CycleError, TopologicalSorter

from agent_handoff_sources import HOST_NODE_OWNERSHIP


NATIVE_HANDOFF_STATE_CHARS = 30_000
_TERMINAL_STATES = {"done", "abandoned", "success", "failure", "closed"}
_SETTLED_INDEX_HEADER = (
    'Settled operations (ID and final status). Read the original with '
    'vrcforge_read_tool_result(messageId="operation:<ID>").'
)
_OPERATION_FIELDS = {"toolTask", "toolAttempt", "operationRef", "attemptReceiptId", "attemptActionId",
                     "correctionOriginCallId", "correctionReceiptId", "correctionResult", "requestedSelector",
                     "resultPage", "resultRef", "archivedOperation", "settledOperationIndex"}
_NARRATIVE_FIELDS = {"kind", "text", "status", "reason", "facts", "scope", "todoId", "group", "userRequirement", "order"}


def task_narrative(graph: dict) -> dict:
    """Present the plan and its outcomes without repeating the operation ledger."""
    nodes = {}
    for key, node in graph["nodes"].items():
        description = {name: value for name, value in node.items() if name in _NARRATIVE_FIELDS}
        if isinstance(facts := description.get("facts"), list):
            description["facts"] = [fact["text"] for fact in facts]
        nodes[key] = description
    edges = [[*edge[:3], {key: value for key, value in edge[3].items() if key != "evidence"}]
             if len(edge) == 4 and isinstance(edge[3], dict) else edge for edge in graph["edges"]]
    return {**graph, "nodes": nodes, "edges": edges}


def _brief_operation(node: dict) -> dict:
    if not _OPERATION_FIELDS.intersection(node):
        return node
    brief = {key: value for key, value in node.items()
             if key not in _OPERATION_FIELDS - {"operationRef", "attemptReceiptId"} and key != "evidence"
             and not (key == "operationRef" and value is None)}
    if tool := node.get("toolTask"):
        brief["toolTask"] = {key: tool[key] for key in ("callId", "scopeId", "state", "sourceRead", "operationKind") if key in tool}
        if tool.get("failureReason"):
            brief["reason"] = tool["failureReason"]
        elif node.get("status") != "done" and tool.get("state") not in (None, "verified"):
            brief.setdefault("reason", tool["state"].replace("_", " "))
    return brief


def pack_native_handoff(summary: str, archive: dict) -> str:
    """Project the graph while keeping exact, session-owned terminal records by ID."""
    from agent_handoff_graph import parse_handoff_graph, serialize_handoff_graph

    if (graph := parse_handoff_graph(summary)) is None:
        return summary
    nodes, edges = graph["nodes"], graph["edges"]
    index_id = next((key for key, node in nodes.items() if node.get("settledOperationIndex")), None)
    previous_index = nodes.get(index_id, {}).get("text", "").splitlines()[1:]
    receipt_ids = dict.fromkeys(node["attemptReceiptId"] for node in nodes.values() if node.get("attemptReceiptId"))
    recent_receipts = set(list(receipt_ids)[-4:])
    connected = {key for edge in edges if edge[1] != "attempt_of" for key in (edge[0], edge[2])}
    failed_calls = {key for key, node in nodes.items() if (node.get("toolTask") or {}).get("state") == "failed"
                    and not node.get("operationRef") and key not in connected}
    settled = {
        key for key, node in nodes.items()
        if key != index_id and (node.get("status") in _TERMINAL_STATES or key in failed_calls)
        and not node.get("todoId")
        and node.get("attemptReceiptId") not in recent_receipts
        and (node.get("toolTask") or {}).get("callId") not in recent_receipts
        and (node.get("operationRef") or {}).get("callId") not in recent_receipts
    }
    retained = nodes.keys() - settled
    anchors = {member for node in nodes.values() for order in [node.get("order")] if order
               for phase in ("before", "after") for member in order[phase]}
    linked = defaultdict(list)
    owners = {}
    for edge in edges:
        source, relation, target = edge[:3]
        linked[source].append(edge)
        linked[target].append(edge)
        if relation == "attempt_of":
            owners[source] = target
        if (source in retained and relation in {"depends_on", "blocked_by", "attempt_of", "belongs_to", "replaced_by"}
                or relation == "constrains" and nodes[source].get("userRequirement")):
            anchors.add(target)
        if (relation == "belongs_to" and (nodes[target].get("group") or nodes[target].get("userRequirement"))
                or target in retained and relation == "replaced_by"):
            anchors.add(source)
        if relation == "attempt_of" and target in retained and nodes[source]["status"] == "failure":
            anchors.add(source)
    anchors.update(owners[node] for node in anchors & owners.keys())
    packed_nodes = {}
    lines = dict(line.split(" ", 1) for line in previous_index if " " in line)
    for key, node in nodes.items():
        if key == index_id:
            continue
        brief = _brief_operation(node) if key not in settled else None
        if brief != node and not node.get("archivedOperation"):
            ref = f"operation:{key}"
            archive[ref] = {"id": ref, "source": "assistant", "text": serialize_handoff_graph(
                {"id": key, "node": node, "edges": linked[key]})}
        if brief is not None:
            packed_nodes[key] = node if brief == node else brief
            continue
        lines.pop(key, None)
        if key in anchors:
            # Keep only the typed status needed by an active relationship.
            kind = node["kind"]
            packed_nodes[key] = {"kind": kind, "status": node["status"],
                                 "text": node["text"] if len(node["text"]) <= 240 else "Archived",
                                 "archivedOperation": True,
                                 **({"reason": node["reason"] if len(node["reason"]) <= 240 else "Archived"}
                                    if kind == "attempt" else {}),
                                 **({"facts": "Archived"} if kind == "issue" else {})}
        else:
            lines[key] = "failure" if key in failed_calls else node["status"]

    packed_edges = [edge for edge in edges if edge[0] in packed_nodes and edge[2] in packed_nodes]
    packed = {**graph, "nodes": packed_nodes, "edges": packed_edges}
    base = serialize_handoff_graph(packed)
    if packed == graph:
        return summary
    if not lines or len(base) >= NATIVE_HANDOFF_STATE_CHARS:
        return base
    if index_id is None:
        index_id = "settled-operations"
        while index_id in nodes:
            index_id += "_"
    # All slugs and statuses are ASCII. Each escaped newline costs two characters.
    index = {"kind": "task", "status": "done", "text": _SETTLED_INDEX_HEADER, "settledOperationIndex": True}
    packed_nodes[index_id] = index
    room = NATIVE_HANDOFF_STATE_CHARS - len(serialize_handoff_graph(packed))
    visible = []
    for key, state in reversed(lines.items()):
        line = f"\n{key} {state}"
        if len(line) + 1 > room:
            break
        room -= len(line) + 1
        visible.append(line)
    if not visible:
        return base
    index["text"] += "".join(reversed(visible))
    return serialize_handoff_graph(packed)


def fold_completed_subtrees(graph: dict, *, archive_message_id: str | None = None) -> dict:
    nodes = dict(graph["nodes"])
    edges = graph["edges"]
    children = defaultdict(set)
    parents = defaultdict(set)
    order_sources = {member for node in nodes.values() for order in [node.get("order")] if order
                     for phase in ("before", "after") for member in order[phase]}
    delivery_tasks = {target for source, relation, target, *_ in edges
                      if relation == "constrains" and nodes[source].get("userRequirement")}
    delivery_tasks.update(source for source, relation, target, *_ in edges
                          if relation == "belongs_to" and nodes[target].get("userRequirement"))
    for source, relation, target, *_ in edges:
        if relation == "belongs_to":
            children[target].add(source)
            parents[source].add(target)

    for root, root_node in graph["nodes"].items():
        if root not in nodes or root_node["kind"] != "task" or root_node.get("status") != "done":
            continue
        branch = {root}
        pending = list(children[root])
        while pending:
            child = pending.pop()
            if child in nodes and child not in branch:
                branch.add(child)
                pending.extend(children[child])
        if any(nodes[node].get("status") != "done" or len(parents[node]) != 1 for node in branch - {root}):
            continue

        # A shared decision, open issue or cross-task replacement chain remains independently addressable.
        details = set()
        for source, relation, target, *_ in edges:
            if relation == "attempt_of" and target in branch:
                details.add(source)
            elif (relation == "constrains" and target in branch and nodes[source].get("scope") != "graph"
                  and not nodes[source].get("userReplyId") and not nodes[source].get("userRequirement")):
                details.add(source)
            elif relation == "blocked_by" and source in branch and nodes[target]["status"] == "closed":
                details.add(target)
        shared = set()
        neighbors = defaultdict(set)
        for source, _, target, *_ in edges:
            if source in details and target in details:
                neighbors[source].add(target)
                neighbors[target].add(source)
            if source in details and target not in details and target not in branch:
                shared.add(source)
            if target in details and source not in details and source not in branch:
                shared.add(target)
        pending = list(shared)
        while pending:
            for neighbor in neighbors[pending.pop()] - shared:
                shared.add(neighbor)
                pending.append(neighbor)

        removed = (branch - {root}) | (details - shared)
        if (not removed or removed & (order_sources | delivery_tasks)
                or any(HOST_NODE_OWNERSHIP.intersection(nodes[node]) for node in removed)):
            continue
        pointers = []
        seen = set()
        for node_id, node in nodes.items():
            if node_id in removed or node_id == root:
                for pointer in node.get("evidence", []):
                    identity = (pointer["type"], pointer["id"])
                    if identity not in seen:
                        seen.add(identity)
                        pointers.append(pointer)
        if not pointers:
            continue
        if archive_message_id:
            pointers.append({"type": "message", "id": archive_message_id})
        owned = removed | {root}
        kept = {}
        for source, relation, target, *properties in edges:
            if source in removed or target in removed:
                if source in owned and target in owned:
                    continue
                # Dependencies on an already completed child remain satisfied by the collapsed task.
                # Its own historical outgoing prerequisites are recoverable from the source pointers.
                if source in removed and relation == "depends_on":
                    continue
                source = root if source in removed else source
                target = root if target in removed else target
            kept[(source, relation, target)] = [source, relation, target, *properties]
        # A task outside the branch can sit between a completed child and its parent.
        # Contracting such a branch would invent a dependency cycle.
        ordering = TopologicalSorter()
        for source, relation, target in kept:
            if relation == "depends_on":
                ordering.add(source, target)
        try:
            ordering.prepare()
        except CycleError:
            continue
        nodes[root] = {**nodes[root], "evidence": pointers}
        for node_id in removed:
            del nodes[node_id]
        edges = list(kept.values())
    return {**graph, "nodes": nodes, "edges": edges}
