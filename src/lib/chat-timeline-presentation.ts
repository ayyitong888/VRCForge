import { subAgentReportedModel } from "./subagent-state";
import { correctedActionId, terminalIssueText, type RuntimePresentationTranslator } from "./chat-terminal-issues";
import type { SubAgentTask } from "./api/sub-agents";
import type { AgentApproval, AgentRuntimeResponse, RuntimeBusinessStatus, RuntimeProviderDetail, RuntimeToolPagination } from "./api/types";
import type { ChatTimelineEvent, ConversationItem } from "./chat-types";
import { normalizeAgentRuntimeTimelineEvent, timelineCallFields, normalizeRuntimeToolPagination, normalizeSubAgentTimelineMetadata, normalizeTimelineAuthorRole, normalizeTimelineCaptures, timelineWebSearchFields } from "./chat-streaming";

export type TimelineBatchKind = "command" | "tool" | "file_edit" | "subagent" | "process";

export type TimelineInvocation = {
  id: string;
  detailRef?: ChatTimelineEvent["payload"]["detailRef"];
  actionId?: string;
  batchActionId?: string;
  batchItems?: TimelineInvocation[];
  targetLabel?: string;
  projectLabel?: string;
  targetCount?: number;
  fileTargetId?: number;
  commandTitle?: string;
  correctionForActionId?: string;
  recoveredBy?: string;
  attempts?: string[];
  kind: TimelineBatchKind;
  label: string;
  summary: string;
  status: string;
  pagination?: RuntimeToolPagination;
  webSearch?: ChatTimelineEvent["payload"]["webSearch"];
  startedAt: string;
  completedAt: string;
};

export type TimelinePresentationEntry =
  | { type: "reasoning"; id: string; startedAt: string; event: ChatTimelineEvent }
  | {
      type: "batch";
      id: string;
      kind: TimelineBatchKind;
      startedAt: string;
      invocations: TimelineInvocation[];
    }
  | {
      type: "subagent";
      id: string;
      startedAt: string;
      event: ChatTimelineEvent;
    }
  | {
      type: "subagent_dispatch";
      id: string;
      startedAt: string;
      invocation: TimelineInvocation;
    }
  | {
      type: "context_compaction";
      id: string;
      startedAt: string;
    }
  | {
      type: "assistant";
      id: string;
      messageId?: string;
      phase?: "commentary" | "final_answer";
      startedAt: string;
      text: string;
      status: string;
    };

export type TimelinePresentation = {
  elapsedSeconds?: number;
  entries: TimelinePresentationEntry[];
};

/**
 * Keep full persisted tool results outside the bounded safe timeline summary.
 * Queues preserve occurrence order when a semantic action id is reused after
 * an intervening observation (for example A -> B -> A).
 */
export function buildRuntimeStepResultQueues(
  steps: AgentRuntimeResponse["steps"] = [],
): Map<string, unknown[]> {
  const queues = new Map<string, unknown[]>();
  for (const step of steps || []) {
    const actionId = String(step.actionId || "").trim();
    if (!actionId || !Object.prototype.hasOwnProperty.call(step, "result")) continue;
    queues.set(actionId, [...(queues.get(actionId) || []), step.result]);
  }
  return queues;
}

/** Pair each displayed tool occurrence with its persisted full result in occurrence order. */
export function pairRuntimeInvocationResults(
  entries: readonly TimelinePresentationEntry[],
  steps: AgentRuntimeResponse["steps"] = [],
): Map<string, unknown> {
  const queues = buildRuntimeStepResultQueues(steps);
  const paired = new Map<string, unknown>();
  for (const entry of entries) {
    const invocations = entry.type === "batch" ? entry.invocations
      : entry.type === "subagent_dispatch" ? [entry.invocation] : [];
    for (const invocation of invocations) {
      if (!invocation.actionId) continue;
      const queue = queues.get(invocation.actionId);
      if (!queue?.length) continue;
      paired.set(invocation.id, queue.shift());
      if (!queue.length) queues.delete(invocation.actionId);
    }
  }
  return paired;
}

const GENERAL_AGENT_TOOL_IDS = new Set([
  "vrcforge_list_directory",
  "vrcforge_read_text_file",
  "vrcforge_find_files",
  "vrcforge_search_text",
  "vrcforge_edit_file",
  "vrcforge_write_file",
  "vrcforge_delete_path",
  "vrcforge_move_path",
  "vrcforge_apply_patch",
  "vrcforge_web_fetch",
  "vrcforge_web_search",
  "vrcforge_agent_desktop_action",
  "vrcforge_progress_list",
  "vrcforge_progress_replace",
  "vrcforge_progress_create",
  "vrcforge_progress_update",
  "vrcforge_progress_delete",
  "vrcforge_ask_user",
  "vrcforge_call_user",
  "vrcforge_delegate_subagent",
  "vrcforge_classify_shell",
  "vrcforge_execute_shell",
  "vrcforge_shell_process",
  "vrcforge_inspect_chat_attachment",
  "vrcforge_vision_audit",
  "vrcforge_vision_audit_multi",
]);

export function timelineInvocationDisplayLabel(label: string): string {
  if (GENERAL_AGENT_TOOL_IDS.has(label)) return label.slice("vrcforge_".length);
  if (!label.startsWith("vrcforge_")) return label;
  const unityName = label.slice("vrcforge_".length);
  return unityName.startsWith("unity_") ? unityName : `unity_${unityName}`;
}

export function isQuestionControlTool(tool: string | undefined): boolean {
  if (!tool) return false;
  const label = timelineInvocationDisplayLabel(tool);
  return label === "ask_user" || label === "call_user";
}

export function isToolDirectoryInvocation(tool: string): boolean {
  return /^(?:vrcforge_)?(?:list_internal_tool_blocks|(?:un)?load_internal_tool_block)$/.test(tool);
}

export function runtimeToolDisplayNameKey(tool: string): string | undefined {
  if (isToolDirectoryInvocation(tool)) return "chat.toolDirectoryActivity";
  if (tool === "vrcforge_read_conversation") return "chat.conversationHistoryActivity";
  if (tool === "vrcforge_build_test_avatar") return "chat.localBuildTestActivity";
  return undefined;
}

const TOOL_OPERATION_KEYS: Record<string, string> = {
  read_local_image: "agent.timeline.viewImage",
  capture_screenshot: "agent.timeline.captureScene",
  capture_scene_view: "agent.timeline.captureScene",
  capture_game_view: "agent.timeline.captureScene",
  capture_status: "agent.timeline.captureScene",
  vision_audit: "agent.timeline.visualAudit",
  vision_audit_multi: "agent.timeline.visualAudit",
  tool_registry: "agent.timeline.discoverTools",
  progress_list: "agent.timeline.updateProgress",
  progress_create: "agent.timeline.updateProgress",
  progress_update: "agent.timeline.updateProgress",
  progress_replace: "agent.timeline.updateProgress",
  progress_delete: "agent.timeline.updateProgress",
  agent_desktop_action: "agent.timeline.desktopAction",
  read_tool_result: "agent.timeline.readHistory",
  ask_user: "agent.timeline.askUser",
  call_user: "agent.timeline.askUser",
  refresh_asset_database: "agent.timeline.refreshAssets",
  scan_wardrobe: "agent.timeline.scanWardrobe",
  read_installed_skill: "agent.timeline.readSkill",
  web_search: "agent.timeline.webSearch",
  web_fetch: "agent.timeline.webRead",
  read_text_file: "agent.timeline.readFile",
  inspect_chat_attachment: "agent.timeline.readFile",
  list_directory: "agent.timeline.listDirectory",
  find_files: "agent.timeline.findFiles",
  search_text: "agent.timeline.searchText",
  edit_file: "agent.timeline.editFile",
  write_file: "agent.timeline.writeFile",
  delete_path: "agent.timeline.deletePath",
  move_path: "agent.timeline.movePath",
  apply_patch: "agent.timeline.applyPatch",
  execute_shell: "agent.timeline.runCommand",
  classify_shell: "agent.timeline.runCommand",
  shell_process: "agent.timeline.runCommand",
  delegate_subagent: "agent.timeline.runSubagent",
};

