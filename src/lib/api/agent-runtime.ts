import { invoke } from "@tauri-apps/api/core";
import { hasTauriInternals, invokeTauriWithAbort, requestJson } from "./http";
import { AgentTurnDeliveryUnconfirmedError, ApiError } from "./http";
import type { ChatTimelineSource, ChatToolDetailRef, AgentMode, SubAgentRoute, AgentApproval, AgentApprovalExecution, AgentContextUsage, AgentDesktopAction, AgentGoal, AgentGoalBackgroundAcknowledgement, AgentGoalBackgroundState, AgentGoalDelivery, AgentMemory, AgentMessageAttachment, AgentProgress, AgentQuestion, AgentRuntimeContinuation, AgentRuntimeResponse, AgentRuntimeRun, AgentRuntimeRunLedger, AgentTurnResponseRecovery, CompactionRecoveryEntry, RuntimeProviderDetail, DesktopBridgeStatus, DesktopRuntimeSnapshot } from "./types";
import type { ChatTimelineEvent } from "../chat-types";

/** Finite model-turn budget required for unattended/background delivery. */
export const DEFAULT_BACKGROUND_MAX_AGENTIC_TURNS = 25;

export type ChatHistoryEntry = {
  role: "user" | "agent" | "runtime";
  text: string;
  subAgentTaskId?: string;
  clientTurnId?: string;
  authorRole?: "agent_relay" | "goal";
  messageId?: string;
  sourceText?: string;
  handoffAttachments?: AgentMessageAttachment[];
  references?: Array<{ id: string; text: string }>;
};

export type AgentHistoryCompactionPhase =
  | "standalone"
  | "pre_turn"
  | "mid_turn"
  | (string & {});

export type CompactAgentHistoryOptions = {
  history: ChatHistoryEntry[];
  signal?: AbortSignal;
  trigger?: "manual" | "auto";
  phase?: AgentHistoryCompactionPhase;
  sourceDigest?: string;
  language?: string;
  provider?: string;
  model?: string;
  sessionId?: string;
  projectRoot?: string;
  requireNative?: boolean;
  realContextLimit?: number;
};

export type AgentHistoryCompactionRedaction = {
  paths?: number;
  secrets?: number;
  avatarBlueprintIds?: number;
  total?: number;
};

export type AgentHistoryCompactionDetails = {
  schema?: string;
  summary: string;
  entryCount?: number;
  retainedEntryCount?: number;
  sourceDigest?: string;
  summaryDigest?: string;
  clientDigestMatched?: boolean | null;
  fidelity?: "full" | "fitted" | "fallback";
  redaction?: AgentHistoryCompactionRedaction;
  redactions?: AgentHistoryCompactionRedaction;
  trigger?: "manual" | "auto";
  phase?: AgentHistoryCompactionPhase;
  language?: string;
  targetTokens?: number;
  realContextLimit?: number | null;
  estimatedInputTokens?: number;
  /** Provider-reported compact calls, kept separate from current-window usage. */
  providerUsage?: AgentContextUsage;
  attempts?: number;
  providerAttempts?: number;
  failureClass?: string;
  fallbackReason?: string;
  providerError?: RuntimeProviderDetail;
  recovery?: CompactionRecoveryEntry | CompactionRecoveryEntry[];
};

export type CompactAgentHistoryResponse = AgentHistoryCompactionDetails & {
  pressure?: boolean;
  nativeApplied?: boolean;
  beforeTokens?: number;
  afterTokens?: number;
  contextLimit?: number;
  triggerTokens?: number;
  targetAfterTokens?: number;
  status?: "no_content" | "below_threshold";
  ok: boolean;
  provider?: string;
  model?: string;
};

const AGENT_TURN_RECOVERY_POLL_MS = 2000;
const AGENT_TURN_RECOVERY_READ_FAILURE_LIMIT = 3;

export type AgentTurnResponseReader = (
  sessionId: string,
  clientTurnId: string,
  signal?: AbortSignal,
) => Promise<AgentTurnResponseRecovery>;

function isTransportFailure(cause: unknown): boolean {
  if (cause instanceof ApiError) return cause.status === 0 && cause.failureChannel === "hardError";
  const message = cause instanceof Error ? cause.message : typeof cause === "string" ? cause : "";
  // Old desktop builds reported the same local transport failures as strings.
  return /request timed out after\s+\d+(?:\.\d+)?s|vrcforge runtime is not reachable at /i.test(message);
}

