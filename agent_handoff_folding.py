"""Contract completed task branches while retaining their sources and external dependencies."""

import json
from collections import defaultdict
from graphlib import CycleError, TopologicalSorter

from agent_handoff_sources import HOST_NODE_OWNERSHIP
from backend.agent.handoff_reads import archived_operation


NATIVE_HANDOFF_STATE_CHARS = 64_000
_SETTLED_WINDOW = 40
_FAILED_WINDOW = 8
_TERMINAL_STATES = {"done", "abandoned", "success", "failure", "closed", "interrupted"}
_COMPLETED_STATES = {"done", "success", "closed"}
_SETTLED_INDEX_HEADER = (
    "Settled operations (node ID, final status, optional versioned messageId). "
    "Exact messageIds are in recentSettledOperations."
)
_OPERATION_FIELDS = {"toolTask", "toolAttempt", "operationRef", "attemptReceiptId", "attemptActionId",
                     "correctionOriginCallId", "correctionReceiptId", "correctionResult", "requestedSelector",
                     "resultPage", "resultRef", "archivedOperation", "settledOperationIndex"}
_NARRATIVE_FIELDS = {"kind", "text", "status", "reason", "facts", "scope", "todoId", "group", "userRequirement", "order",
                     "keyOutputs", "milestone", "archivedWorkingSet"}