const verbs: Record<string, string> = {
  install: "install", open: "open", import: "import", export: "export", create: "create", add: "create",
  remove: "remove", delete: "remove", save: "save", bind: "bind", read: "read", get: "read", list: "read",
  find: "find", search: "find", inspect: "check", check: "check", status: "check", doctor: "check",
  validate: "check", scan: "check", audit: "check", preview: "check", test: "check",
  set: "edit", apply: "edit", update: "edit", change: "edit", edit: "edit", configure: "edit",
  rename: "edit", modify: "edit", write: "edit", replace: "edit", assign: "edit",
};
const domains = ["core", "material", "package", "component", "avatar", "asset", "scene",
  "object", "property", "skill", "texture", "mesh", "animation", "prefab", "shader", "target", "file", "project"];

export function toolAction(tool: string) {
  const words = tool.toLowerCase().split("_");
  const action = words.includes("status") || words.includes("doctor") || words.includes("plan") ? "check"
    : words.map(word => verbs[word]).find(Boolean);
  if (!action) return;
  const domain = words.includes("doctor") ? "connection" : words.includes("gameobject") ? "object"
    : domains.find(name => words.includes(name) || words.includes(name + "s"));
  if (domain) return { action, domain };
}

export function toolOperationDisplayKey(tool: string, kind?: TimelineBatchKind): string | undefined {
  const runtimeKey = runtimeToolDisplayNameKey(tool);
  if (runtimeKey) return runtimeKey;
  const label = timelineInvocationDisplayLabel(tool);
  const withoutUnity = label.startsWith("unity_") ? label.slice("unity_".length) : label;
  const direct = TOOL_OPERATION_KEYS[label] || TOOL_OPERATION_KEYS[withoutUnity];
  if (direct) return direct;
  // Only group headings and live activity generalize a Unity tool to an operation.
  if (kind === undefined) return undefined;
  if (kind === "command") return "agent.timeline.runCommand";
  if (kind === "file_edit") return "agent.timeline.editFile";
  if (kind === "subagent" || label.includes("subagent")) return "agent.timeline.runSubagent";
  return undefined;
}

export function chatRunErrorKey(code: string | undefined, legacyText?: string): string {
  if (legacyText === "VRCForge runtime is still starting."
    || legacyText === "Could not connect to the VRCForge runtime.") return "errors.runtime.runtime_unreachable";
  if (code === "send_not_started") return "chat.sendNotStarted";
  return code ? `errors.runtime.${code}` : "chat.runError";
}

const RUNTIME_FAILURE_MESSAGE_KEYS: Record<string, string> = {
  planner_no_progress: "chat.runtimeTerminal.noProgressMessage",
  planner_invalid_response: "chat.runtimeTerminal.invalidResponseMessage",
  turn_failed: "chat.runtimeTerminal.turnFailedMessage",
  provider_timeout: "chat.providerResponseTimedOut",
  provider_connection_failed: "chat.runtimeTerminal.providerConnectionFailedMessage",
  provider_rate_limited: "chat.runtimeTerminal.providerRateLimitedMessage",
  provider_capacity: "chat.runtimeTerminal.providerCapacityMessage",
  provider_auth_failed: "chat.runtimeTerminal.providerAuthFailedMessage",
  provider_request_failed: "chat.runtimeTerminal.providerRequestFailedMessage",
  provider_not_configured: "chat.providerNotConfigured",
  provider_token_limit: "chat.runtimeTerminal.inputTooLongMessage",
  checkpoint_restore_failed: "chat.runtimeTerminal.checkpointRestoreFailedMessage",
};

// Older runtime transcripts use nextStep as the terminal assistant status.
// Public commentary remains governed by its explicit phase.
const FINAL_ASSISTANT_STATUSES = new Set([
  "done", "final", "completed", "failed", "error", "cancelled", "canceled",
  "tool_failed", "needs_user_action", "awaiting_approval", "planner_failed", "loop_suppressed", "paused", "context_compaction_required",
]);

const ASSISTANT_PHASES = new Set(["commentary", "final_answer"] as const);

function assistantPhase(value: unknown): "commentary" | "final_answer" | undefined {
  return typeof value === "string" && ASSISTANT_PHASES.has(value as "commentary" | "final_answer")
    ? value as "commentary" | "final_answer"
    : undefined;
}

function isPendingShellResult(event: NonNullable<AgentRuntimeResponse["timeline"]>[number]): boolean {
  return event.kind === "tool_result" && event.payload?.tool === "shell"
    && event.payload.status === "pending";
}

export function isFinalAssistantTimelineEvent(event: { kind?: string; payload?: ChatTimelineEvent["payload"] }): boolean {
  if (event.kind !== "assistant" || isRuntimeAssistantEvent(event)) return false;
  const phase = assistantPhase(event.payload?.phase);
  if (phase) return phase === "final_answer";
  return FINAL_ASSISTANT_STATUSES.has(String(event.payload?.status || "").toLowerCase());
}

export function isFinalAssistantPresentationEntry(
  entry: TimelinePresentationEntry,
): entry is Extract<TimelinePresentationEntry, { type: "assistant" }> {
  if (entry.type !== "assistant") return false;
  if (entry.phase) return entry.phase === "final_answer";
  return FINAL_ASSISTANT_STATUSES.has(entry.status.toLowerCase());
}

export function isStepKindAnswer(kind?: string): boolean {
  const normalized = (kind || "").toLowerCase();
  return normalized.includes("assistant") || normalized.includes("final") || normalized.includes("reply");
}

const CANCELLED_ASSISTANT_PLACEHOLDER_TEXTS = new Set([
  "request cancelled.", "request canceled.", "runtime turn was cancelled by the user.", "已取消",
]);

/** The old runtime's cancellation placeholder. Callers must also check the owning turn. */
function isLegacyCancellationText(text: string): boolean {
  return CANCELLED_ASSISTANT_PLACEHOLDER_TEXTS.has(String(text || "").trim().toLowerCase());
}

export function isRuntimeAssistantEvent(event: { kind?: string; payload?: ChatTimelineEvent["payload"] }): boolean {
  return event.kind === "assistant" && event.payload?.authorRole === "runtime";
}

export function legacyCancelledPlanPlaceholder(response: AgentRuntimeResponse): boolean {
  return response.plan.nextStep === "cancelled" && isLegacyCancellationText(response.plan.summary)
    && isLegacyCancellationText(response.plan.reply || "");
}