function waitForRecoveryPoll(signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) {
    return Promise.reject(new ApiError("Request cancelled.", 0));
  }
  return new Promise((resolve, reject) => {
    let settled = false;
    const timer = globalThis.setTimeout(() => {
      settled = true;
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, AGENT_TURN_RECOVERY_POLL_MS);
    const onAbort = () => {
      if (settled) return;
      settled = true;
      globalThis.clearTimeout(timer);
      signal?.removeEventListener("abort", onAbort);
      reject(new ApiError("Request cancelled.", 0));
    };
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

export async function recoverAgentTurnResponse(
  initialError: unknown,
  sessionId: string,
  clientTurnId: string,
  reader: AgentTurnResponseReader,
  signal?: AbortSignal,
  waitForPoll: (signal?: AbortSignal) => Promise<void> = waitForRecoveryPoll,
): Promise<AgentRuntimeResponse> {
  let accepted = false;
  let readFailures = 0;
  while (true) {
    if (signal?.aborted) {
      throw new ApiError("Request cancelled.", 0);
    }
    let state: AgentTurnResponseRecovery;
    try {
      state = await reader(sessionId, clientTurnId, signal);
      readFailures = 0;
    } catch (cause) {
      if (signal?.aborted) throw new ApiError("Request cancelled.", 0);
      readFailures += 1;
      if (readFailures >= AGENT_TURN_RECOVERY_READ_FAILURE_LIMIT) {
        throw new AgentTurnDeliveryUnconfirmedError(cause instanceof Error ? cause.message : String(cause));
      }
      await waitForPoll(signal);
      continue;
    }
    if (signal?.aborted) {
      throw new ApiError("Request cancelled.", 0);
    }
    if (state.ok !== true || !["running", "completed", "failed", "missing"].includes(state.status)) {
      throw new AgentTurnDeliveryUnconfirmedError("Recovered Agent turn returned an invalid status.");
    }
    if (state.sessionId !== sessionId || state.clientTurnId !== clientTurnId) {
      throw new AgentTurnDeliveryUnconfirmedError("Recovered Agent turn identity did not match the active request.");
    }
    if (state.status === "missing") {
      if (!accepted) throw initialError;
      throw new AgentTurnDeliveryUnconfirmedError(state.error || "Recovered Agent turn disappeared before completion.");
    }
    if (state.status === "failed") {
      throw new ApiError(state.error || "Recovered Agent turn failed.", 0, state);
    }
    if (state.status === "completed") {
      const response = state.response;
      const responseSessionId = response?.sessionId || response?.session_id;
      const responseClientTurnId = response?.clientTurnId;
      if (!response || responseSessionId !== sessionId || responseClientTurnId !== clientTurnId) {
        throw new AgentTurnDeliveryUnconfirmedError("Recovered Agent response identity did not match the active request.");
      }
      return response;
    }
    accepted = true;
    await waitForPoll(signal);
  }
}

function recoveryReader(endpoint: string): AgentTurnResponseReader {
  return (sessionId, clientTurnId, signal) => {
    const encodedSessionId = encodeURIComponent(sessionId);
    const query = `?clientTurnId=${encodeURIComponent(clientTurnId)}`;
    if (hasTauriInternals()) {
      return invokeTauriWithAbort<AgentTurnResponseRecovery>("fetch_agent_turn_response", {
        request: { sessionId, clientTurnId, timeoutMs: 10000 },
      }, signal);
    }
    return requestJson<AgentTurnResponseRecovery>(
      `${endpoint}/api/app/agent/session/${encodedSessionId}${query}`,
      { signal, timeoutMs: 10000, preferTauriIpc: true },
    );
  };
}

/** Read one turn's live execution state; historical ledger events are not liveness. */
export function fetchAgentTurnResponse(
  endpoint: string,
  sessionId: string,
  clientTurnId: string,
  signal?: AbortSignal,
): Promise<AgentTurnResponseRecovery> {
  return recoveryReader(endpoint)(sessionId, clientTurnId, signal);
}

export type AgentRunTimelinePage = {
  ok: boolean;
  run: AgentRuntimeRun | null;
  events: ChatTimelineEvent[];
  nextSequence: number;
  hasMore: boolean;
};

export type AgentRunDetail = { ok: boolean; schema?: string; run: AgentRuntimeRun };

export function fetchAgentRunDetail(
  endpoint: string,
  identity: { sessionId: string; clientTurnId: string; turnId?: string; runId?: string },
  signal?: AbortSignal,
): Promise<AgentRunDetail> {
  const query = new URLSearchParams({ sessionId: identity.sessionId, clientTurnId: identity.clientTurnId });
  if (identity.turnId) query.set("turnId", identity.turnId);
  if (identity.runId) query.set("runId", identity.runId);
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<AgentRunDetail>("fetch_agent_run_detail", { request: identity }, signal);
  }
  return requestJson<AgentRunDetail>(`${endpoint}/api/app/agent/runs/detail?${query}`, { signal });
}

export function fetchChatToolDetail(endpoint: string, ref: ChatToolDetailRef, signal?: AbortSignal) {
  type Detail = { ok: boolean; step: Record<string, unknown> };
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<Detail>("fetch_chat_tool_detail", { request: ref }, signal);
  }
  return requestJson<Detail>(`${endpoint}/api/app/agent/tool-detail`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(ref), signal,
  });
}

