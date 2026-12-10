"""Resolve the runtime workspace scope from authenticated turn inputs."""
from __future__ import annotations

import os
from pathlib import Path
from general_agent_tools import extract_explicit_local_roots, host_scope_roots


def workspace_roots(
    *, sessions, approvals, config, project_root, input_source, is_child, params, child_read_roots,
    user_source, authenticated_answer, owned_answer, continuation_source, continuation_context, session_id,
):
    # Current workspace/cwd remain eligible for their existing operations.
    # Explicit paths granted by human input are carried separately as reads.
    root_candidates = [project_root]
    if input_source.is_human and not is_child:
        root_candidates.extend((
            str(params.get("workspace_root") or params.get("workspaceRoot") or "").strip(),
            str(params.get("cwd") or "").strip(),
        ))
    workspace_roots: dict[str, str] = {}
    for candidate in root_candidates:
        if candidate:
            try:
                resolved = str(Path(candidate).expanduser().resolve(strict=True))
            except (OSError, RuntimeError, ValueError):
                continue
            workspace_roots.setdefault(os.path.normcase(resolved), resolved)
    general_write_roots = tuple(workspace_roots.values())
    if is_child:
        # These roots came from the parent authority, not from worker task
        # text. Keep their exact paths so a stale junction cannot redirect a grant.
        general_allowed_roots = child_read_roots if child_read_roots is not None else general_write_roots
    else:
        if input_source.is_human:
            explicit_roots = extract_explicit_local_roots(user_source.get("message"))
        elif owned_answer:
            explicit_roots = extract_explicit_local_roots(authenticated_answer.get("answer"))
        else:
            explicit_roots = []
        if explicit_roots:
            authorized_roots = sessions.grant_general_read_roots(session_id, explicit_roots)
        elif (input_source.is_human or owned_answer
              or continuation_source and continuation_context.get("sessionId") == session_id):
            authorized_roots = sessions.general_read_roots(session_id)
        else:
            authorized_roots = ()
        for root in authorized_roots:
            workspace_roots.setdefault(os.path.normcase(root), root)
        general_allowed_roots = tuple(workspace_roots.values())
    full_permission = not is_child and approvals.permission_audit_context(config.ensure_config())["fullPermission"]
    if full_permission:
        # Existing Full Access mode is evaluated only for the current
        # parent. The delegated worker inherits its read scope, not its mode.
        general_write_roots = general_allowed_roots = tuple(host_scope_roots())
    return general_write_roots, general_allowed_roots, full_permission