/** Resolve an explicit terminal label from structured Runtime state, never assistant prose. */
export function runtimeTerminalStatusKey(failureCode = ""): string | undefined {
  if (failureCode === "planner_invalid_response") return "chat.runtimeTerminal.invalidResponseStatus";
  if (failureCode === "turn_failed") return "chat.runtimeTerminal.turnFailedStatus";
  if (failureCode === "provider_not_configured") return "chat.runtimeTerminal.modelNotConnectedStatus";
  if (failureCode === "provider_token_limit") return "chat.runtimeTerminal.inputTooLongStatus";
  if (failureCode === "planner_no_progress") {
    return "chat.runtimeTerminal.noProgressStatus";
  }
  if (failureCode === "provider_timeout") {
    return "chat.runtimeTerminal.providerTimeoutStatus";
  }
  if (failureCode === "provider_connection_failed") return "chat.runtimeTerminal.providerConnectionFailedStatus";
  if (failureCode === "provider_rate_limited") return "chat.runtimeTerminal.providerRateLimitedStatus";
  if (failureCode === "provider_capacity") return "chat.runtimeTerminal.providerCapacityStatus";
  if (failureCode === "provider_auth_failed") return "chat.runtimeTerminal.providerAuthFailedStatus";
  if (failureCode === "provider_request_failed") return "chat.runtimeTerminal.providerRequestFailedStatus";
  if (failureCode === "checkpoint_restore_failed") return "chat.runtimeTerminal.checkpointRestoreFailedStatus";
  return undefined;
}

export function pendingApprovalFromReceipt(receipt: unknown): AgentApproval | undefined {
  if (
    !receipt || typeof receipt !== "object" || !("status" in receipt)
    || !["pending", "awaiting_approval", "needs_user_action"].includes(String(receipt.status ?? ""))
    || !("approval" in receipt)
  ) return undefined;
  const approval = receipt.approval as Partial<AgentApproval> | undefined;
  return approval?.status === "pending" && typeof approval.id === "string" && approval.id
    ? approval as AgentApproval : undefined;
}

/** Old runtimes duplicated the matching approval receipt into an unsigned final. */
function legacyApprovalReceiptEcho(response: AgentRuntimeResponse): string | undefined {
  if (response.plan?.completionGate?.reason !== "approval_pending") return undefined;
  const summary = response.plan.summary?.trim();
  if (!summary || response.plan.publicMessages?.some(message => message.text?.trim() === summary)) return undefined;

  const approvalId = response.approvalId || response.approval_id;
  const matchesReceipt = [
    { result: response.result, tool: response.plan.skillTool },
    { result: response.write?.result, tool: response.write?.tool },
    { result: response.shell?.result },
    { result: response.skill?.result, tool: response.skill?.tool },
    ...(response.steps ?? []),
  ].some(({ result, tool }) => {
    const approval = pendingApprovalFromReceipt(result);
    if (!approval || (approvalId && approval.id !== approvalId)) return false;
    if (result && typeof result === "object" && "message" in result
      && typeof result.message === "string" && result.message.trim() === summary) return true;
    return tool && (summary === `调用 ${tool} 处理该请求。`
      || summary === `调用 ${tool.replace(/^vrcforge_/, "")} 处理该请求。`);
  });
  return matchesReceipt ? summary : undefined;
}

/** Correlate an old terminal assistant echo with the runtime state that wrote it. */
function legacyRuntimeAssistantEcho(
  response: AgentRuntimeResponse,
  event: NonNullable<AgentRuntimeResponse["timeline"]>[number],
  approvalEcho?: string,
): boolean {
  if (event.kind !== "assistant" || event.payload?.authorRole || event.payload?.messageId) return false;
  const text = event.payload?.summary?.trim();
  const status = event.payload?.status;
  if (!text || !status || assistantPhase(event.payload?.phase) === "commentary"
    || response.plan.publicMessages?.some(message => message.text?.trim() === text)) return false;
  if (approvalEcho === text && ["needs_user_action", "awaiting_approval"].includes(status)) return true;

  const { plan } = response;
  if (status !== plan.nextStep || text !== plan.reply?.trim()) return false;
  if (legacyCancelledPlanPlaceholder(response)) return true;
  if (plan.planner === "runtime" && text === plan.summary?.trim()) return true;
  if (plan.plannerFailure?.code && status === "planner_failed") return true;
  if (runtimeToolLoopMessageKey(response)) return true;
  const gate = plan.completionGate;
  return (gate?.reason === "question_pending" && Boolean(gate.questionId) && text === plan.summary?.trim())
    || (gate?.status === "unknown" && status === "waiting_for_tool"
      && (gate.reason === "tool_observation_unavailable" || gate.reason === "tool_poll_timeout"));
}

export function runtimeToolLoopMessageKey(
  response: AgentRuntimeResponse,
  retiredLoopPause?: boolean,
): string | undefined {
  if (retiredLoopPause && response.plan.nextStep === "paused") return "chat.runtimeTerminal.loopStoppedMessage";
  if (response.plan.nextStep !== "loop_suppressed") return undefined;
  if (response.plan.reason === "tool_loop_write_unverified") return "chat.runtimeTerminal.loopWriteUnverifiedMessage";
  if (response.plan.reason === "tool_loop_repeated" || response.plan.reason === "tool_loop_no_progress") {
    return "chat.runtimeTerminal.loopStoppedMessage";
  }
  return undefined;
}

export function chatTurnFields(response: AgentRuntimeResponse, timeline = materializeRuntimeTimeline(response)) {
  if (!response.timeline) return { response, timeline };
  const { timeline: _source, ...metadata } = response;
  return { response: metadata, timeline };
}

/** Adapt the canonical outer timeline for response-based dialogue readers. */
export function responseWithItemTimeline(item: Extract<ConversationItem, { type: "agent" }>): AgentRuntimeResponse {
  return item.timeline && item.timeline !== item.response.timeline ? { ...item.response, timeline: item.timeline } : item.response;
}

/** The model's final message, identified by the public protocol or timeline. */
export function publicFinalDialogue(response: AgentRuntimeResponse): { id: string; text: string } | undefined {
  const event = materializeRuntimeTimeline(response).reverse().find(candidate =>
    isFinalAssistantTimelineEvent(candidate) && candidate.payload.summary?.trim());
  if (event?.payload.summary) return { id: event.payload.messageId || event.id, text: event.payload.summary };
}

export type RuntimeTerminalNotice = {
  code: string;
  label?: string;
  text: string;
  hardError?: true;
  userActionSummary?: RuntimeBusinessStatus["userActionSummary"];
  diagnostics?: RuntimeBusinessStatus;
};
export type RuntimeDisplayResponse = AgentRuntimeResponse & {
  terminalNotice?: RuntimeTerminalNotice;
  businessNotice?: RuntimeTerminalNotice;
};

export function runtimePendingQuestionId(response: AgentRuntimeResponse): string | undefined {
  const { businessStatus, completionGate, nextStep } = response.plan;
  if (nextStep !== "needs_user_action" && completionGate?.status !== "needs_user_action") return undefined;
  if (businessStatus?.code === "question_pending" && businessStatus.questionId) return businessStatus.questionId;
  return completionGate?.reason === "question_pending" ? completionGate.questionId : undefined;
}

function hasTerminalResult(response: AgentRuntimeResponse): boolean {
  const terminal = /^(ok|done|completed|success|succeeded|executed|failed|error|rejected)$/i;
  return !!(response.timeline?.some(event => ["tool_result", "command", "file_edit"].includes(event.kind || "")
    && terminal.test(event.payload?.status || ""))
    || response.steps?.some(step => !("historical" in step && step.historical === true)
      && step.result != null && terminal.test(step.status || "")));
}

