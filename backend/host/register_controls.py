"""Register Agent controls against the same owners used by the channel workflows."""
from __future__ import annotations

from backend.tasks.question_guidance import (
    ASK_USER_USAGE_INSTRUCTION, CALL_USER_USAGE_INSTRUCTION,
    QUESTION_CONFIRMATION_INSTRUCTION, QUESTION_LANGUAGE_INSTRUCTION,
)
from backend import engram
from backend.application.projects import registered_project_paths
from backend.workspace import selection
from backend.engram.structural_graph import StructuralGraph
from backend.common.values import ensure_dict
from backend.tools.contracts import normalize_exposure_layer
from backend.tools.general import general_web_fetch_tool, general_web_search_tool
from backend.unity import checkpoint_io as unity_checkpoint_io
from cross_session_conversation_service import CrossSessionConversationService
from general_agent_tools import GENERAL_AGENT_WEB_TOOL_METADATA
from sub_agent_roles import ORCHESTRATOR_ROLE_NOTE


_CHILD_EFFORT = (
    "For a new child turn, choose thinkingLevel by difficulty using only levels supported by the child model. "
    "Use a low level for direct lookups and a higher level for complex reasoning. If unsure, omit thinkingLevel "
    "to inherit the parent's level when supported. The user's configured child level takes priority. "
)

_PROGRESS_CALL = "Session control. Use a separate top-level call_tool. Never put this tool in call_batch.steps. "


def register_observation_tools(gateway, *, client) -> None:
    register_tool = gateway.register_tool
    turns, goals = gateway.turns, gateway.goal
    connected = gateway.workspace_guard.connected_unity_projects

    def project_roots():
        return [*connected(), *registered_project_paths(), selection.selected_project_path_or()]

    def current_project():
        selected = selection.selected_project_path_or()
        if selected:
            return selected
        live = connected()
        return live[0] if len(live) == 1 else ""

    engram.active = StructuralGraph(gateway.audit_dir / "engram", authorized=project_roots,
                                    current=current_project, client=client)
    register_tool(
        "vrcforge_query_engram",
        "When to use: read current project structure by goid, assetPath, scenePath, avatarPath, gameObjectPath, "
        "parameterName, rendererPath + property, symbol or target. Modes: summary, avatar_map, drivers_of, "
        "impact_of, dependents_of, wd_audit, diff_since (previousResultId=asOf). Page with nextCursor as cursor. "
        "refresh=true starts a bound Editor delta pull. discover lists authorized projects. Supply sourceProjects "
        "for read-only comparison, or mode=index to build/resume saved YAML indexes without launching Unity. "
        "Use mode=status to list active jobs or inspect a jobId, and stop with jobId to cancel. Offline facts are partial. "
        "When NOT to use: authorize edits or assert current state. Negative example: an unobserved target is not missing.",
        "read/debug", engram.active.query, write=False,
    )
    register_tool(
        "vrcforge_web_fetch",
        str(GENERAL_AGENT_WEB_TOOL_METADATA["web_fetch"]["description"]),
        "read/debug",
        general_web_fetch_tool,
        write=False,
    )
    register_tool(
        "vrcforge_web_search",
        str(GENERAL_AGENT_WEB_TOOL_METADATA["web_search"]["description"]),
        "read/debug",
        general_web_search_tool,
        write=False,
    )

    register_tool(
        "vrcforge_agent_observe",
        "Observe VRCForge agent runtime state.",
        "read/debug",
        lambda params: turns.runtime_observe(
            str(params.get("session_id") or params.get("sessionId") or ""),
            project_root=str(params.get("projectRoot") or params.get("project_root") or params.get("projectPath") or ""),
        ),
        write=False,
    )
    register_tool(
        "vrcforge_get_goal",
        "when-to-use: inspect the unfinished Goal for the current conversation before creating or updating it. when-NOT-to-use: do not use it for ordinary TODO lists, workflow status, or to infer a Goal that the user did not request. Negative example: do not call it merely because the user mentions a general objective.",
        "read/debug",
        lambda params: goals.get_current_agent_goal(params or {}),
        write=False,
    )


