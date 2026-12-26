"""Approval-bound World SDK operations. No filesystem writer or general command dispatch."""
from __future__ import annotations

import difflib
import time
from uuid import uuid4

from backend.common.values import extract_tool_result_payload
from backend.tools.contracts import AgentGatewayError
from backend.unity import asset_previews, checkpoint_io, editor
from backend.unity.footprint import validate_asset_footprint
from backend.unity.udon_contract import CORE, PREVIEWS, READS, SCHEMAS, WRITES
from backend.workspace.connection import build_agent_connection_request
from unity_mcp_core_client import UnityMcpCoreError, _RUNTIME_CORE_DISPATCH
from vrchat_blendshape_agent import UnityMcpError, invoke_unity_mcp


def description(name):
    purpose = (READS | WRITES)[name]
    approval = " Submit through approval." if name in WRITES else ""
    return (f"when-to-use: {purpose}{approval} when-NOT-to-use: never run editor code or infer "
            "runtime success from import. Negative example: do not retry a disconnected write to poll compilation.")


def invoke(name, params, args):
    settings = editor.load_dashboard_settings(build_agent_connection_request(params))
    result = invoke_unity_mcp(settings, CORE[name], args, preserve_tool_error=True)
    payload = extract_tool_result_payload(result)
    if not isinstance(payload, dict):
        return {"ok": False, "error": str(payload), "commitState": "unknown"}
    if result.exit_code:
        return {**payload, "ok": False, "error": payload.get("error") or str(payload.get("message") or getattr(result, "stderr", "Core failed"))}
    return payload


def _compilation_feedback(result):
    # The Agent envelope projects diagnostics, not arbitrary top-level fields.
    diagnostic = result.get("diagnostics") or result
    if diagnostic.get("scriptGuid"):
        result["scriptGuid"] = diagnostic["scriptGuid"]
    result["diagnostics"] = {
        "scriptGuid": result.get("scriptGuid"), "compilation": result["compilation"],
        **{key: diagnostic[key] for key in ("scriptPath", "compiler", "csharp", "lastSdkDiagnostics") if diagnostic.get(key)},
    }
    if result["compilation"] == "error":
        first = next((entry for key in ("csharp", "lastSdkDiagnostics") for entry in diagnostic.get(key) or []
                      if str(entry.get("severity", "error")).lower() == "error"), None)
        result["summary"] = "没编译过。"
        if first:
            message = first["message"]
            # Unity already prefixes C# errors with the file and line. SDK messages omit them.
            if first.get("file") and not message.startswith(first["file"]):
                message = f"{first['file']}:{first['line']} {message}"
            result["summary"] = f"没编译过，{message}"


def read(name, params):
    result = invoke(name, params, {k: params[k] for k in ("scriptPath", "behaviourId", "operationId") if k in params})
    if name == "vrcforge_get_udonsharp_diagnostics" and result.get("compilation") in {"completed", "error"}:
        _compilation_feedback(result)
    return result


def preview(name, params):
    return prepare(name, params, None)[1]


def prepare(name, params, _preview):
    args = {k: params[k] for k in SCHEMAS[name]["properties"] if k != "projectPath" and k in params}
    args["operationId"] = uuid4().hex
    card = asset_previews._invoke_authoritative_unity_preview(params, CORE[name], {**args, "preview": True})
    if not isinstance(card, dict) or card.get("ok") is not True or not card.get("scope"):
        raise AgentGatewayError(f"UdonSharp preview failed: {card}", status_code=409)
    if "source" in args:
        before = card.pop("beforeSource", "")
        card["diff"] = "".join(difflib.unified_diff(
            before.splitlines(True), args["source"].splitlines(True), "before", args["scriptPath"]))
    scope = dict(card["scope"])
    if name == "vrcforge_set_udonsharp_variable":
        scope["before"] = card["before"]
    return {**params, "_udon": {**args, "scope": scope, "preview": False}}, card


def plan(name, params):
    return [(CORE[name], params["_udon"])]


def runtime_core_stop_requested() -> bool:
    """Check admission for another optional poll without admitting a new write."""
    admit = _RUNTIME_CORE_DISPATCH.get()
    return admit is not None and not admit(write=False, settlement_read=False)