export function compactionProviderDetail(detail?: RuntimeProviderDetail): RuntimeProviderDetail | undefined {
  if (!detail) return undefined;
  const facts: RuntimeProviderDetail = {};
  if (typeof detail.statusCode === "number") facts.statusCode = detail.statusCode;
  if (typeof detail.providerCode === "string") facts.providerCode = detail.providerCode;
  if (typeof detail.providerMessage === "string") facts.providerMessage = detail.providerMessage;
  if (detail.responseFormat === "html") facts.responseFormat = "html";
  return Object.keys(facts).length ? facts : undefined;
}

export function providerNoticeText(
  detail: RuntimeProviderDetail | undefined, translate: RuntimePresentationTranslator,
  fallback?: string, response?: AgentRuntimeResponse,
): string {
  if (!detail || (response && !response.plan.plannerFailure)) return "";
  const identifiers = [
    detail.statusCode && "HTTP " + detail.statusCode,
    detail.streamStatusCode && "SSE " + detail.streamStatusCode,
    detail.providerCode,
    detail.retryAfter && "Retry-After: " + detail.retryAfter,
  ].filter(Boolean).join(" · ");
  if (!identifiers && !detail.providerMessage && detail.responseFormat !== "html") return "";
  return [
    response && hasTerminalResult(response) && translate("chat.runtimeTerminal.previousResultsKept"),
    identifiers, detail.providerMessage || (detail.responseFormat === "html"
      ? translate("chat.runtimeTerminal.providerUnexpectedHtml") : !detail.providerCode && fallback),
  ].filter(Boolean).join("\n");
}

function runtimeBusinessNoticeText(
  response: AgentRuntimeResponse,
  status: RuntimeBusinessStatus,
  translate: RuntimePresentationTranslator,
): string {
  const upstream = providerNoticeText(status.detail, translate, undefined, response);
  if (upstream) return upstream;
  switch (status.code) {
    case "turn_failed":
      return [translate("chat.runtimeTerminal.turnFailedStatus"), translate("chat.runtimeTerminal.turnFailedMessage")].join(" · ");
    case "runtime_continuation_interrupted":
      return response.continuationSource === "question_answered"
        ? translate("chat.runtimeTerminal.questionContinuationInterruptedMessage")
        : status.message || "";
    case "write_readback_pending":
    case "tool_poll_required":
    case "tool_observation_unavailable":
      return translate("chat.runtimeTerminal.operationAwaitingResult");
    case "tool_poll_timeout":
      return translate("chat.runtimeTerminal.operationResultTimedOut");
    default:
      return status.message || "";
  }
}

/** Project app-owned terminal messages while preserving model dialogue and execution evidence. */
export function projectRuntimeResponseForDisplay(
  response: AgentRuntimeResponse,
  translate: RuntimePresentationTranslator,
  retiredLoopPause?: boolean,
): RuntimeDisplayResponse {
  const events = response.timeline;
  if (events?.some(isPendingShellResult)) {
    response = {
      ...response,
      timeline: events.map(event => isPendingShellResult(event)
        ? { ...event, payload: { ...event.payload, summary: translate("chat.runtimeTerminal.shellStillRunningReceipt") } }
        : event),
    };
  }
  // Typed terminal states are display metadata. They never rewrite dialogue.
  const { hardError, businessStatus: status } = response.plan;
  if (status?.code === "native_incomplete_reply_limit" || status?.code === "tool_failed"
    || (status?.code === "verification_failed" && status.issues?.length)) {
    // Older receipts stored private retry guidance and arguments. Keep them out of diagnostics and copy, too.
    const { code, blockerReason } = status;
    const message = terminalIssueText(response, status, translate);
    response = { ...response, plan: { ...response.plan, businessStatus: { code, blockerReason, message } } };
  }
  // The owning process renders this wait state and retires it when parent work resumes.
  const businessStatus = response.plan.businessStatus?.code === "sub_agent_pending" ? undefined : response.plan.businessStatus;
  const missingFinalAnswer = businessStatus?.code === "native_final_answer_missing";
  const businessText = businessStatus && (runtimeBusinessNoticeText(response, businessStatus, translate)
    || (businessStatus.code === "question_pending" && businessStatus.userActionSummary?.userAction));
  if (hardError || businessText || missingFinalAnswer) {
    const businessNotice = missingFinalAnswer ? {
      code: businessStatus.code,
      label: translate("chat.runtimeTerminal.turnFailedStatus"),
      text: translate("chat.runtimeTerminal.missingFinalAnswerNotice"),
    } : businessStatus && businessText ? {
      code: businessStatus.code, text: businessText,
      userActionSummary: businessStatus.userActionSummary,
      ...(businessStatus.next || businessStatus.pollTarget || businessText !== businessStatus.message
        ? { diagnostics: businessStatus } : {}),
    } : undefined;
    const hardNotice: RuntimeTerminalNotice | undefined = hardError && (() => {
      const key = RUNTIME_FAILURE_MESSAGE_KEYS[hardError.code] || chatRunErrorKey(hardError.code);
      const localized = translate(key);
      const fallback = localized === key ? translate("chat.runError") : localized;
      return { code: hardError.code, text: providerNoticeText(hardError.detail, translate, fallback, response) || fallback,
        hardError: true, diagnostics: hardError };
    })();
    return { ...response, terminalNotice: hardNotice || businessNotice, ...(hardNotice && businessNotice ? { businessNotice } : {}) };
  }
  const loopStop = runtimeToolLoopMessageKey(response, retiredLoopPause);
  if (loopStop) return { ...response, terminalNotice: {
    code: response.plan.reason || "loop_suppressed", text: translate(loopStop),
  }, ...(retiredLoopPause ? { timeline: response.timeline?.map(event => event.kind === "tool_result"
    && /^when[- ]to[- ]use\s*:/i.test(event.payload?.summary || "")
    ? { ...event, payload: { ...event.payload, summary: "" } } : event) } : {}) };
  const failureCode = String(response.plan.plannerFailure?.code || "");
  const phase = response.plan.plannerFailure?.phase;
  const lastOperation = [...(response.timeline ?? [])].reverse().find(event =>
    ["tool_call", "tool_result", "command", "file_edit", "subagent"].includes(event.kind || ""));
  const turnId = response.turnId || response.turn_id;
  const interruptedShell = response.continuationSource === "shell_process_finished"
    && turnId?.startsWith("interrupted:shell:");
  const waitingForShellResult = interruptedShell || (failureCode === "planner_invalid_response" && phase === "post_tool"
    && lastOperation !== undefined && isPendingShellResult(lastOperation));
  const interruptedQuestion = response.continuationSource === "question_answered"
    && turnId?.startsWith("interrupted:question:");
  let failureMessageKey = RUNTIME_FAILURE_MESSAGE_KEYS[failureCode];
  if (interruptedQuestion) {
    failureMessageKey = "chat.runtimeTerminal.questionContinuationInterruptedMessage";
  } else if (waitingForShellResult) {
    failureMessageKey = "chat.runtimeTerminal.shellResultInterruptedMessage";
  } else if (failureCode === "planner_invalid_response" && response.plan.unresolvedArgumentValidation?.actionId) {
    failureMessageKey = "chat.runtimeTerminal.invalidActionMessage";
  }
  if (!failureMessageKey) return response;
  const hasResult = hasTerminalResult(response);
  const showProgress = !interruptedQuestion && !waitingForShellResult && failureCode !== "checkpoint_restore_failed";
  const progressKey = !showProgress ? undefined
    : hasResult ? "chat.runtimeTerminal.previousResultsKept"
    : phase === "post_tool" || lastOperation ? "chat.runtimeTerminal.checkPreviousOperations"
    : phase === "initial" || phase === "pre_tool" ? "chat.runtimeTerminal.noOperationsStarted"
    : undefined;
  const displayText = [progressKey && translate(progressKey), translate(failureMessageKey)].filter(Boolean).join(" ");
  const labelKey = runtimeTerminalStatusKey(failureCode);
  return {
    ...response,
    terminalNotice: {
      code: failureCode || (waitingForShellResult ? "shell_result_interrupted" : "question_continuation_interrupted"),
      ...(labelKey ? { label: translate(labelKey) } : {}),
      text: displayText,
    },
  };
}

