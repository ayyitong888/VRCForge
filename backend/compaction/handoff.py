from __future__ import annotations

from backend.common.values import ensure_dict


def runtime_compaction_audit_view(value: dict[str, object] | None) -> dict[str, object]:
    source = ensure_dict(value)
    return {
        key: source.get(key)
        for key in (
            "schema",
            "target",
            "applied",
            "trigger",
            "phase",
            "beforeTokens",
            "afterTokens",
            "contextLimit",
            "workBudgetTokens",
            "triggerTokens",
            "hardLimitTokens",
            "targetAfterTokens",
            "pressure",
            "entryCount",
            "retainedEntryCount",
            "summaryDigest",
            "fidelity",
            "attempts",
            "latencyMs",
            "retainedSummaryCharacters",
            "retainedGraphCharacters",
            "retainedGraphOverflowCharacters",
            "failureClass",
            "suppressionReason",
            "blocked",
        )
        if source.get(key) not in (None, "")
    }


def runtime_compaction_cancelled_view(value: dict[str, object] | None) -> dict[str, object]:
    source = ensure_dict(value)
    return {
        **{key: item for key, item in source.items() if key not in {"summary", "suppressionReason", "pressure"}},
        "applied": False,
        "failureClass": "cancelled",
        "blocked": False,
    }
