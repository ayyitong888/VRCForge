"""Project accepted Goal checks into parent calls and their batch steps."""

from backend.compaction.batch_history import history_key


def acceptance_handoff(goal):
    receipts = goal["acceptanceReceipts"]
    selectors = goal.get("acceptanceReceiptSteps") or {}
    pages = goal.get("acceptancePages") or {}
    parents = []
    steps = {}
    for key, parent in receipts.items():
        # Only the completed query supplied this check. Other scans may still be partial.
        chain = next((row for row in pages.get(key, ()) if row["driverScanComplete"]), {})
        refs = chain.get("receiptSteps", ())
        if refs:
            parents.extend(chain["receiptIds"])
        else:
            parents.append(parent)
            if key in selectors:
                refs = ({"receiptId": parent, **selectors[key]},)
        for ref in refs:
            steps[history_key(ref["receiptId"], ref.get("stepId"), ref.get("stepIds"))] = ref

    record = {
        "goalId": goal["goalId"], "messageId": goal["sourceMessageId"],
        "receiptId": next(reversed(receipts.values())), "receiptIds": list(dict.fromkeys(parents)),
    }
    if steps:
        record["receiptSteps"] = list(steps.values())
    subjective = [receipts[str(index)] for index, check in enumerate(goal["acceptanceChecks"])
                  if check.get("kind") == "subjective"]
    if subjective:
        record["subjectiveReceiptIds"] = subjective
    return record