const TIMELINE_KINDS = new Set<ChatTimelineEvent["kind"]>([
  "phase",
  "planner", "reasoning",
  "tool_call",
  "tool_result",
  "file_edit",
  "command",
  "subagent",
  "context_compaction",
  "assistant",
]);

const EXECUTION_KINDS = new Set<ChatTimelineEvent["kind"]>([
  "tool_call",
  "tool_result",
  "file_edit",
  "command",
  "subagent",
]);

function timestampValue(timestamp: string): number {
  const parsed = Date.parse(timestamp);
  return Number.isFinite(parsed) ? parsed : Number.MAX_SAFE_INTEGER;
}

function compareTimelineEvents(left: ChatTimelineEvent, right: ChatTimelineEvent): number {
  return timestampValue(left.timestamp) - timestampValue(right.timestamp)
    || left.sequence - right.sequence
    || left.id.localeCompare(right.id);
}

export function sortAndDedupeTimelineEvents(events: ChatTimelineEvent[] = []): ChatTimelineEvent[] {
  const byId = new Map<string, ChatTimelineEvent>();
  for (const event of events) {
    if (!event?.id || !TIMELINE_KINDS.has(event.kind)) continue;
    const previous = byId.get(event.id);
    byId.set(event.id, previous ? { ...previous, ...event, payload: { ...previous.payload, ...event.payload } } : event);
  }
  const uniqueEvents = [...byId.values()];
  // Live and durable rows can have different event IDs for the same public message.
  // Keep the latest concrete row ahead of any reconstructed public projection.
  const messages = new Map<string, ChatTimelineEvent>();
  for (const event of uniqueEvents) {
    const id = event.payload?.messageId;
    if (event.kind !== "assistant" || !id || !event.payload.summary?.trim() || isRuntimeAssistantEvent(event)) continue;
    if (!messages.has(id) || event.id !== `public-${id}`) messages.set(id, event);
  }
  const visible = uniqueEvents.filter(event => {
    const id = event.payload?.messageId;
    return event.kind !== "assistant" || !id || isRuntimeAssistantEvent(event)
      || !messages.has(id) || messages.get(id) === event;
  });
  for (let i = 1; i < visible.length; i++) {
    if (compareTimelineEvents(visible[i - 1], visible[i]) > 0) return visible.sort(compareTimelineEvents);
  }
  return visible;
}

export function hasDurableExecutionEvents(events: ChatTimelineEvent[] = []): boolean {
  return events.some((event) => EXECUTION_KINDS.has(event.kind));
}

function batchKind(event: ChatTimelineEvent): TimelineBatchKind {
  if (event.kind === "command") return "command";
  if (event.kind === "file_edit") return "file_edit";
  if (event.kind === "subagent") return "subagent";
  if (event.kind === "tool_call" || event.kind === "tool_result") return "tool";
  return "process";
}

export function subAgentTimelineTaskId(event: { kind?: string; id?: string }): string | undefined {
  return event.kind === "subagent" ? event.id?.match(/^subagent-event-(.+)-\d+$/)?.[1] : undefined;
}

export function isSubAgentTimelineTool(tool: string | undefined): boolean {
  return tool === "vrcforge_delegate_subagent" || tool === "vrcforge_resume_subagent"
    || tool === "vrcforge_wait_for_subagent";
}

export function subAgentLifecycleItems(task: SubAgentTask, fallbackLabel: string): Extract<ConversationItem, { type: "timeline_event" }>[] {
  const publicEvents = (task.events || [])
    .filter((event) => [
      "created", "started", "waiting_for_approval", "waiting_for_continuation",
      "completed", "paused", "failed", "cancel_requested", "cancelled", "interrupted",
    ].includes(String(event.event || "")))
    .sort((left, right) => Number(left.revision || 0) - Number(right.revision || 0));
  const status = task.status === "queued" ? "created" : task.status === "running" ? "started"
    : task.status === "cancelling" ? "cancel_requested" : task.status;
  if (publicEvents.at(-1)?.event !== status && Number(task.revision || 0) > 0) {
    publicEvents.push({
      timestamp: task.updatedAt || task.createdAt,
      taskId: task.id,
      event: status,
      revision: task.revision,
      data: {},
    });
  }
  const reportedModel = subAgentReportedModel(task);
  return publicEvents.map((event) => {
    const eventName = String(event.event || task.status || "started");
    const revision = Number(event.revision || task.revision || 0);
    const timestamp = String(event.timestamp || task.updatedAt || task.createdAt || new Date().toISOString());
    const eventData = event.data && typeof event.data === "object" ? event.data : {};
    const summary = String(
      (event === publicEvents.at(-1) && ["failed", "paused"].includes(status) && task.error)
      || eventData.summary
      || eventData.error
      || (eventName === "created" ? task.task : "")
      || (["completed", "paused"].includes(eventName) ? task.summary : "")
      || (["failed", "cancelled", "interrupted"].includes(eventName) ? task.error : "")
      || "",
    );
    const subagentStatus = eventName === "created"
      ? "created"
      : eventName === "started" || eventName === "cancel_requested"
        || eventName === "waiting_for_approval" || eventName === "waiting_for_continuation"
        ? "started"
        : eventName === "completed"
          ? "completed"
          : "failed";
    return {
      id: `subagent-event-${task.id}-${revision}`,
      type: "timeline_event",
      createdAt: timestamp,
      event: {
        id: `subagent-event-${task.id}-${revision}`,
        sequence: revision,
        timestamp,
        kind: "subagent",
        sessionId: String(task.parentSessionId || "").slice(0, 180) || undefined,
        turnId: String(task.parentTurnId || "").slice(0, 180) || undefined,
        clientTurnId: String(task.parentClientTurnId || "").slice(0, 240) || undefined,
        payload: {
          label: task.displayName || fallbackLabel,
          summary: summary.slice(0, 1000),
          status: eventName,
          tool: task.role,
          ...normalizeSubAgentTimelineMetadata({
            subagentRole: task.role,
            subagentProvider: event.providerRoute?.provider || event.provider || task.providerRoute?.provider || task.provider,
            subagentModel: event.providerRoute?.model || event.model || task.providerRoute?.model || task.model,
            subagentThinkingLevel: event.providerRoute?.thinkingLevel || task.providerRoute?.thinkingLevel || task.thinkingLevel,
            subagentReportedModel: reportedModel,
          }),
          ...(eventName !== "paused" ? { subagentStatus } : {}),
          ...(task.dispatchBatchId ? { dispatchBatchId: task.dispatchBatchId } : {}),
        },
      },
    };
  });
}

