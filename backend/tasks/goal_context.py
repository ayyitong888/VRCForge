"""Project unresolved registered checks from the owning Goal journal."""
import json

from credential_redaction import redact_credential_text


def outstanding_goal_checks(goals, session_id, project_root, chat_id, normalize_path):
    if not session_id:
        return {}
    project = normalize_path(project_root) if project_root else ""
    items = []
    for goal in goals:
        owner = goal.get("projectRoot") or ""
        if (goal.get("status") != "active" or goal.get("sessionId") != session_id
                or (chat_id and goal.get("chatId") != chat_id)
                or (normalize_path(owner) if owner else "") != project):
            continue
        receipts = goal.get("acceptanceReceipts") or {}
        for index, check in enumerate(goal.get("acceptanceChecks") or []):
            if receipts.get(str(index)):
                continue
            if len(items) == 2:
                return {"items": items, "hasMore": True}
            item = {"goalId": goal["goalId"], "checkIndex": index, "kind": check["kind"],
                    "tool": redact_credential_text(check["tool"])}
            for field, name in (("arguments", "arguments"), ("result", "expectedResult")):
                selector = check[field]
                encoded = json.dumps(selector, ensure_ascii=False, separators=(",", ":"))
                if len(encoded) > 480:
                    item[name + "Omitted"] = "length_limit"
                elif redact_credential_text(encoded) != encoded:
                    item[name + "Omitted"] = "credential"
                else:
                    item[name] = selector
            if len(json.dumps([*items, item], ensure_ascii=False)) > 1400:
                return {"items": items, "hasMore": True}
            items.append(item)
    return {"items": items} if items else {}
