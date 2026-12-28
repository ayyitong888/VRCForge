"""Report missing technical readback without manufacturing successful actions."""

from collections.abc import Mapping

from backend.agent import completion_feedback, import_receipts


def unconfirmed_actions(actions, restored):
    stopped = {a["killSessionId"] for a in actions if a.get("killSessionId") and a["status"] == "pending"}
    reported = {}
    for action in actions:
        key, status = action["actionId"], action["status"]
        outcome = action["outcome"]
        route = outcome.get("nextAction")
        if status == "partial" and action["tool"] == import_receipts.IMPORT:
            # A completed import whose inventory could not be read is distinct
            # from a failed workflow with outstanding work.
            facts = outcome.get("importProgress") or {}
            if (facts.get("jobId") and not facts.get("readbackActionId")
                    and (facts.get("failedPaths") or outcome.get("why") == "unitypackage_completed_readback_failed")):
                reported[key] = "import"
        elif status == "pending" and action.get("killSessionId"):
            reported[key] = "stop"
        elif status == "running" and action["kind"] == "shell" and isinstance(route, Mapping):
            args = route.get("arguments") or {}
            if (route.get("tool") == "vrcforge_shell_process" and args.get("action") == "poll"
                    and (args.get("sessionId") in stopped
                         or key in restored and action.get("runtimeStatus") == "polling")):
                reported[key] = "exit"
        elif (status in {"pending", "unknown"}
              and not outcome.get("checkpointRecoveryRequired")
              and (action["kind"] == "write" and outcome.get("persistenceState") == "handler_reported"
                   or outcome.get("persistenceState") == "unknown" and outcome.get("safeToRetry") is False)):
            if action["tool"] == "vrcforge_shell_process":
                reported[key] = "control"
            else:
                reported[key] = "shell" if action["kind"] == "shell" else "write"
    return reported


def attach_report(plan, reported):
    """Keep the observed action states, excluding them from success evidence."""
    if not reported:
        return
    plan["task"]["unconfirmedActions"] = reported
    for field in ("completionClaim", "completion_claim"):
        claim = plan.get(field)
        if not isinstance(claim, Mapping):
            continue
        for key in ("evidenceActionIds", "evidence_action_ids"):
            if isinstance(claim.get(key), list):
                ids = [v for v in claim[key] if isinstance(v, str) and v not in reported]
                plan[field] = {**plan[field], key: ids}


def notice(reported, actions):
    """Keep the warning compact. Individual diagnostics belong to the tool timeline."""
    facts = [f"有 {len(reported)} 项操作未确认，未计入已验证结果。重试前请先核对实际状态。"]
    for action in actions:
        if action["actionId"] not in reported:
            continue
        outcome = action["outcome"]
        if type(outcome.get("exitCode")) is int:
            issue = {"tool": action["tool"], "exitCode": outcome["exitCode"],
                     "summary": outcome.get("why") or outcome.get("summary")}
            facts.append(completion_feedback.issue_description({"issues": [issue]}))
    return " ".join(facts)