function invocationIdentity(event: ChatTimelineEvent): string {
  const actionId = String(event.payload?.actionId || "").trim();
  if (actionId) return `tool:${actionId}`;
  return `${batchKind(event)}:${event.id}`;
}

export function materializeInvocations(events: ChatTimelineEvent[]): TimelineInvocation[] {
  const invocations: Array<{ first: ChatTimelineEvent; last: ChatTimelineEvent }> = [];
  const openToolCalls = new Map<string, number[]>();
  const byCall = new Map<string, number>();
  const retries = new Map<string, string[]>();
  const latestPageBySource = new Map<string, ChatTimelineEvent>();
  for (const event of events) {
    // Transport lifecycle phases belong to the single live status row. Once a
    // turn is durable they are neither Agent commentary nor user-meaningful
    // work, so do not replay them as four plain-text conversation messages.
    if (event.kind === "phase" && event.payload.phase === "provider_retry" && event.payload.actionId) {
      const id = event.payload.actionId;
      const index = byCall.get(id);
      if (index === undefined) {
        byCall.set(id, invocations.length);
        invocations.push({ first: event, last: event });
        retries.set(id, []);
      } else invocations[index].last = event;
      if (event.payload.summary) retries.get(id)?.push([event.payload.summary, event.payload.label].join(" · "));
      continue;
    }
    if (["assistant", "reasoning", "phase", "context_compaction", "subagent"].includes(event.kind)) continue;
    const identity = invocationIdentity(event);

    // Older supervised request records used file_edit/command before the
    // authoritative result. Pair them by action occurrence, never by prose
    // or a later unrelated success. New requests use tool_call/prepared.
    if (event.kind === "tool_call"
      || ((event.kind === "file_edit" || event.kind === "command") && event.payload?.actionId)) {
      const index = invocations.push({ first: event, last: event }) - 1;
      byCall.set(event.id, index);
      openToolCalls.set(identity, [...(openToolCalls.get(identity) || []), index]);
      continue;
    }

    if (event.kind === "tool_result") {
      const page = normalizeRuntimeToolPagination(event.payload?.pagination);
      // The server reuses a key only for a verified continuation. This also
      // covers cursor/text pages whose successor is not an item offset.
      if (page?.sourceKey) latestPageBySource.set(page.sourceKey, event);
      const pending = openToolCalls.get(identity) || [];
      const callId = event.payload.callEventId;
      const index = callId ? byCall.get(callId) : pending.shift();
      if (callId && index !== undefined && pending.includes(index)) pending.splice(pending.indexOf(index), 1);
      if (pending.length) openToolCalls.set(identity, pending);
      else openToolCalls.delete(identity);
      if (index !== undefined) invocations[index].last = event;
      else {
        if (callId) byCall.set(callId, invocations.length);
        invocations.push({ first: event, last: event });
      }
      continue;
    }

    invocations.push({ first: event, last: event });
  }
  // The first event is appended in presentation order. Matching a later
  // result updates only the invocation's last event.
  const corrected = new Map<string, string>();
  for (const { last } of invocations) {
    const prior = correctedActionId(last.payload);
    if (prior) corrected.set(prior, last.id);
  }
  return invocations
    .map(({ first, last }) => {
      const firstPayload = first.payload || {};
      const lastPayload = last.payload || {};
      const page = last.kind === "tool_result" ? normalizeRuntimeToolPagination(lastPayload.pagination) : undefined;
      return {
        id: isSubAgentTimelineTool(firstPayload.tool || firstPayload.label) ? last.id : first.id,
        detailRef: lastPayload.detailRef ?? firstPayload.detailRef,
        ...timelineCallFields({ ...firstPayload, ...lastPayload }),
        ...(firstPayload.actionId && corrected.has(firstPayload.actionId) ? { recoveredBy: corrected.get(firstPayload.actionId) } : {}),
        ...(firstPayload.actionId && retries.has(firstPayload.actionId) ? { attempts: retries.get(firstPayload.actionId) } : {}),
        ...(firstPayload.actionId ? { actionId: firstPayload.actionId } : {}),
        kind: isSubAgentTimelineTool(firstPayload.tool || firstPayload.label) ? "subagent" : batchKind(first),
        label: firstPayload.label || firstPayload.tool || firstPayload.phase || first.kind,
        ...((firstPayload.tool === "shell" || firstPayload.tool === "unity_shell") && first.kind === "tool_call"
          ? { commandTitle: firstPayload.summary?.trim() } : {}),
        summary: lastPayload.summary || firstPayload.summary || "",
        ...(lastPayload.webSearch ? { webSearch: lastPayload.webSearch } : {}),
        status: lastPayload.status || firstPayload.status || last.kind,
        ...(page ? { pagination: { ...page, hasMore: page.hasMore
          && (!page.sourceKey || latestPageBySource.get(page.sourceKey) === last) } } : {}),
        startedAt: firstPayload.startedAt || first.timestamp,
        completedAt: last.timestamp,
      };
    });
}

function topLevelInvocations(events: ChatTimelineEvent[]): TimelineInvocation[] {
  const calls = materializeInvocations(events);
  const settled = new Set(calls.filter(call => call.label === "call_batch").map(call => call.actionId || call.id));
  const pending = new Map<string, TimelineInvocation[]>();
  const visible: TimelineInvocation[] = [];
  for (const call of calls) {
    const batch = call.batchActionId;
    if (!batch) {
      visible.push(call);
    } else if (!settled.has(batch)) {
      // Live calls arrive before the batch receipt. Keep their existing detail links
      // inside a single expandable row until the server supplies that receipt.
      const members = pending.get(batch);
      if (members) members.push(call);
      else {
        const batchItems = [call];
        pending.set(batch, batchItems);
        visible.push({ id: call.id, actionId: batch, kind: "tool", label: "call_batch", batchItems,
          summary: "", status: "pending", startedAt: call.startedAt, completedAt: "" });
      }
    }
  }
  return visible;
}