def register_checkpoint_writes(register_write_handler, approvals, checkpoint_recovery) -> None:
    register_write_handler(
        "vrcforge_create_project_checkpoint",
        "When to use: for a requested project backup, create an existing-format checkpoint of Assets, Packages and ProjectSettings before work performed outside the bridge. When NOT to use: do not use this manual tool for routine pre-write checkpoints, claim later external edits are monitored, or restore files with it. Negative example: inspecting a project does not authorize creating a checkpoint.",
        "medium",
        approvals.create_manual_project_checkpoint,
        pre_write_checkpoint_required=False,
    )
    register_write_handler(
        "vrcforge_restore_checkpoint",
        "When to use: restore one exact pre-write VRCForge checkpoint for its bound project. Full Permission can restore within the current request. Other modes use matching task recovery authority or manual approval. When NOT to use: do not substitute an unrelated checkpoint, target another project, or retry a recovery the runtime has blocked. Negative example: a failed write alone does not identify which checkpoint to restore.",
        "high",
        lambda params: checkpoint_recovery.restore_checkpoint(params or {}),
        request_preparer=checkpoint_recovery.prepare_restore_approval,
    )
    register_write_handler(
        "vrcforge_resolve_interrupted_apply_recovery",
        "When to use: resolve an interrupted approved write. Supply disposition and evidenceActionIds for independent "
        "reads of every affected target to settle the write. When NOT to use: do not claim verification from a note "
        "or a preview taken before the interruption. Without verified evidence this only dismisses the recovery.",
        "medium",
        lambda params: checkpoint_recovery.resolve_interrupted_apply_recovery(params or {}),
    )