def handoff_character_budget(context_limit: int) -> int:
    return max(30_000, min(NATIVE_HANDOFF_STATE_CHARS, context_limit // 2))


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


def _store(archive: dict, identity: str, payload: dict) -> str:
    from agent_handoff_graph import serialize_handoff_graph

    text = serialize_handoff_graph(payload)
    candidate, revision = identity, 1
    while candidate in archive:
        if archive[candidate]["text"] == text:
            return candidate
        revision += 1
        candidate = f"{identity}:{revision}"
    archive[candidate] = {"id": candidate, "source": "assistant", "text": text}
    return candidate


def restore_working_handoff(graph: dict, archive: dict) -> dict:
    from agent_handoff_graph import parse_handoff_graph

    for node in graph["nodes"].values():
        if isinstance(identity := node.get("archivedWorkingSet"), str) and identity.startswith("working-set:"):
            if record := archive.get(identity):
                return parse_handoff_graph(record["text"]) or graph
    return graph


def settled_operation_rows(index_node: dict):
    """Read the bounded visible operation index, including its older two-column form."""
    for line in index_node.get("text", "").splitlines()[1:]:
        parts = line.split()
        if len(parts) not in {2, 3} or parts[1] not in _TERMINAL_STATES:
            continue
        operation_id, state = parts[:2]
        yield {"id": operation_id, "status": state,
               "messageId": parts[2] if len(parts) == 3 else f"operation:{operation_id}"}


def _settled_index(graph: dict, archive: dict, lines: dict, index_id: str, previous_page: str) -> None:
    completed = [key for key, (state, _) in lines.items() if state in _COMPLETED_STATES]
    failed = [key for key, (state, _) in lines.items() if state not in _COMPLETED_STATES]
    keep = set(completed[-_SETTLED_WINDOW:] + failed[-_FAILED_WINDOW:])
    old = [key for key in lines if key not in keep]
    next_page = int(previous_page.split(":")[1]) + 1 if previous_page else 1
    for offset in range(0, len(old), _SETTLED_WINDOW):
        page = f"settled-page:{next_page}"
        operations = [{"id": key, "status": lines[key][0], "messageId": lines[key][1]}
                      for key in old[offset:offset + _SETTLED_WINDOW]]
        previous_page = _store(archive, page, {"operations": operations, "previousPage": previous_page or None})
        next_page += 1
    if not lines and not previous_page:
        return
    rows = [f"{key} {state}" + (f" {ref}" if ref != f"operation:{key}" else "")
            for key, (state, ref) in lines.items() if key in keep]
    if previous_page:
        rows.append(f'Older operations: vrcforge_read_tool_result(messageId="{previous_page}")')
    graph["nodes"][index_id] = {
        "kind": "task", "status": "done", "text": "\n".join([_SETTLED_INDEX_HEADER, *rows]),
        "settledOperationIndex": True, "settledIndexVersion": 1,
        **({"settledPage": previous_page} if previous_page else {}),
    }


def _project_overflow(graph: dict, archive: dict, budget: int) -> dict:
    from agent_handoff_graph import handoff_view, serialize_handoff_graph

    nodes = graph["nodes"]
    reference = _store(archive, "working-set:graph", graph)
    index = {key: node for key, node in nodes.items() if node.get("settledOperationIndex")}
    marker = "working-set-archive"
    while marker in nodes:
        marker += "_"
    index[marker] = {"kind": "decision", "text": f'Full working set: vrcforge_read_tool_result(messageId="{reference}")',
                     "archivedWorkingSet": reference}
    projected = {**graph, "nodes": index, "edges": []}
    size = len(serialize_handoff_graph(projected))
    view = handoff_view(graph)
    priority = dict.fromkeys([*view["openIssueIds"], *view["readyTaskIds"],
                              *(key for key, node in nodes.items() if node.get("milestone")),
                              *(key for key, node in nodes.items() if not node.get("userReplyId")), *reversed(nodes)])
    for key in priority:
        node = nodes[key]
        if node.get("settledOperationIndex"):
            continue
        brief = {field: node[field] for field in ("kind", "status", "group", "todoId", "userRequirement", "milestone")
                 if field in node}
        if node.get("userRequirement"):
            brief["evidence"] = [next(pointer for pointer in node["evidence"] if pointer["type"] == "message")]
        if node.get("milestone"):
            brief["evidence"] = [item for item in node.get("evidence", ()) if item["id"].startswith("subgraph:")]
            brief["keyOutputs"] = node.get("keyOutputs", [])[:2]
        if node.get("operationRef"):
            brief["operationRef"] = node["operationRef"]
        brief["text"] = node["text"][:180]
        if node["kind"] == "issue":
            brief["facts"] = "See full working set"
        if node["kind"] == "attempt":
            brief["reason"] = node["reason"][:120]
        cost = len(serialize_handoff_graph({key: brief})) - 1
        if size + cost <= budget:
            index[key] = brief
            size += cost
    return projected


def pack_native_handoff(summary: str, archive: dict, *, character_budget: int = NATIVE_HANDOFF_STATE_CHARS) -> str:
    """Keep the operation index and contract cold graph detail into recoverable records."""
    from agent_handoff_graph import parse_handoff_graph, serialize_handoff_graph

    if (graph := parse_handoff_graph(summary)) is None:
        return summary
    graph = restore_working_handoff(graph, archive)
    nodes, edges = graph["nodes"], graph["edges"]
    index_id = next((key for key, node in nodes.items() if node.get("settledOperationIndex")), "settled-operations")
    while index_id in nodes and not nodes[index_id].get("settledOperationIndex"):
        index_id += "_"
    previous = nodes.get(index_id, {})
    page = previous.get("settledPage", "")
    lines = {row["id"]: (row["status"], row["messageId"]) for row in settled_operation_rows(previous)}
    # Older versions could drop the entire index while retaining its exact operation records.
    if not previous.get("settledIndexVersion"):
        archived_lines = {}
        for ref, entry in archive.items():
            if ref.startswith("operation:") and ref.count(":") == 1:
                try:
                    document = json.loads(entry["text"])
                except ValueError:
                    continue
                if isinstance(document, dict) and (state := document.get("node", {}).get("status")) in _TERMINAL_STATES:
                    key = ref.removeprefix("operation:")
                    if key not in lines:
                        archived_lines[key] = (state, ref)
        lines = {**archived_lines, **lines}

    phases = {edge[2] for edge in edges if edge[1] == "belongs_to"}
    settled = {key for key, node in nodes.items() if key != index_id and node.get("status") in _TERMINAL_STATES
               and not node.get("todoId") and not node.get("milestone")}
    linked = defaultdict(list)
    protected = {member for node in nodes.values() for order in [node.get("order")] if order
                 for side in ("before", "after") for member in order[side]}
    for edge in edges:
        source, relation, target = edge[:3]
        linked[source].append(edge)
        linked[target].append(edge)
        if relation != "attempt_of" or target not in settled:
            protected.update((source, target))
    phase_members = {source for source, relation, _, *_ in edges if relation == "belongs_to"}
    protected.update(source for source, relation, target, *_ in edges
                     if relation == "attempt_of" and target in phase_members | phases)
    packed_nodes = {}
    for key, node in nodes.items():
        if key == index_id:
            continue
        if key in settled:
            status = node["status"]
            previous_status, ref = lines.get(key, (None, f"operation:{key}"))
            changed_evidence = False
            # A completed preflight stays "done" even when its new result blocks import.
            if (node.get("correctionReceiptId") or node.get("packagePreflight")) and ref in archive:
                previous_node = archived_operation(archive, key, ref)
                changed_evidence = any(previous_node.get(field) != node.get(field)
                                       for field in ("correctionReceiptId", "correctionResult", "packagePreflight"))
            if node.get("settledIndexed") != status or changed_evidence:
                archived_count = len(archive)
                if ref not in archive or previous_status != status or changed_evidence:
                    ref = _store(archive, f"operation:{key}", {"id": key, "node": node, "edges": linked[key]})
                # A replay can surface the same receipt after it has dropped
                # out of the visible window. Keep its existing page and order.
                if changed_evidence or (previous_status != status and (previous_status is not None or len(archive) != archived_count)):
                    lines.pop(key, None)
                    lines[key] = (status, ref)
            if key not in protected:
                continue
            if (not node.get("archivedOperation") and key not in phases
                    and not any(edge[1] == "belongs_to" for edge in linked[key])):
                node = {**_brief_operation(node), "text": node["text"][:240], "archivedOperation": True}
            node = {**node, "settledIndexed": status}
        packed_nodes[key] = node
    packed = {**graph, "nodes": packed_nodes,
              "edges": [edge for edge in edges if edge[0] in packed_nodes and edge[2] in packed_nodes]}
    _settled_index(packed, archive, lines, index_id, page)
    text = serialize_handoff_graph(packed)
    if len(text) > character_budget:
        packed = fold_completed_subtrees(packed, archive=archive, source_graph=graph)
        text = serialize_handoff_graph(packed)
    return text if len(text) <= character_budget else serialize_handoff_graph(_project_overflow(packed, archive, character_budget))


def fold_completed_subtrees(
    graph: dict, *, archive: dict | None = None, source_graph: dict | None = None,
    recovery_message_id: str = "",
) -> dict:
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
        if (root not in nodes or root_node["kind"] != "task"
                or not (root_node.get("status") == "done" or archive is not None and root_node.get("group"))):
            continue
        branch = {root}
        pending = list(children[root])
        while pending:
            child = pending.pop()
            if child in nodes and child not in branch:
                branch.add(child)
                pending.extend(children[child])
        terminal = {"done", "abandoned"} if archive is not None else {"done"}
        if any((nodes[node].get("status") not in terminal
                and not (archive is not None and nodes[node].get("group") and children[node] & branch))
               or len(parents[node]) != 1 for node in branch - {root}):
            continue
        if archive is not None and (not any(nodes[node].get("status") == "done" for node in branch)
                or any(source in branch and relation == "blocked_by" and nodes[target]["status"] == "open"
                       for source, relation, target, *_ in edges)):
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
                or archive is None and any(HOST_NODE_OWNERSHIP.intersection(nodes[node]) for node in removed)):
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
        if not pointers and archive is None:
            continue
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
        if archive is None:
            if recovery_message_id:
                pointers.append({"type": "message", "id": recovery_message_id})
            nodes[root] = {**nodes[root], "evidence": pointers}
        else:
            original = source_graph or graph
            incident = [edge for edge in original["edges"] if edge[0] in owned or edge[2] in owned]
            sources = owned | {key for edge in incident for key in (edge[0], edge[2])}
            reference = _store(archive, f"subgraph:{root}", {**original,
                "nodes": {key: node for key, node in original["nodes"].items() if key in sources}, "edges": incident})
            receipt_ids = {pointer["id"] for pointer in pointers if pointer["type"] == "receipt"}
            for member in owned:
                node = original["nodes"].get(member, {})
                for fact in node.get("facts", ()) if isinstance(node.get("facts"), list) else ():
                    receipt_ids.update(ref["id"] for ref in fact["evidence"] if ref["type"] == "receipt")
                for field in ("toolTask", "operationRef", "toolAttempt"):
                    if isinstance(record := node.get(field), dict):
                        receipt_ids.update(record[name] for name in ("callId", "settlementCallId") if record.get(name))
            outputs = [fact["text"] for node in original["nodes"].values()
                       for fact in node.get("verifiedReceiptFacts", ()) if fact["receiptId"] in receipt_ids]
            nodes[root] = {"kind": "task", "status": "done", "text": root_node["text"][:240], "milestone": True,
                           "keyOutputs": list(dict.fromkeys(outputs)),
                           "evidence": [{"type": "archive", "id": reference}, *pointers[:8]]}
        for node_id in removed:
            del nodes[node_id]
        edges = list(kept.values())
    return {**graph, "nodes": nodes, "edges": edges}