function interleavedTimelineEntries(
  ordered: ChatTimelineEvent[],
  invocations: TimelineInvocation[],
): TimelinePresentationEntry[] {
  const entries: TimelinePresentationEntry[] = [];
  const latest = new Map<string, ChatTimelineEvent>();
  for (const event of ordered) {
    const taskId = subAgentTimelineTaskId(event);
    if (!taskId) continue;
    const prior = latest.get(taskId);
    if (!prior || Number(event.id.split("-").at(-1)) >= Number(prior.id.split("-").at(-1))) latest.set(taskId, event);
  }
  const invocationsByFirstEvent = new Map(invocations.map((invocation) => [invocation.id, invocation]));
  let currentBatch: Extract<TimelinePresentationEntry, { type: "batch" }> | undefined;
  const flushBatch = () => {
    if (currentBatch) entries.push(currentBatch);
    currentBatch = undefined;
  };
  for (const event of ordered) {
    if (event.kind === "subagent") {
      const taskId = subAgentTimelineTaskId(event);
      const current = taskId ? latest.get(taskId) : event;
      if (!current) continue;
      if (taskId) latest.delete(taskId);
      flushBatch();
      entries.push({ type: "subagent", id: event.id, startedAt: event.timestamp, event: current });
      continue;
    }
    if (event.kind === "reasoning") {
      if (event.payload.regime !== "raw") continue;
      flushBatch();
      entries.push({ type: "reasoning", id: event.id, startedAt: event.timestamp, event });
      continue;
    }
    if (event.kind === "context_compaction") {
      if (event.payload.status === "completed") {
        flushBatch();
        entries.push({ type: "context_compaction", id: event.id, startedAt: event.timestamp });
      }
      continue;
    }
    if (event.kind === "assistant" && !isRuntimeAssistantEvent(event) && event.payload?.summary) {
      flushBatch();
      const phase = assistantPhase(event.payload?.phase);
      entries.push({
        type: "assistant",
        id: event.id,
        ...(event.payload?.messageId ? { messageId: event.payload.messageId } : {}),
        ...(phase ? { phase } : {}),
        startedAt: event.timestamp,
        text: event.payload.summary,
        status: event.payload.status || "done",
      });
      continue;
    }
    const invocation = invocationsByFirstEvent.get(event.id);
    if (!invocation) continue;
    if (invocation.kind === "subagent") {
      const receipt = event.kind === "tool_result" && (invocation.detailRef || event.payload.summary?.trim());
      if (receipt || ["failed", "error", "denied", "not_executed", "rejected", "cancelled", "canceled", "interrupted"].includes(invocation.status.toLowerCase())) {
        flushBatch();
        entries.push({ type: "subagent_dispatch", id: event.id, startedAt: event.timestamp, invocation });
      }
      continue;
    }
    if (currentBatch?.kind !== invocation.kind) {
      flushBatch();
      currentBatch = {
        type: "batch",
        id: `timeline-batch-${invocation.kind}-${invocation.id}`,
        kind: invocation.kind,
        startedAt: invocation.startedAt,
        invocations: [],
      };
    }
    currentBatch.invocations.push(invocation);
  }
  flushBatch();
  return entries;
}

/**
 * Build a Codex-style turn projection: one elapsed marker, ordered public
 * assistant updates, and expandable semantic batches whose invocation rows
 * retain real order. Planner/phase updates are safe summaries, never raw
 * model reasoning.
 */
export function buildTimelinePresentation(events: ChatTimelineEvent[] = [], elapsedSeconds?: number): TimelinePresentation {
  const ordered = sortAndDedupeTimelineEvents(events);
  if (!ordered.length) return { entries: [] };
  const invocations = topLevelInvocations(ordered);
  const entries = interleavedTimelineEntries(ordered, invocations);
  const hasProcess = invocations.length > 0 || entries.some((entry) => (
    entry.type === "subagent" || entry.type === "context_compaction" || (entry.type === "assistant" && entry.phase === "commentary")
  ));
  const firstTime = timestampValue(ordered[0].timestamp);
  const lastTime = timestampValue(ordered.at(-1)?.timestamp || "");
  const derivedElapsed = Number.isFinite(firstTime) && Number.isFinite(lastTime) && lastTime > firstTime
    ? (lastTime - firstTime) / 1000
    : undefined;
  return {
    ...(hasProcess && typeof elapsedSeconds === "number" && Number.isFinite(elapsedSeconds) && elapsedSeconds > 0
      ? { elapsedSeconds }
      : hasProcess && derivedElapsed !== undefined
        ? { elapsedSeconds: derivedElapsed }
        : {}),
    entries,
  };
}

/** Convert a backend response projection into a stable, safe durable timeline. */
export function materializeRuntimeTimeline(response: AgentRuntimeResponse, fallbackTimestamp = new Date().toISOString()): ChatTimelineEvent[] {
  const source = Array.isArray(response.timeline) ? response.timeline : [];
  const publicMessages = new Map((response.plan?.publicMessages ?? [])
    .filter(message => message.id && message.text?.trim() && assistantPhase(message.phase))
    .map(message => [message.id, message]));
  const represented = new Set<string>();
  const approvalEcho = legacyApprovalReceiptEcho(response);
  const projected = source.flatMap((raw, index) => {
    if (!TIMELINE_KINDS.has(raw.kind as ChatTimelineEvent["kind"])) return [];
    const kind = raw.kind as ChatTimelineEvent["kind"];
    if (kind === "reasoning") {
      const event = normalizeAgentRuntimeTimelineEvent(raw, true);
      return event ? [event] : [];
    }
    const payload = raw.payload && typeof raw.payload === "object" ? raw.payload : {};
    const captures = kind === "tool_result" ? normalizeTimelineCaptures(payload.captures) : [];
    const pagination = kind === "tool_result" ? normalizeRuntimeToolPagination(payload.pagination) : undefined;
    const authorRole = normalizeTimelineAuthorRole(payload.authorRole)
      || (legacyRuntimeAssistantEcho(response, raw, approvalEcho) ? "runtime" : undefined);
    const message = kind === "assistant" && authorRole !== "runtime" && payload.messageId ? publicMessages.get(payload.messageId) : undefined;
    if (message) represented.add(message.id);
    const summary = message?.text ?? (typeof payload.summary === "string"
      ? kind === "assistant" ? payload.summary : payload.summary.slice(0, 1000)
      : undefined);
    return [{
      id: typeof raw.id === "string" && raw.id ? raw.id : `timeline-${response.clientTurnId || response.turnId || response.turn_id || "turn"}-${index}`,
      sequence: Number.isFinite(raw.sequence) ? Number(raw.sequence) : index,
      timestamp: typeof raw.timestamp === "string" && raw.timestamp
        ? raw.timestamp
        : isFinalAssistantTimelineEvent(raw) ? "" : fallbackTimestamp,
      kind,
      ...(typeof raw.sessionId === "string" && raw.sessionId ? { sessionId: raw.sessionId.slice(0, 180) } : {}),
      ...(typeof raw.turnId === "string" && raw.turnId ? { turnId: raw.turnId.slice(0, 180) } : {}),
      ...(typeof raw.clientTurnId === "string" && raw.clientTurnId ? { clientTurnId: raw.clientTurnId.slice(0, 240) } : {}),
      payload: {
        ...(typeof payload.label === "string" ? { label: payload.label.slice(0, 160) } : {}),
        ...(summary !== undefined ? { summary } : {}),
        ...(typeof payload.status === "string" ? { status: payload.status.slice(0, 80) } : {}),
        ...(typeof payload.tool === "string" ? { tool: payload.tool.slice(0, 160) } : {}),
        ...(message?.phase ? { phase: message.phase } : typeof payload.phase === "string" ? { phase: payload.phase.slice(0, 80) } : {}),
        ...(typeof payload.messageId === "string" && payload.messageId ? { messageId: payload.messageId.slice(0, 180) } : {}),
        ...(message || authorRole ? { authorRole: message ? "model" : authorRole } : {}),
        ...(typeof payload.actionId === "string" ? { actionId: payload.actionId.slice(0, 96) } : {}),
        ...(payload.detailRef ? { detailRef: payload.detailRef } : {}),
        ...(pagination ? { pagination } : {}),
        ...(captures.length ? { captures } : {}),
        ...(kind === "tool_result" ? timelineWebSearchFields(payload) : {}),
        ...(payload.subagentStatus ? { subagentStatus: payload.subagentStatus } : {}),
        ...(kind === "subagent" && payload.dispatchBatchId ? { dispatchBatchId: payload.dispatchBatchId } : {}),
        ...timelineCallFields(payload),
        ...normalizeSubAgentTimelineMetadata(payload),
      },
    } satisfies ChatTimelineEvent];
  });
  for (const message of publicMessages.values()) {
    if (represented.has(message.id)) continue;
    projected.push({
      id: `public-${message.id}`, sequence: source.length + projected.length,
      timestamp: response.completedAt || "",
      kind: "assistant",
      payload: { summary: message.text, phase: message.phase, messageId: message.id, authorRole: "model" },
    });
  }
  return sortAndDedupeTimelineEvents(projected);
}