/** Read only one exact turn's durable public timeline, starting at the next sequence. */
export function fetchAgentRunTimeline(
  endpoint: string,
  sessionId: string,
  clientTurnId: string,
  afterSequence = 0,
  signal?: AbortSignal,
  source?: ChatTimelineSource,
  turnId?: string,
): Promise<AgentRunTimelinePage> {
  const request = { endpoint, sessionId, clientTurnId, afterSequence, turnId, ...source, limit: 200, timeoutMs: 10000 };
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<AgentRunTimelinePage>("fetch_agent_run_timeline", { request }, signal);
  }
  const query = new URLSearchParams({ sessionId, clientTurnId, afterSequence: String(afterSequence), ...(turnId ? { turnId } : {}), ...source, limit: "200" });
  return requestJson<AgentRunTimelinePage>(`${endpoint}/api/app/agent/runs/timeline?${query}`, { signal, timeoutMs: 10000 });
}

export async function sendAgentMessage(
  endpoint: string,
  message: string,
  sessionId?: string,
  history?: ChatHistoryEntry[],
  agentName?: string,
  options: { agentMode?: AgentMode; subAgentRoute?: SubAgentRoute; planMode?: boolean; signal?: AbortSignal; attachments?: AgentMessageAttachment[]; compactionRecovery?: CompactionRecoveryEntry[]; compactionRecoveryRefs?: Record<string, unknown>[]; chatId?: string; projectPath?: string; projectType?: "general" | "unity"; provider?: string; providerLabel?: string; model?: string; contextLimit?: number; maxAgenticTurns?: number; clientTurnId?: string; goalDeliveryId?: string; computerUseRequested?: boolean; computerUseGrantId?: string; computerUseVisualTheme?: "light" | "dark"; computerUseVisualAccent?: string; followupQueueId?: string; followupLaneId?: string } = {},
): Promise<AgentRuntimeResponse> {
  const request = {
    agentName: agentName || "desktop-agent",
    sessionId: sessionId || undefined,
    chatId: options.chatId || undefined,
    clientTurnId: options.clientTurnId || undefined,
    goalDeliveryId: options.goalDeliveryId || undefined,
    message,
    history: history ?? [],
    attachments: options.attachments ?? [],
    compactionRecovery: options.compactionRecovery ?? [],
    compactionRecoveryRefs: options.compactionRecoveryRefs ?? [],
    projectPath: options.projectPath || undefined,
    projectType: options.projectType || (options.projectPath ? "unity" : "general"),
    provider: options.provider || undefined,
    providerLabel: options.providerLabel || undefined,
    model: options.model || undefined,
    contextLimit: options.contextLimit && options.contextLimit > 0 ? Math.floor(options.contextLimit) : undefined,
    maxAgenticTurns: options.maxAgenticTurns && options.maxAgenticTurns > 0 ? Math.floor(options.maxAgenticTurns) : undefined,
    agentMode: options.agentMode,
    subAgentRoute: options.subAgentRoute,
    planMode: options.planMode === true,
    computerUseRequested: Boolean(options.computerUseRequested),
    computerUseGrantId: options.computerUseGrantId,
    computerUseVisualTheme: options.computerUseVisualTheme,
    computerUseVisualAccent: options.computerUseVisualAccent,
    followupQueueId: options.followupQueueId,
    followupLaneId: options.followupLaneId,
  };
  const send = hasTauriInternals()
    ? invokeTauriWithAbort<AgentRuntimeResponse>("send_agent_message", { request }, options.signal)
    : requestJson<AgentRuntimeResponse>(`${endpoint}/api/app/agent/message`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    signal: options.signal,
    body: JSON.stringify({
      agent_name: request.agentName,
      session_id: request.sessionId || null,
      chatId: request.chatId,
      clientTurnId: request.clientTurnId,
      goalDeliveryId: request.goalDeliveryId,
      message: request.message,
      history: request.history,
      attachments: request.attachments,
      compactionRecovery: request.compactionRecovery,
      compactionRecoveryRefs: request.compactionRecoveryRefs,
      projectPath: request.projectPath,
      projectType: request.projectType,
      provider: request.provider,
      providerLabel: request.providerLabel,
      model: request.model,
      contextLimit: request.contextLimit,
      maxAgenticTurns: request.maxAgenticTurns,
      agentMode: request.agentMode,
      subAgentRoute: request.subAgentRoute,
      planMode: request.planMode,
      computerUseRequested: request.computerUseRequested,
      computerUseGrantId: request.computerUseGrantId,
      computerUseVisualTheme: request.computerUseVisualTheme,
      computerUseVisualAccent: request.computerUseVisualAccent,
      followupQueueId: request.followupQueueId,
      followupLaneId: request.followupLaneId,
    }),
  });
  try {
    return await send;
  } catch (cause) {
    if (!request.sessionId || !request.clientTurnId || options.signal?.aborted || !isTransportFailure(cause)) {
      throw cause;
    }
    return recoverAgentTurnResponse(
      cause,
      request.sessionId,
      request.clientTurnId,
      recoveryReader(endpoint),
      options.signal,
    );
  }
}