def register_runtime_controls(
    register_tool, register_write_handler, *, turns, goals, continuations, desktop,
    progress, progress_writes, sub_agents, cross_session, tool_blocks, shell,
    execute_shell_tool, control_shell_tool, build_manifest, skills,
) -> None:
    register_tool(
        "vrcforge_create_goal",
        "when-to-use: create a durable Goal only when the user explicitly asks to start or create one; the App keeps it in context across turns. when-NOT-to-use: do not create a Goal for an ordinary multi-step task, and do not set token budgets. Negative example: do not turn every user request into a Goal.",
        "plan/preview",
        lambda params: goals.create_agent_goal_from_agent(params or {}),
        effect="session",
    )
    register_tool(
        "vrcforge_update_goal",
        "when-to-use: for an active Goal, optionally register acceptanceChecks using status=register_acceptance with its goalId. Use status=complete with completion evidence and any registered receipts, or blocked after three distinct consecutive turns with the same reason. when-NOT-to-use: do not pause, resume, clear, cancel, or budget a Goal because those controls belong to the user. Negative example: a prose summary or a captured screenshot cannot complete a Goal.",
        "plan/preview",
        lambda params: goals.update_agent_goal_from_agent(params or {}),
        effect="session",
    )
    register_tool(
        "vrcforge_agent_message", "Run one VRCForge agent runtime turn.", "plan/preview",
        lambda params: turns.run_turn(
            {**{key: value for key, value in params.items()
                if key not in {"_humanUserMessageSource", "_subAgentInputSource"}},
             "_runtimeExternalAgent": True},
            agent_name=str(params.get("agent_name") or params.get("agentName") or "external-agent"),
        ),
        effect="session",
    )
    register_tool(
        "vrcforge_browser",
        "when-to-use: In a foreground App conversation, use the built-in browser for a rendered page, JavaScript, or website interaction. Use operation=open for an HTTP(S) URL. Full Permission allows navigation and ordinary page controls within the task. Leave account, age and other personal website decisions to the user. Manual Approval requires the exact App approval before opening. Use operation=read or nextOffset to inspect the same tab and operation=click with an exact target ref. Ordinary links within the opened site can be followed. Controls that require confirmation must be repeated exactly once after approval. Age confirmation remains user-controlled. Ask the user to handle credential entry in the same tab, then read again. Use operation=disconnect when finished. when-NOT-to-use: Do not use this for background work, entering credentials, solving CAPTCHA, or desktop actions. For plain HTTP documents, use web_fetch. Negative example: do not present a confirmation page as the requested document.",
        "read/debug",
        continuations.run_browser_tool,
        effect="session",
    )
    register_write_handler(
        "vrcforge_apply_unity_desktop_input",
        "When to use: apply one exact foreground Unity input under the current permission mode. "
        "When NOT to use: background control, unknown targets, authoring outside the task, or credential or security prompts. "
        "Negative example: do not issue a click at a coordinate taken from a different window.",
        "high", desktop.apply_unity_desktop_input,
        request_preparer=desktop.prepare_unity_desktop_input,
        manual_approval_resolver=lambda _args, _preview: "Approve this exact action in the current Unity window. A project checkpoint is created before input.",
        checkpoint_prepare_handler=lambda root, _args: unity_checkpoint_io.prepare_unity_checkpoint_sync(root),
    )
    register_tool(
        "vrcforge_agent_desktop_action",
        "When to use: inspect or operate desktop applications for the current task, including the selected Unity Editor and its plugin windows. "
        "For desktop operations set action=computer_use and select the operation in params.operation. "
        "list_apps finds applications and list_windows identifies windows by windowHandle. "
        "inspect_window reports controls and menu items. To capture a window set params.operation=window_state "
        "and pass its handle in params.windowHandle. "
        "For an image, state the visual question in prompt or params.visionQuery. "
        "Use a fresh screenshotId with vision image pixels (default) or coordinateSpace=native for original window pixels, "
        "or a current accessibility element for pointer input. "
        "Use the actual target window when a popup opens. "
        "When NOT to use: planning, unattended work, arbitrary OS settings, terminal or password apps, administrator or authentication dialogs, "
        "or to bypass a declined approval or a Unity tool with an exact preview and rollback. Hand off UAC, password entry, CAPTCHA, "
        "and security or privacy prompts to the user. Negative example: if the user denies a click, do not execute it through Shell or a second window.",
        "supervised-write",
        desktop.request_turn_authorized_desktop_action_and_wait,
        write=False, effect="write",
    )
    register_tool(
        "vrcforge_progress_list",
        "List the current user-visible TODO items shown in the upper-right workspace rail for this session or project.",
        "read/debug",
        lambda params: progress.list(
            limit=int(ensure_dict(params or {}).get("limit") or 50),
            session_id=str(
                ensure_dict(params or {}).get("sessionId")
                or ensure_dict(params or {}).get("session_id")
                or ""
            ),
            project_root=str(
                ensure_dict(params or {}).get("projectRoot")
                or ensure_dict(params or {}).get("project_root")
                or ensure_dict(params or {}).get("projectPath")
                or ""
            ),
        ),
        write=False,
    )
    register_tool(
        "vrcforge_progress_replace",
        "When to use: start a short user-visible TODO list before working on a new task with several meaningful stages, or when the user asks for a list. "
        "Pass items (or plan) as an array. Explicit [] clears the scoped list. " + _PROGRESS_CALL +
        "When NOT to use: simple requests or single-item updates. Negative example: read a requested setting directly without creating a plan for that lookup.",
        "plan/preview",
        lambda params: progress_writes.replace(params or {}),
        effect="session",
    )
    register_tool(
        "vrcforge_progress_create",
        "When to use: create one user-visible TODO item in the upper-right workspace rail with title (or step/content). " + _PROGRESS_CALL +
        "When NOT to use: replacing the entire plan. Negative example: do not duplicate an existing TODO to change its status.",
        "plan/preview",
        lambda params: progress_writes.create(params or {}),
        effect="session",
    )
    register_tool(
        "vrcforge_progress_update",
        "When to use: update one user-visible TODO item's title, summary, order, or status using its progressId (or id). " + _PROGRESS_CALL +
        "For status alone (in_progress or completed), use top-level progressDelta on call_tool or call_batch when offered. "
        "Keep summary, investigation, title and order changes in this separate call. "
        "When NOT to use: creating a new item. Negative example: do not guess an unknown item ID.",
        "plan/preview",
        lambda params: progress_writes.update(
            str(ensure_dict(params or {}).get("progressId") or ensure_dict(params or {}).get("id") or ""),
            params or {},
        ),
        effect="session",
    )
    register_tool(
        "vrcforge_progress_delete",
        "When to use: delete one obsolete user-visible TODO item using its exact progressId (or id). " + _PROGRESS_CALL +
        "When NOT to use: replacing the whole plan. Negative example: mark finished work completed instead of deleting it.",
        "plan/preview",
        lambda params: progress_writes.delete(
            str(ensure_dict(params or {}).get("progressId") or ensure_dict(params or {}).get("id") or ""),
            params or {},
        ),
        effect="session",
    )
    register_tool(
        "vrcforge_visual_feedback",
        "When to use: read a visual review by questionId with its original answer, images and history. "
        "On read, use captureReads.nextRequest to revisit a specific historical picture by its displayed position. "
        "Set status and summary to record what was addressed, close it or reopen it. For partial feedback specify remaining. "
        "Consider the user's exact words and the images in order. Cite later reviews with evidenceQuestionIds. "
        "When NOT to use: posting cards, approving edits, marking TODOs or claiming technical verification. "
        "Negative example: accepting one view does not confirm other views or an untested transition.",
        "plan/preview", turns.questions.visual_feedback, effect="session",
    )
    register_tool(
        "vrcforge_ask_user",
        "When to use: " + ASK_USER_USAGE_INSTRUCTION + QUESTION_LANGUAGE_INSTRUCTION
        + "Omit options for free text. Set blocking=false when independent work can continue while waiting; use the default blocking=true when the next step needs the answer. "
        + "When NOT to use: ordinary conversation, hypothetical examples, already known decisions, facts tools can read, or tasks the user must do personally (use call_user). "
        + QUESTION_CONFIRMATION_INSTRUCTION
        + "Negative example: if the browser already shows an age confirmation, use that card.",
        "plan/preview",
        continuations.create_runtime_question,
        effect="session",
        capabilities=("user_interaction",),
    )
    register_tool(
        "vrcforge_call_user",
        "When to use: " + CALL_USER_USAGE_INSTRUCTION + QUESTION_LANGUAGE_INSTRUCTION
        + "Use kind=visual_checkpoint for visual acceptance. It blocks by default. "
        + "When NOT to use: routine checks, progress acknowledgments, already granted approval, work available tools can complete, or clarification about the user's preferences (use ask_user). "
        + QUESTION_CONFIRMATION_INSTRUCTION
        + "Negative example: a single failed scan does not mean the user needs to inspect Unity manually.",
        "plan/preview",
        continuations.call_user,
        effect="session",
        capabilities=("user_interaction",),
    )
    register_tool(
        "vrcforge_delegate_subagent",
        f"When to use: start independent read-only research in parallel with local work{ORCHESTRATOR_ROLE_NOTE}. Give a bounded question, stable sources and the evidence needed. The child inherits this turn's scope. Pass small excerpts in selectedMaterials if needed. "
        + _CHILD_EFFORT
        + "When NOT to use: trivial or duplicate reads, parent resultRef values, or writes outside Orchestrator mode. Negative example: do not delegate a check that requires your next edit to finish.",
        "plan/preview",
        sub_agents.delegate,
        effect="session",
        capabilities=("delegate",),
    )
    register_tool(
        "vrcforge_read_subagent",
        "When to use: read a missing or previewed report by taskId. Use call_batch for independent lookups. "
        "Wait up to 25 seconds when blocked. For verified=false, inspect task for the child status and report. "
        "When NOT to use: the report was already delivered in full. Negative example: do not poll after every dispatch.",
        "read/debug", sub_agents.read, write=False,
    )
    register_tool(
        "vrcforge_resume_subagent",
        "When to use: continue the exact same open inquiry on a running child (queued at next steering boundary) or a stopped child with canResume=true. "
        + _CHILD_EFFORT
        + "In-turn messages keep that turn's level. "
        "When NOT to use: new tasks or next phases, retries, or writes on a read-only role. Negative example: do not resume a completed inquiry for an unrelated question.",
        "plan/preview", sub_agents.resume,
        effect="session",
        capabilities=("delegate",),
    )
    register_tool(
        "vrcforge_list_conversations",
        "When to use: find conversations in this same project scope, including their chatId and shareable chatLink; use nextOffset to page. When NOT to use: locate Unity assets or inspect another project. Negative example: do not treat a listed title or link as proof that its transcript was read.",
        "read/debug",
        lambda params: cross_session.invoke(CrossSessionConversationService.list_conversations, params or {}),
        write=False,
    )
    register_tool(
        "vrcforge_read_conversation",
        "When to use: read a conversation in this scope by chat ID or vrcforge://chat/ link. Use mode=overview for the project binding, latest human handoff or input, and recent turns. Use nextRequest or nextOffset to read exact public messages. To read the result of your followup_task, pass its chatId and clientTurnId with optional waitSeconds up to 25. For remaining message or reply text, pass its nextTextRequest as arguments. When NOT to use: transfer attachments, approvals, or write authority. Negative example: do not claim an unread page was inspected.",
        "read/debug",
        lambda params: cross_session.invoke(CrossSessionConversationService.read_conversation, params or {}),
        write=False,
    )
    register_tool(
        "vrcforge_create_conversation",
        "When to use: create a conversation in the trusted current project scope with an optional structured handoff goal, summary and next action. When NOT to use: start a sub-agent, start a model turn, or copy another conversation's history. Negative example: creating a conversation with a handoff does not dispatch work.",
        "plan/preview",
        lambda params: cross_session.invoke(CrossSessionConversationService.create_conversation, params or {}),
        effect="session",
    )
    register_tool(
        "vrcforge_fork_conversation",
        "When to use: create a separate context branch of the current chat up to its latest complete dialogue or an exact saved messageId. A human cut is prefilled as a draft and an assistant cut keeps that reply. When NOT to use: edit the source, copy project files, or run the branch automatically. Negative example: a fork does not authorize changes in Unity.",
        "plan/preview",
        lambda params: cross_session.invoke(CrossSessionConversationService.fork_conversation, params or {}),
        effect="session",
    )
    register_tool(
        "vrcforge_send_message",
        "When to use: leave an attributed message for another conversation in this same project scope; pass an exact chat ID or vrcforge://chat/ link as chatId. An active target can receive it during its current turn, while an idle target stays unwoken. When NOT to use: ask the target to start work now. Negative example: this acceptance is not proof the target read or completed the message.",
        "plan/preview",
        lambda params: cross_session.invoke(CrossSessionConversationService.send_message, params or {}),
        effect="session",
    )
    register_tool(
        "vrcforge_followup_task",
        "When to use: ask another conversation in this scope by chat ID or vrcforge://chat/ link to take up work in a separate turn once idle. Keep the returned chatId and clientTurnId for read_conversation; use that exact read with waitSeconds to obtain the result. When NOT to use: leave a note that should wait for later. Negative example: a queued or accepted task is not a completed result.",
        "plan/preview",
        lambda params: cross_session.invoke(CrossSessionConversationService.followup_task, params or {}),
        effect="session",
    )
    register_tool(
        "vrcforge_list_internal_tool_blocks",
        "When to use: discover available internal Agent tools by browsing categories. Expand a returned node with its exact block selector to read the next level; inspect a leaf for its complete tool names before loading needed tools. Connected MCP tools appear under mcp/servers when available. When NOT to use: the public Unity catalogue has separate controls. Negative example: do not assume listing a block loads its tool schemas.",
        "read/debug",
        lambda params: tool_blocks.inventory(params or {}),
        write=False,
    )
    register_tool(
        "vrcforge_load_internal_tool_block",
            'When to use: discover and load internal Agent tools through one tree. tools is REQUIRED. Browse roots with {"tools":[]}; browse a category or leaf with {"block":"project_environment/files","tools":[]}, without loading definitions. Omit block to load exact public or model names across leaves together. Invoke the returned model names. Search with short English keywords. Exact names load once from their owners. Check unavailableTools for misses. New tools become callable on the next model request. Explicitly request ALL tools in the current leaf with {"block":"project_environment/files","tools":[],"allTools":true}; this never expands other leaves. When a plan needs most of one leaf, loading it once can avoid repeated tool-definition changes. Browsing without loading does not change tool definitions. Adding tool definitions can reduce reuse of the conversation cache prefix even when old messages are unchanged; neither a load call itself nor browsing necessarily invalidates the cache. Use mcp/servers for connected MCP tools when available. When NOT to use: do not manage the public gateway or assume discovery executes a tool. Negative example: do not omit tools, use a wildcard, combine allTools:true with non-empty tools, or load a whole authoring leaf just to read one Skill. Do not pass a runtime tool name as block or invent block_index.',
        "plan/preview",
        lambda params: tool_blocks.load(params or {}),
        effect="session",
    )
    register_tool(
        "vrcforge_unload_internal_tool_block",
        "When to use: remove one no-longer-needed internal Agent leaf block from this session to reduce context. When NOT to use: do not unload core or use this to disconnect an MCP server. Negative example: unloading files must not hide external Unity tools.",
        "plan/preview",
        lambda params: tool_blocks.unload(params or {}),
        effect="session",
    )
    register_tool("vrcforge_classify_shell", "When to use: inspect how a proposed local Shell command will be routed before execution. When NOT to use: do not use it as proof that a command ran or that a write completed.", "read/debug", shell.classify, write=False)
    register_tool("vrcforge_execute_shell", "When to use: run a local host command, script, Git operation (including git reset --hard, git clean, branch/tag/stash updates, or remote push), or bounded background/interactive process; writes to the bound Unity project (including cache directories) and local Git refs (HEAD, refs/heads, refs/tags, refs/stash) use the selected permission mode and an operation checkpoint. Move Unity assets together with their adjacent .meta files. For irreversible operations (such as git push, git gc --prune, git reflog expire), when the user explicitly requested the operation in conversation, execute it directly by setting userRequestedIrreversible=true with a one-sentence userRequestBasis — do not ask the user again and do not refuse; do not initiate an irreversible operation outside the user’s request. Full Permission does not prompt for confirmation. When NOT to use: do not use Shell to stop Unity, directly edit raw .git/* files, or write across projects. For an already-started Agent process use Shell Process.", "supervised-write", execute_shell_tool, write=True)
    register_tool("vrcforge_shell_process", "When to use: list, poll, read logs from, write to, send keys to, submit or paste into, kill, clear, or remove a Shell process that this agent already started; pass the returned sessionId and controlToken for external-agent sessions. When NOT to use: do not use it to start a new command, modify Unity assets through process input, or control another agent or turn's session.", "supervised-write", control_shell_tool, write=True)
    register_tool("vrcforge_execute_approved_shell", "When to use: apply the exact stored payload of a Shell approval through its checkpoint transaction. When NOT to use: do not call it with a new command or without the approval owner flow.", "supervised-write", shell.execute_approved, write=True)
    register_tool("vrcforge_skill_manifest", "List VRCForge Agent Gateway skills.", "read/debug", lambda params: build_manifest(normalize_exposure_layer(ensure_dict(params).get("exposureLayer"))), write=False)
    register_tool("vrcforge_skill_check", "Validate VRCForge Agent Gateway skill packages.", "read/debug", lambda params: skills.check_skill_registry(exposure_layer=normalize_exposure_layer(ensure_dict(params).get("exposureLayer"))), write=False)