/** Merge safe live phases with the server projection by occurrence time, then resequence durably. */
export function mergeRuntimeTimelines(...sources: ChatTimelineEvent[][]): ChatTimelineEvent[] {
  const ordered = sortAndDedupeTimelineEvents(sources.flat());
  return ordered.map((event, sequence) => event.sequence === sequence ? event : { ...event, sequence });
}

function eventTime(item: Extract<ConversationItem, { type: "timeline_event" }>): number {
  return timestampValue(item.event.timestamp || item.createdAt || "");
}

function timelineEventHasOwner(event: ChatTimelineEvent): boolean {
  return Boolean(event.sessionId || event.turnId || event.clientTurnId);
}

function timelineEventBelongsToAgent(
  event: ChatTimelineEvent,
  item: Extract<ConversationItem, { type: "agent" | "streaming" }>,
): boolean {
  if (!timelineEventHasOwner(event)) return true;
  const response = item.type === "agent" ? item.response : undefined;
  const sessionId = (item.type === "streaming" ? item.sessionId : undefined) || response?.sessionId || response?.session_id || "";
  const turnId = (item.type === "streaming" ? item.turnId : undefined) || response?.turnId || response?.turn_id || "";
  const clientTurnId = (item.type === "streaming" ? item.clientTurnId : "") || response?.clientTurnId || "";
  const matchesStreamingClient = item.type === "streaming" && Boolean(clientTurnId && event.clientTurnId === clientTurnId);
  return (!event.sessionId || event.sessionId === sessionId || (!sessionId && matchesStreamingClient))
    && (!event.turnId || event.turnId === turnId || (!turnId && matchesStreamingClient))
    && (!event.clientTurnId || event.clientTurnId === clientTurnId);
}

type Stream = Extract<ConversationItem, { type: "streaming" }>;
const streamProjections = new WeakMap<Stream, { source: Stream; lifecycle: ChatTimelineEvent[] }>();

export function streamingProjection(item: ConversationItem) {
  return item.type === "streaming" ? streamProjections.get(item) : undefined;
}

/** Keep Runtime and registry facts inside their owning turn card. */
export function mergeConversationTimelineItems(
  items: ConversationItem[],
  registryLifecycle: Extract<ConversationItem, { type: "timeline_event" }>[] = [],
  displayCache?: WeakMap<ConversationItem, ConversationItem>,
): ConversationItem[] {
  // The registry can reproject a terminal receipt without mutating its archived revision.
  const lifecycleItems = items.concat(registryLifecycle)
    .map((item, index) => ({ item, index }))
    .filter((entry): entry is { item: Extract<ConversationItem, { type: "timeline_event" }>; index: number } => entry.item.type === "timeline_event");
  const claimedLifecycleIds = new Set<string>();
  const lifecycleByTurnIndex = new Map<number, ChatTimelineEvent[]>();
  const intervals = new Map<number, { start: number; end: number }>();

  // Completed turns have an authoritative bounded interval. An event may be
  // claimed once only, even if corrupted/legacy turn intervals overlap.
  for (const { item: lifecycle } of lifecycleItems) {
    const timestamp = eventTime(lifecycle);
    const candidates: Array<{ index: number; width: number }> = [];
    const exactSubAgentOwners: number[] = [];
    for (const [index, item] of items.entries()) {
      if (item.type !== "agent") continue;
      if (!timelineEventBelongsToAgent(lifecycle.event, item)) continue;
      if (lifecycle.event.kind === "subagent" && (lifecycle.event.turnId || lifecycle.event.clientTurnId)) {
        exactSubAgentOwners.push(index);
      }
      let interval = intervals.get(index);
      if (!interval) {
        interval = { start: Infinity, end: -Infinity };
        for (const event of mergeRuntimeTimelines(materializeRuntimeTimeline(item.response), item.timeline || [])) {
          const time = timestampValue(event.timestamp);
          interval.start = Math.min(interval.start, time);
          interval.end = Math.max(interval.end, time);
        }
        intervals.set(index, interval);
      }
      const { start, end } = interval;
      if (timestamp >= start && timestamp <= end) candidates.push({ index, width: end - start });
    }
    const owner = candidates.sort((left, right) => left.width - right.width || left.index - right.index)[0];
    // Child completion can follow the parent execution receipt but precede
    // the linked continuation. Keep it in the owning execution's process.
    const index = owner?.index ?? (exactSubAgentOwners.length === 1 ? exactSubAgentOwners[0] : undefined);
    if (index === undefined) continue;
    lifecycleByTurnIndex.set(index, [...(lifecycleByTurnIndex.get(index) || []), lifecycle.event]);
    claimedLifecycleIds.add(lifecycle.event.id);
  }

  // While a turn is still active, registry events occur after its latest live
  // event. Attach each to the nearest preceding streaming turn until that turn
  // is replaced by its durable Agent card.
  for (const { item: lifecycle, index: lifecycleIndex } of lifecycleItems) {
    if (claimedLifecycleIds.has(lifecycle.event.id)) continue;
    const exactSubAgentOwner = lifecycle.event.kind === "subagent" && Boolean(lifecycle.event.clientTurnId || lifecycle.event.turnId);
    for (let index = lifecycleIndex - 1; index >= 0; index -= 1) {
      const candidate = items[index];
      if (candidate?.type === "agent" && !exactSubAgentOwner) break;
      if (candidate?.type !== "streaming") continue;
      if (!timelineEventBelongsToAgent(lifecycle.event, candidate)) {
        if (exactSubAgentOwner) continue;
        break;
      }
      const timeline = candidate.timeline || [];
      const start = timeline.length
        ? Math.min(...timeline.map((event) => timestampValue(event.timestamp)))
        : timestampValue(candidate.createdAt || "");
      if (exactSubAgentOwner || eventTime(lifecycle) >= start) {
        lifecycleByTurnIndex.set(index, [...(lifecycleByTurnIndex.get(index) || []), lifecycle.event]);
        claimedLifecycleIds.add(lifecycle.event.id);
      }
      break;
    }
  }

  return items.reduce<ConversationItem[]>((merged, item, index) => {
    if (item.type === "timeline_event") {
      if (!claimedLifecycleIds.has(item.event.id)) merged.push(item);
      return merged;
    }
    const lifecycle = lifecycleByTurnIndex.get(index) || [];
    const cached = !lifecycle.length && displayCache?.get(item);
    if (cached) {
      merged.push(cached);
      return merged;
    }
    if (item.type === "streaming") {
      // The live channel is keyed by the original item, even after a chat refresh.
      if (!lifecycle.length) merged.push(item);
      else {
        const projected = { ...item, timeline: mergeRuntimeTimelines(item.timeline || [], lifecycle) };
        streamProjections.set(projected, { source: item, lifecycle });
        merged.push(projected);
      }
      return merged;
    }
    if (item.type === "agent") {
      const outer = item.timeline || [];
      const legacy = materializeRuntimeTimeline(item.response);
      const timeline = mergeRuntimeTimelines(legacy, outer, lifecycle);
      const projected = timeline.length ? { ...item, response: { ...item.response, timeline }, timeline } : item;
      if (!lifecycle.length) displayCache?.set(item, projected);
      merged.push(projected);
      return merged;
    }
    merged.push(item);
    return merged;
  }, []);
}
