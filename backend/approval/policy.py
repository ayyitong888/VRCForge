"""Pure approval policy values and predicates.

This module deliberately has no Gateway import.  The approval services receive
the shared state lock and callbacks from the composition root.
"""

from __future__ import annotations

from typing import Any

from backend.common.values import normalize_risk_level
from backend.tools.contracts import AgentWriteHandler

AUTO_APPROVAL_MANUAL_WRITE_TOKENS = ("delete", "remove", "restore", "reset", "clear", "prune", "uninstall")
WRITE_PATH_KEY_MARKERS = ("path", "root", "file", "dir", "directory", "folder")
SCOPED_ALLOW_RULE_FORBIDDEN_TOKENS = ("delete", "remove", "restore", "shell", "package", "uninstall")


def write_handler_allows_future_category(
    write_handler: AgentWriteHandler, approval: dict[str, Any]
) -> bool:
    if "writeAuthorization" in approval and approval.get("requiresExplicitApproval"):
        return False
    if not write_handler.allow_future_category or not write_handler.approval_category:
        return False
    target_tool = str(approval.get("targetTool") or write_handler.name).lower()
    general_file_category = write_handler.approval_category.startswith("general-file-")
    if (
        not general_file_category
        and any(token in target_tool for token in SCOPED_ALLOW_RULE_FORBIDDEN_TOKENS)
    ):
        return False
    if normalize_risk_level(str(approval.get("riskLevel") or write_handler.risk_level)) in {"high", "critical"}:
        return False
    return True


def extract_approval_id(obj: Any) -> str:
    """Recursively search a tool result for an approval id (approval_id/approvalId)."""
    found = ""

    def _visit(node: Any) -> None:
        nonlocal found
        if found:
            return
        if isinstance(node, dict):
            for key, value in node.items():
                if found:
                    return
                if key in ("approval_id", "approvalId") and str(value or "").strip():
                    found = str(value).strip()
                    return
                _visit(value)
        elif isinstance(node, list):
            for item in node:
                if found:
                    return
                _visit(item)

    _visit(obj)
    return found