export async function issueComputerUseTurnGrant(
  endpoint: string,
  payload: { sessionId?: string; clientTurnId: string; projectRoot?: string },
): Promise<{ ok: boolean; schema?: string; grantId: string }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("issue_computer_use_turn_grant", {
      request: { ...payload, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/computer-use/grants`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    timeoutMs: 30000,
  });
}

export async function fetchAgentRuns(
  endpoint: string,
  params: { limit?: number; sessionId?: string; projectRoot?: string; clientTurnId?: string; scope?: "notifications" } = {},
): Promise<AgentRuntimeRunLedger> {
  const query = new URLSearchParams();
  if (params.limit) {
    query.set("limit", String(params.limit));
  }
  if (params.sessionId) {
    query.set("sessionId", params.sessionId);
  }
  if (params.projectRoot) {
    query.set("projectRoot", params.projectRoot);
  }
  if (params.clientTurnId) {
    query.set("clientTurnId", params.clientTurnId);
  }
  if (params.scope) {
    query.set("scope", params.scope);
  }
  const suffix = query.toString() ? `?${query.toString()}` : "";
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<AgentRuntimeRunLedger>("fetch_agent_runs", {
      request: { ...params, timeoutMs: 30000 },
    });
  }
  return requestJson<AgentRuntimeRunLedger>(`${endpoint}/api/app/agent/runs${suffix}`, { preferTauriIpc: true });
}

export async function requestAgentRunCancel(
  endpoint: string,
  payload: { sessionId?: string; turnId?: string; clientTurnId?: string; reason?: string },
): Promise<{
  ok: boolean;
  status?: string;
  event?: AgentRuntimeRun;
  dispatchStopped?: boolean;
  alreadyTerminal?: boolean;
  sessionId?: string;
  turnId?: string;
  clientTurnId?: string;
  cancelledSubAgentTaskIds?: string[];
  unityWriteMayHaveExecuted?: boolean;
}> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("request_agent_run_cancel", { request: { ...payload, timeoutMs: 30000 } });
  }
  return requestJson(`${endpoint}/api/app/agent/runs/cancel`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    timeoutMs: 30000,
  });
}

export async function recordAgentRunQueued(
  endpoint: string,
  payload: {
    sessionId?: string;
    laneId?: string;
    clientTurnId: string;
    targetClientTurnId?: string;
    agentMode?: AgentMode;
    subAgentRoute?: SubAgentRoute;
    planMode?: boolean;
    message?: string;
    attachments?: AgentMessageAttachment[];
    provider?: string;
    providerLabel?: string;
    model?: string;
    projectPath?: string;
    projectRoot?: string;
    projectType?: "general" | "unity";
  },
): Promise<{
  ok: boolean;
  accepted?: boolean;
  mode?: "steer" | "followup";
  reason?: string;
  status?: string;
  queueId?: string;
  sequence?: number;
  deduped?: boolean;
  event?: AgentRuntimeRun;
}> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("record_agent_run_queued", { request: { ...payload, timeoutMs: 30000 } });
  }
  return requestJson(`${endpoint}/api/app/agent/runs/queue`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    timeoutMs: 30000,
  });
}

export type AgentRuntimeFollowup = {
  agentMode?: AgentMode;
  subAgentRoute?: SubAgentRoute;
  queueId: string;
  sequence: number;
  sessionId: string;
  clientTurnId: string;
  targetClientTurnId?: string;
  questionId?: string;
  continuationSource?: string;
  message: string;
  attachments?: AgentMessageAttachment[];
  status: string;
  runtimeSessionId?: string;
  provider?: string;
  providerLabel?: string;
  model?: string;
  projectPath?: string;
  projectRoot?: string;
  projectType?: "general" | "unity";
  planMode?: boolean;
};

export async function listAgentRunFollowups(
  endpoint: string,
  options: { sessionId?: string; includeTerminal?: boolean } = {},
): Promise<{ ok: boolean; items: AgentRuntimeFollowup[] }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("list_agent_run_followups", {
      request: { ...options, includeTerminal: options.includeTerminal === true, timeoutMs: 30000 },
    });
  }
  const query = new URLSearchParams({ includeTerminal: String(options.includeTerminal === true) });
  if (options.sessionId?.trim()) query.set("sessionId", options.sessionId.trim());
  return requestJson(`${endpoint}/api/app/agent/runs/queue?${query.toString()}`, { timeoutMs: 30000 });
}

export async function cancelAgentRunFollowup(
  endpoint: string,
  queueId: string,
  payload: { sessionId: string; claimToken?: string },
): Promise<{ ok: boolean; queueId: string; status: string }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("cancel_agent_run_followup", { request: { queueId, ...payload, timeoutMs: 30000 } });
  }
  return requestJson(`${endpoint}/api/app/agent/runs/queue/${encodeURIComponent(queueId)}/cancel`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    timeoutMs: 30000,
  });
}


export async function fetchAgentDesktopActions(
  endpoint: string,
  params: { limit?: number; sessionId?: string; projectRoot?: string; activeOnly?: boolean } = {},
): Promise<{ ok: boolean; schema?: string; actions: AgentDesktopAction[]; count: number; activeActions?: AgentDesktopAction[]; activeCount?: number }> {
  const query = new URLSearchParams();
  if (params.limit) {
    query.set("limit", String(params.limit));
  }
  if (params.sessionId) {
    query.set("sessionId", params.sessionId);
  }
  if (params.projectRoot) {
    query.set("projectRoot", params.projectRoot);
  }
  if (params.activeOnly) {
    query.set("activeOnly", "true");
  }
  const suffix = query.toString() ? `?${query.toString()}` : "";
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("fetch_agent_desktop_actions", {
      request: { ...params, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/desktop-actions${suffix}`, { preferTauriIpc: true });
}

export async function fetchActiveAgentDesktopActions(
  endpoint: string,
): Promise<{ ok: boolean; schema?: string; actions: AgentDesktopAction[]; count: number }> {
  return fetchAgentDesktopActions(endpoint, { limit: 8, activeOnly: true });
}

export async function requestAgentDesktopAction(
  endpoint: string,
  payload: { action: string; prompt?: string; sessionId?: string; clientTurnId?: string; projectPath?: string; projectRoot?: string; params?: Record<string, unknown> },
): Promise<{ ok: boolean; schema?: string; status?: string; action?: string; event?: AgentDesktopAction; result?: unknown; error?: string }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("request_agent_desktop_action", {
      request: { body: payload, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/desktop-actions`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    timeoutMs: 60000,
  });
}

export async function cancelAgentDesktopAction(
  endpoint: string,
  actionId: string,
  reason = "User requested cancellation.",
): Promise<{ ok: boolean; schema?: string; status?: string; action?: AgentDesktopAction; idempotent?: boolean }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("cancel_agent_desktop_action", {
      request: { id: actionId, body: { reason }, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/desktop-actions/${encodeURIComponent(actionId)}/cancel`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ reason }),
    timeoutMs: 30000,
  });
}

