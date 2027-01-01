"""Prepare the registered writers under one authorization, without child approvals."""
from copy import deepcopy

from backend.agent.turn_identity import preview_input_version
from backend.approval.transaction_steps import authorize_steps, check_current_group
from backend.approval.write_preparation import (
    _prepare_write_arguments, _write_policy, _write_preparation, _write_rejection,
)
from backend.common.paths import matches_saved_path
from backend.unity.batch_scope import build_scope, check_shared_versions
from backend.unity.transaction_contract import NAME


def _preview_content(preview):
    """Compare the complete envelope, treating one Core plan as a one-item sequence."""
    if isinstance(preview.get("plan"), dict) and "plans" not in preview:
        preview = dict(preview)
        preview["plans"] = [preview.pop("plan")]
    return preview


def _check_preview(row, member, task, effects=None):
    witness = row.get("planWitness")
    if not witness:
        return
    original = dict(witness["arguments"])
    root = task["projectRoot"]
    request = dict(member["request"])
    if (not matches_saved_path(original.pop("projectPath", root), root)
            or not matches_saved_path(request.pop("projectPath", None), root)):
        raise _write_rejection(row["tool"], f"{row['id']}.planRef: project changed. Preview again.", 409)
    preview = witness["preview"]
    if isinstance(preview.get("preview"), dict):
        preview = preview["preview"]
    before = {"preview": _preview_content(preview)}
    after = {"preview": _preview_content(member["preview"])}
    if effects:
        before, after = effects(before), effects(after)
    if (witness["sessionId"] != task["sessionId"] or not matches_saved_path(witness["projectRoot"], root)
            or witness["inputVersion"] != preview_input_version(task.get("clientTurnId"), task.get("turnId"))
            or witness["writerRuntime"] != row["tool"] or original != request
            or before != after):
        raise _write_rejection(row["tool"], f"{row['id']}.planRef: request, object or preview changed. Preview again.", 409)


def freeze_member(handler, member, freeze):
    if member.get("deferred"):
        if not handler.batch_rebind:
            raise ValueError("This dependency cannot be staged. Preview it in a separate group.")
        return
    plan = freeze(handler.approved_execution_plan_builder(deepcopy(member["arguments"])))
    if len(plan["calls"]) != 1:
        raise ValueError("A multi-operation workflow requires its own recovery boundary. Submit it separately.")
    member["executionPlan"] = plan


def rebind_member(member, handler, receipts, preceding, scope):
    current = handler.batch_rebind(deepcopy(member), handler, _prepare_write_arguments, receipts, preceding)
    if member.get("sharedAssets"):
        check_shared_versions(member, receipts, scope)
    return current


def _members(arguments, steps, task, freeze):
    members, policies = [], []
    for source, request, (handler, _, _) in zip(task["_batchWrites"], arguments["members"], steps, strict=True):
        key = request["id"]
        args = request["arguments"]
        with _write_preparation(handler.name, "batch_member", f"{key}: cannot prepare this group", 409):
            member = handler.batch_member(handler, deepcopy(args), _prepare_write_arguments, members)
            member.update(id=key, tool=handler.name, request=args)
            assets = (set(member["reads"]) | set(member["writes"])) - {member.get("scene")}
            sources = {path: prior["id"] for prior in members for path in prior["writes"] if path in assets}
            if sources:
                member.update(deferred=True, sharedAssets=sources)
            member["dependsOn"] = list(dict.fromkeys([*source.get("dependsOn", ()), *member.get("dependsOn", ()),
                                                       *sources.values()]))
            if (not member.get("preview") or member["preview"].get("ok") is False
                    or not (member.get("scene") or member.get("writes"))):
                raise ValueError("The member has no verified preview or bounded effects. Submit separately.")
            _check_preview(source, member, task, handler.batch_effects)
            freeze_member(handler, member, freeze)
            policies.append((handler, member["arguments"], _write_policy(handler, member["arguments"], member["preview"])))
            members.append(member)
    return members, policies


def prepare(arguments, steps, task, freeze):
    members, policies = _members(arguments, steps, task, freeze)
    with _write_preparation(NAME, "batch_scope", "Cannot establish a common recovery boundary", 409):
        scope = build_scope(arguments["projectPath"], members)
    plan = {"scope": scope, "members": members}
    return {**arguments, "_authoring": plan}, {"ok": True, "preview": True, "scope": scope}, policies


def check_live(ports, approval):
    task = approval["taskContext"]
    config = ports.ensure_config()
    source = task.get("_nativeConversation") or task.get("_nativeConversationRef")
    if source and not (ports.owns_native_turn and ports.owns_native_turn(
            task["sessionId"], source["binding"], source.get("turnId") or task["turnId"])):
        raise _write_rejection(NAME, "The user input or project was replaced. Preview the remaining work again.", 409)
    if approval.get("permissionMode") and approval["permissionMode"] != config.execution_mode:
        raise _write_rejection(NAME, "The permission mode changed. Reassess the pending group.", 409)
    external = approval.get("approvalChannel") == "external_mcp"
    if (not external and ports.runtime_cancel_requested and ports.runtime_cancel_requested(
            session_id=task["sessionId"], turn_id=task.get("turnId") or "",
            client_turn_id=task.get("clientTurnId") or "")):
        raise _write_rejection(NAME, "The group was stopped. Its pending steps are invalid.", 409)
    if task.get("clientTurnId") and ports.runtime_steer_pending(
            session_id=task["sessionId"], client_turn_id=task["clientTurnId"]):
        raise _write_rejection(NAME, "New user input invalidated the pending group. Reassess it.", 409)
    steps = authorize_steps(ports, approval["arguments"], config, context=task, external=external)
    check_current_group(approval, steps)
    return steps


def revalidate(ports, approval, freeze):
    """Under the project write lane, outside the approval state lock, before protection."""
    steps = check_live(ports, approval)
    arguments = approval["arguments"]
    actual, _ = _members(arguments, steps, approval["taskContext"], freeze)
    for (handler, _, _), before, after in zip(steps, arguments["_authoring"]["members"], actual, strict=True):
        if handler.batch_effects:
            before, after = handler.batch_effects(before), handler.batch_effects(after)
        if before != after:
            raise _write_rejection(NAME, "The target identity, versions, effects or preview drifted. Preview again.", 409)