def _pending(args, result, reason):
    # SDK work belongs to Unity once dispatched. Stop ends only our observation.
    if "compilation" in result:
        result["compilation"] = "pending"
    return {**result, "schema": "vrcforge.udonsharp.v1", "status": "pending",
            "operationId": args["operationId"], "jobId": args["operationId"],
            "verified": False, "waitEnded": reason,
            "mutationApplied": True if result.get("changed") else None,
            "writeOccurred": True if result.get("changed") else None,
            "retryable": False,
            "nextAction": {"tool": "vrcforge_get_udonsharp_diagnostics",
                           "arguments": {"scriptPath": args["scriptPath"], "operationId": args["operationId"]}}}


def execute(name, params):
    args = plan(name, params)[0][1]
    result = invoke(name, params, args)
    if result.get("ok") is not True:
        if result.get("mutationStarted") is False:
            result["checkpointRecoveryRequired"] = False
        return result
    if name == "vrcforge_write_udonsharp_source" and result.get("changed") is True:
        # Core has already read back the published file. Compilation is independent.
        result.update(committed=True, writeOccurred=True, mutationApplied=True)
        # The Core receipt describes the state at dispatch, before the observation below.
        for key in ("status", "jobId", "nextAction", "verified"):
            result.pop(key, None)
    if result.pop("settling", False):
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if runtime_core_stop_requested():
                return _pending(args, result, "stopped")
            try:
                diagnostic = invoke("vrcforge_get_udonsharp_diagnostics", params,
                                    {"operationId": args["operationId"], "scriptPath": args["scriptPath"]})
            except (UnityMcpError, UnityMcpCoreError) as exc:
                if runtime_core_stop_requested():
                    return _pending(args, result, "stopped")
                if name != "vrcforge_write_udonsharp_source":
                    return _pending(args, result, str(exc))
                # A C# domain reload briefly removes the Core descriptor. Only retry the read.
                time.sleep(0.25)
                continue
            if diagnostic.get("ok") is not True:
                return _pending(args, result, diagnostic.get("error") or "disconnected")
            result["diagnostics"] = diagnostic
            if diagnostic.get("settlement"):
                break
            time.sleep(0.25)
        else:
            return _pending(args, result, "timeout")
        if diagnostic.get("settlement") != "done":
            if name == "vrcforge_write_udonsharp_source" and diagnostic.get("state") not in {"completed", "error"}:
                return _pending(args, result, diagnostic.get("settlement") or "timeout")
            return {**result, "ok": False, "error": diagnostic.get("settlement") or "SDK import not confirmed."}
        if name == "vrcforge_ensure_udonsharp_program":
            inspected = read("vrcforge_inspect_udonsharp", {**params, "scriptPath": args["scriptPath"]})
            matches = [item for item in inspected.get("programs", []) if item.get("guid") == args["operationId"]]
            if len(matches) != 1:
                return {**result, "ok": False, "verified": False, "error": "SDK target readback failed."}
            result["program"] = matches[0]
        if name == "vrcforge_compile_udonsharp":
            result.update(compilation=diagnostic["state"], changed=diagnostic["state"] == "completed")
        elif name == "vrcforge_write_udonsharp_source":
            result["compilation"] = diagnostic["state"]
            result["compiler"] = diagnostic.get("compiler")
    if name in {"vrcforge_write_udonsharp_source", "vrcforge_compile_udonsharp"}:
        if result.get("compilation") not in {"completed", "error"}:
            return _pending(args, result, "compilation")
        _compilation_feedback(result)
    changed = result.get("changed")
    verified = result.get("executed") is True and isinstance(changed, bool)
    return {**result, "schema": "vrcforge.udonsharp.v1", "verified": verified, "readbackVerified": verified,
            "mutationApplied": changed, "committed": changed, "writeOccurred": changed,
            "readback": {key: value for key, value in result.items() if key not in {"scope", "programs"}}}


def checkpoint(root, params):
    scope = params["_udon"]["scope"]
    footprint = {"schema": "vrcforge.asset_checkpoint_footprint.v1",
                 "archiveFiles": scope["existing"], "archiveAbsentFiles": scope["absent"],
                 "archiveAbsentDirectories": scope["directories"]}
    validate_asset_footprint(root, {**footprint, "assetFootprint": footprint}, preparing=True)
    result = checkpoint_io.prepare_unity_checkpoint_sync(
        root, checkpoint_files=scope["existing"] + scope["absent"])
    if result.get("ok") is True:
        result.update(assetFootprint=footprint, archiveScopeReason="udonsharp_exact_files")
    return result