export async function fetchDesktopBridgeStatus(endpoint: string): Promise<DesktopBridgeStatus> {
  return requestJson<DesktopBridgeStatus>(`${endpoint}/api/app/agent/desktop-bridge`, { preferTauriIpc: true, timeoutMs: 15000 });
}

export async function fetchAgentGoals(
  endpoint: string,
  params: { limit?: number; sessionId?: string; projectRoot?: string } = {},
): Promise<{ ok: boolean; schema?: string; goals: AgentGoal[]; count: number }> {
  const query = new URLSearchParams();
  if (params.limit) {
    query.set("limit", String(params.limit));
  }
  if (params.sessionId) {
    query.set("sessionId", params.sessionId);
  }
  if (params.projectRoot) {
    query.set("projectRoot", params.projectRoot);
  }
  const suffix = query.toString() ? `?${query.toString()}` : "";
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("fetch_agent_goals", {
      request: { ...params, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/goals${suffix}`, { preferTauriIpc: true });
}

export async function createAgentGoal(
  endpoint: string,
  payload: {
    title?: string;
    goal?: string;
    summary?: string;
    wakeAt?: string;
    wakeEveryMinutes?: number;
    sessionId?: string;
    chatId?: string;
    projectPath?: string;
    projectRoot?: string;
  },
): Promise<{ ok: boolean; goal: AgentGoal }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("create_agent_goal", {
      request: { body: payload, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/goals`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function updateAgentGoal(
  endpoint: string,
  goalId: string,
  payload: { status: string; summary?: string; note?: string; wakeAt?: string; wakeEveryMinutes?: number; sessionId?: string; chatId?: string; projectRoot?: string },
): Promise<{ ok: boolean; goal: AgentGoal }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("update_agent_goal", {
      request: { id: goalId, body: payload, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/goals/${encodeURIComponent(goalId)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function fetchDueAgentGoals(
  endpoint: string,
  params: { limit?: number; sessionId?: string; projectRoot?: string } = {},
): Promise<{ ok: boolean; schema?: string; now?: string; goals: AgentGoal[]; count: number }> {
  const query = new URLSearchParams();
  if (params.limit) {
    query.set("limit", String(params.limit));
  }
  if (params.sessionId) {
    query.set("sessionId", params.sessionId);
  }
  if (params.projectRoot) {
    query.set("projectRoot", params.projectRoot);
  }
  const suffix = query.toString() ? `?${query.toString()}` : "";
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("fetch_due_agent_goals", {
      request: { ...params, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/goals/due${suffix}`, { preferTauriIpc: true });
}

export async function wakeAgentGoal(
  endpoint: string,
  goalId: string,
  payload: { sessionId?: string; chatId?: string; projectRoot?: string } = {},
): Promise<{ ok: boolean; goal: AgentGoal; delivery: AgentGoalDelivery; resumePrompt?: string }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("wake_agent_goal", {
      request: { id: goalId, body: payload, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/goals/${encodeURIComponent(goalId)}/wake`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function bindAgentGoalOwner(
  endpoint: string,
  goalId: string,
  payload: { chatId: string; sessionId?: string; projectRoot?: string },
): Promise<{ ok: boolean; goal: AgentGoal }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("bind_agent_goal_owner", {
      request: { id: goalId, body: payload, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/goals/${encodeURIComponent(goalId)}/bind-owner`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function fetchRecoverableAgentGoalDeliveries(
  endpoint: string,
  params: { limit?: number; chatId?: string } = {},
): Promise<{ ok: boolean; schema?: string; deliveries: AgentGoalDelivery[]; count: number }> {
  const query = new URLSearchParams();
  if (params.limit) {
    query.set("limit", String(params.limit));
  }
  if (params.chatId) {
    query.set("chatId", params.chatId);
  }
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("fetch_recoverable_agent_goal_deliveries", {
      request: { ...params, timeoutMs: 30000 },
    });
  }
  const suffix = query.toString() ? `?${query.toString()}` : "";
  return requestJson(`${endpoint}/api/app/agent/goals/deliveries/recoverable${suffix}`, {
    timeoutMs: 30000,
  });
}

export async function materializeAgentGoalDelivery(
  endpoint: string,
  deliveryId: string,
  payload: { chatId: string; expectedRevision?: number },
): Promise<{ ok: boolean; schema?: string; delivery: AgentGoalDelivery }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("materialize_agent_goal_delivery", {
      request: { id: deliveryId, body: payload, timeoutMs: 60000 },
    });
  }
  return requestJson(
    `${endpoint}/api/app/agent/goals/deliveries/${encodeURIComponent(deliveryId)}/materialized`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
}

export async function deferAgentGoalDelivery(
  endpoint: string,
  deliveryId: string,
  payload: { expectedRevision?: number } = {},
): Promise<{ ok: boolean; schema?: string; delivery: AgentGoalDelivery }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("defer_agent_goal_delivery", {
      request: { id: deliveryId, body: payload, timeoutMs: 30000 },
    });
  }
  return requestJson(
    `${endpoint}/api/app/agent/goals/deliveries/${encodeURIComponent(deliveryId)}/defer`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      timeoutMs: 30000,
    },
  );
}

export async function fetchAgentGoalBackgroundState(
  endpoint: string,
  chatId = "",
): Promise<AgentGoalBackgroundState> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("fetch_agent_goal_background_state", {
      request: { chatId, timeoutMs: 30000 },
    });
  }
  const query = chatId ? `?chatId=${encodeURIComponent(chatId)}` : "";
  return requestJson(`${endpoint}/api/app/agent/goals/background${query}`, { timeoutMs: 30000 });
}

export async function acknowledgeAgentGoalBackgroundState(
  endpoint: string,
  payload: {
    chatId: string;
    kind: "recap" | "toast" | "provider";
    deliveries: AgentGoalBackgroundAcknowledgement[];
  },
): Promise<AgentGoalBackgroundState> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("acknowledge_agent_goal_background_state", {
      request: { body: payload, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/goals/background/ack`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    timeoutMs: 30000,
  });
}

export async function fetchAgentProgress(
  endpoint: string,
  params: { limit?: number; sessionId?: string; projectRoot?: string } = {},
): Promise<{ ok: boolean; schema?: string; items: AgentProgress[]; count: number }> {
  const query = new URLSearchParams();
  if (params.limit) {
    query.set("limit", String(params.limit));
  }
  if (params.sessionId) {
    query.set("sessionId", params.sessionId);
  }
  if (params.projectRoot) {
    query.set("projectRoot", params.projectRoot);
  }
  const suffix = query.toString() ? `?${query.toString()}` : "";
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("fetch_agent_progress", {
      request: { ...params, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/progress${suffix}`, { preferTauriIpc: true });
}

export async function replaceAgentProgress(
  endpoint: string,
  payload: { items?: Array<Partial<AgentProgress> & { step?: string; content?: string }>; plan?: Array<Partial<AgentProgress> & { step?: string; content?: string }>; sessionId?: string; projectPath?: string; projectRoot?: string },
): Promise<{ ok: boolean; schema?: string; items: AgentProgress[]; count: number }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("replace_agent_progress", {
      request: { body: payload, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/progress/replace`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function createAgentProgress(
  endpoint: string,
  payload: Partial<AgentProgress> & { step?: string; content?: string; sessionId?: string; projectPath?: string; projectRoot?: string },
): Promise<{ ok: boolean; progress: AgentProgress }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("create_agent_progress", {
      request: { body: payload, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/progress`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function updateAgentProgress(
  endpoint: string,
  progressId: string,
  payload: Partial<AgentProgress> & { description?: string; sessionId?: string; projectRoot?: string },
): Promise<{ ok: boolean; progress: AgentProgress }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("update_agent_progress", {
      request: { id: progressId, body: payload, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/progress/${encodeURIComponent(progressId)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function deleteAgentProgress(
  endpoint: string,
  progressId: string,
  payload: { sessionId?: string; projectRoot?: string } = {},
): Promise<{ ok: boolean; progress: AgentProgress }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("delete_agent_progress", {
      request: { id: progressId, body: payload, timeoutMs: 60000 },
    });
  }
  const query = new URLSearchParams();
  if (payload.sessionId) {
    query.set("sessionId", payload.sessionId);
  }
  if (payload.projectRoot) {
    query.set("projectRoot", payload.projectRoot);
  }
  const suffix = query.toString() ? `?${query.toString()}` : "";
  return requestJson(`${endpoint}/api/app/agent/progress/${encodeURIComponent(progressId)}${suffix}`, {
    method: "DELETE",
  });
}

export async function fetchAgentQuestions(
  endpoint: string,
  params: { limit?: number; questionId?: string; sessionId?: string; projectRoot?: string; includeAnswered?: boolean; activeOnly?: boolean } = {},
): Promise<{ ok: boolean; schema?: string; questions: AgentQuestion[]; count: number }> {
  const query = new URLSearchParams();
  if (params.questionId) query.set("questionId", params.questionId);
  if (params.limit) {
    query.set("limit", String(params.limit));
  }
  if (params.sessionId) {
    query.set("sessionId", params.sessionId);
  }
  if (params.projectRoot) {
    query.set("projectRoot", params.projectRoot);
  }
  if (params.includeAnswered) {
    query.set("includeAnswered", "true");
  }
  if (params.activeOnly) {
    query.set("activeOnly", "true");
  }
  const suffix = query.toString() ? `?${query.toString()}` : "";
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("fetch_agent_questions", {
      request: { ...params, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/questions${suffix}`, { preferTauriIpc: true });
}

export async function createAgentQuestion(
  endpoint: string,
  payload: { header?: string; question?: string; prompt?: string; options?: unknown[]; choices?: unknown[]; owner?: string; sessionId?: string; projectPath?: string; projectRoot?: string },
): Promise<{ ok: boolean; question: AgentQuestion }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("create_agent_question", {
      request: { body: payload, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/questions`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function answerAgentQuestion(
  endpoint: string,
  questionId: string,
  payload: { answer?: string; value?: string; optionId?: string; selectedOptionId?: string; attachments?: AgentMessageAttachment[]; sessionId?: string; projectRoot?: string },
): Promise<{ ok: boolean; question: AgentQuestion; runtimeContinuation?: AgentRuntimeContinuation }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("answer_agent_question", {
      request: { id: questionId, body: payload, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/questions/${encodeURIComponent(questionId)}/answer`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function fetchAgentMemory(
  endpoint: string,
  params: { limit?: number; projectRoot?: string; scope?: string } = {},
): Promise<{ ok: boolean; schema?: string; memories: AgentMemory[]; count: number }> {
  const query = new URLSearchParams();
  if (params.limit) {
    query.set("limit", String(params.limit));
  }
  if (params.projectRoot) {
    query.set("projectRoot", params.projectRoot);
  }
  if (params.scope) {
    query.set("scope", params.scope);
  }
  const suffix = query.toString() ? `?${query.toString()}` : "";
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("fetch_agent_memory", {
      request: { ...params, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/memory${suffix}`, { preferTauriIpc: true });
}

export async function createAgentMemory(
  endpoint: string,
  payload: { text?: string; content?: string; scope?: string; kind?: string; source?: string; projectPath?: string; projectRoot?: string },
): Promise<{ ok: boolean; memory: AgentMemory }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("create_agent_memory", {
      request: { body: payload, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/memory`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function deleteAgentMemory(
  endpoint: string,
  memoryId: string,
  payload: { reason?: string } = {},
): Promise<{ ok: boolean; memory: AgentMemory }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("delete_agent_memory", {
      request: { id: memoryId, body: payload, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/memory/${encodeURIComponent(memoryId)}`, {
    method: "DELETE",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function clearAgentMemory(
  endpoint: string,
  payload: { scope: "user" | "project"; reason?: string; projectRoot?: string },
): Promise<{ ok: boolean; cleared: number }> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("clear_agent_memory", {
      request: { body: payload, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/memory/clear`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function compactAgentHistory(
  endpoint: string,
  history: ChatHistoryEntry[],
  signal?: AbortSignal,
): Promise<CompactAgentHistoryResponse>;
export function compactAgentHistory(
  endpoint: string,
  options: CompactAgentHistoryOptions,
): Promise<CompactAgentHistoryResponse>;
export async function compactAgentHistory(
  endpoint: string,
  historyOrOptions: ChatHistoryEntry[] | CompactAgentHistoryOptions,
  signal?: AbortSignal,
): Promise<CompactAgentHistoryResponse> {
  const options: CompactAgentHistoryOptions = Array.isArray(historyOrOptions)
    ? { history: historyOrOptions, signal }
    : historyOrOptions;
  const { signal: requestSignal, ...body } = options;
  if (hasTauriInternals()) {
    return invokeTauriWithAbort<CompactAgentHistoryResponse>("compact_agent_history", {
      request: { body, timeoutMs: 120000 },
    }, requestSignal);
  }
  return requestJson<CompactAgentHistoryResponse>(`${endpoint}/api/app/agent/compact`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal: requestSignal,
    timeoutMs: 120000,
  });
}

export async function approveAgentApproval(
  endpoint: string,
  approvalId: string,
  scope: { expectedProjectRoot?: string; globalOnly?: boolean; allowFutureCategory?: boolean } = {},
): Promise<{
  ok: boolean;
  approval?: AgentApproval;
  execution?: AgentApprovalExecution;
  desktopAction?: AgentDesktopAction;
  continuation?: AgentRuntimeResponse;
  continuationError?: string;
}> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("approve_agent_approval", {
      request: { approvalId, ...scope, timeoutMs: 180000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/approvals/${encodeURIComponent(approvalId)}/approve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(scope),
    timeoutMs: 180000,
  });
}

export async function fetchDesktopRuntimeSnapshot(
  endpoint: string,
  params: { sessionId?: string; projectRoot?: string; includePatch?: boolean; globalOnly?: boolean } = {},
): Promise<DesktopRuntimeSnapshot> {
  if (hasTauriInternals()) {
    return invoke<DesktopRuntimeSnapshot>("desktop_runtime_snapshot", {
      request: {
        sessionId: params.sessionId,
        projectRoot: params.projectRoot,
        includePatch: params.includePatch,
        globalOnly: params.globalOnly,
        timeoutMs: 30000,
      },
    });
  }
  const query = new URLSearchParams();
  if (params.sessionId) {
    query.set("sessionId", params.sessionId);
  }
  if (params.projectRoot) {
    query.set("projectRoot", params.projectRoot);
  }
  if (params.includePatch) {
    query.set("includePatch", "true");
  }
  if (params.globalOnly) {
    query.set("globalOnly", "true");
  }
  const suffix = query.toString() ? `?${query.toString()}` : "";
  return requestJson<DesktopRuntimeSnapshot>(`${endpoint}/api/app/runtime/snapshot${suffix}`);
}

export async function fetchAgentApprovals(
  endpoint: string,
  params: { projectRoot?: string; globalOnly?: boolean } = {},
): Promise<{ ok: boolean; approvals: AgentApproval[]; count: number }> {
  const query = new URLSearchParams();
  if (params.projectRoot) {
    query.set("projectRoot", params.projectRoot);
  }
  if (params.globalOnly) {
    query.set("globalOnly", "1");
  }
  const suffix = query.toString() ? `?${query.toString()}` : "";
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("fetch_agent_approvals", {
      request: { ...params, timeoutMs: 30000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/approvals${suffix}`, { preferTauriIpc: true });
}

export async function rejectAgentApproval(
  endpoint: string,
  approvalId: string,
  scope: { expectedProjectRoot?: string; globalOnly?: boolean } = {},
): Promise<{
  ok: boolean;
  approval?: AgentApproval;
  message?: string;
  continuation?: AgentRuntimeResponse;
  continuationError?: string;
}> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("reject_agent_approval", {
      request: { approvalId, ...scope, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/approvals/${encodeURIComponent(approvalId)}/reject`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(scope),
    timeoutMs: 60000,
  });
}

export async function requestApprovalRevision(
  endpoint: string,
  approvalId: string,
  payload: { reason: string; denyReasonCode?: string; note?: string; expectedProjectRoot?: string; globalOnly?: boolean },
): Promise<{
  ok: boolean;
  approval?: AgentApproval;
  message?: string;
  continuation?: AgentRuntimeResponse;
  continuationError?: string;
}> {
  if (hasTauriInternals()) {
    return invokeTauriWithAbort("request_approval_revision", {
      request: { approvalId, ...payload, timeoutMs: 60000 },
    });
  }
  return requestJson(`${endpoint}/api/app/agent/approvals/${encodeURIComponent(approvalId)}/revision`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    timeoutMs: 60000,
  });
}
