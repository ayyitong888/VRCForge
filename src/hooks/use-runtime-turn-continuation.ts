import { activeTurn, changesTurnContext, publishRuntimeTurnDelta } from "../lib/live-chat-turn";
import { useCallback, useEffect, useMemo, useRef } from "react";
import type { AgentQuestion, AgentRuntimeResponse, AgentRuntimeRun } from "../lib/api";
import { steerConsumptionOwner, type ChatThread, type ConversationItem } from "../lib/chat-types";
import { runtimeReplyItemId } from "../lib/chat-unread";
import type { AgentRuntimeDeltaEvent } from "../lib/chat-streaming";
import { applyAgentRuntimeDeltaToStreamingItem, elapsedSecondsFromTimeline, normalizeRuntimeOutputTruncation, normalizeRuntimePauseStatus } from "../lib/chat-streaming";
import { chatTurnFields, materializeRuntimeTimeline, mergeRuntimeTimelines } from "../lib/chat-timeline-presentation";
import { coalesceRuntimeTurnStreams, isExternalRuntimeStream, QUESTION_CONTINUATION_STREAM_PREFIX } from "../lib/runtime-stream-owner";

import { questionContinuationOwner } from "../lib/runtime-scope";
import { runtimeParentOwner, runtimeTurnLineage } from "../lib/runtime-turn-lineage";
import type { RuntimeTurnLineage } from "../lib/api/types";
import { isInterruptedRuntimeTurn } from "../lib/runtime-run-status";
import { applyContextPressureReceipt } from "../lib/chat-compaction-state";

export { RUNTIME_ACTIVITY_STREAM_PREFIX } from "../lib/runtime-stream-owner";

const RUNTIME_TURN_EVENT_SCHEMA = "vrcforge.runtime_turn_event.v1";
const RUNTIME_CONTINUATION_SOURCES = new Set(["approval_finished", "approval_revision_requested", "shell_process_finished", "sub_agent_waiting", "sub_agent_finished", "question_answered", "foreground_completed", "foreground_interrupted"]);
const MAX_DELIVERED_CONTINUATIONS = 512;
const PLANNER_FAILURE_RETRY_ATTEMPTS_LIMIT = 100;
const SAFE_IDENTIFIER = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$/;

function elapsedSecondsForMergedTurn(
  timeline: Array<{ timestamp?: string }> | undefined,
  startedAt?: string,
  completedAt?: string,
): number | undefined {
  return elapsedSecondsFromTimeline([
    ...(startedAt ? [{ timestamp: startedAt }] : []),
    ...(timeline || []),
    ...(completedAt ? [{ timestamp: completedAt }] : []),
  ]);
}

type PlannerFailure = NonNullable<AgentRuntimeResponse["plan"]["plannerFailure"]>;

function safePlannerIdentifier(value: unknown): string | undefined {
  return typeof value === "string" && SAFE_IDENTIFIER.test(value) ? value : undefined;
}

function plannerFailureRecord(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : undefined;
}

function sanitizePlannerFailure(value: unknown): PlannerFailure | undefined {
  const source = plannerFailureRecord(value);
  if (!source) return undefined;
  const result: PlannerFailure = {};
  for (const key of ["code", "phase", "transportPhase"] as const) {
    const identifier = safePlannerIdentifier(source[key]);
    if (identifier) result[key] = identifier;
  }
  if (typeof source.retryable === "boolean") result.retryable = source.retryable;
  if (Number.isInteger(source.retryAttempts)
    && typeof source.retryAttempts === "number"
    && source.retryAttempts >= 0
    && source.retryAttempts <= PLANNER_FAILURE_RETRY_ATTEMPTS_LIMIT) {
    result.retryAttempts = source.retryAttempts;
  }
  if (source.retryDecision === "NO_MORE_RETRY" || source.retryDecision === "CANCELLED") {
    result.retryDecision = source.retryDecision;
  }
  const providerSource = plannerFailureRecord(source.providerError);
  if (providerSource) {
    const providerError: NonNullable<PlannerFailure["providerError"]> = {};
    for (const key of ["type", "code"] as const) {
      const identifier = safePlannerIdentifier(providerSource[key]);
      if (identifier) providerError[key] = identifier;
    }
    if (Number.isInteger(providerSource.statusCode)
      && typeof providerSource.statusCode === "number"
      && providerSource.statusCode >= 100
      && providerSource.statusCode <= 599) {
      providerError.statusCode = providerSource.statusCode;
    }
    if (typeof providerSource.streamStarted === "boolean") {
      providerError.streamStarted = providerSource.streamStarted;
    }
    if (Object.keys(providerError).length > 0) result.providerError = providerError;
  }
  return Object.keys(result).length > 0 ? result : undefined;
}

export type RuntimeTurnEvent = RuntimeTurnLineage & {
  schema?: string;
  displayTurn?: boolean;
  /** Local delivery adapter for an exact HTTP response with its own save semantics. */
  fromDisplayResponse?: true;
  ok?: boolean;
  status?: string;
  dispatchStopped?: boolean;
  unityWriteMayHaveExecuted?: boolean;
  sessionId?: string;
  turnId?: string;
  clientTurnId?: string;
  startedAt?: string;
  completedAt?: string;
  updatedAt?: string;
  model?: string;
  consumedSteerInputIds?: string[];
  contextUsage?: AgentRuntimeResponse["contextUsage"];
  contextCompaction?: AgentRuntimeResponse["contextCompaction"];
  memoryUsage?: AgentRuntimeResponse["memoryUsage"];
  plan?: {
    summary?: string;
    reply?: string;
    planner?: string;
    nextStep?: string;
    reason?: string;
    pauseStatus?: AgentRuntimeResponse["plan"]["pauseStatus"];
    outputTruncation?: AgentRuntimeResponse["plan"]["outputTruncation"];
    businessStatus?: AgentRuntimeResponse["plan"]["businessStatus"];
    hardError?: AgentRuntimeResponse["plan"]["hardError"];
    publicMessages?: Array<{
      id: string;
      text: string;
      phase?: "commentary" | "final_answer";
    }>;
    plannerFailure?: AgentRuntimeResponse["plan"]["plannerFailure"];
    unresolvedArgumentValidation?: AgentRuntimeResponse["plan"]["unresolvedArgumentValidation"];
    taskCompletion?: Record<string, unknown>;
    completionGate?: AgentRuntimeResponse["plan"]["completionGate"];
  };
  timeline?: AgentRuntimeResponse["timeline"];
  timelineTruncated?: boolean;
};

export function questionContinuationDisplay(
  question: Pick<AgentQuestion, "status" | "runtimeContinuation">,
): "pending" | "active" | "settled" {
  const continuation = String(question.runtimeContinuation?.status || "").toLowerCase();
  if (["queued", "running", "claimed", "cancelling"].includes(continuation)
    && (question.runtimeContinuation?.clientTurnId || question.runtimeContinuation?.turnId)) return "active";
  return String(question.status || "pending").toLowerCase() === "pending" ? "pending" : "settled";
}

export function questionContinuationCancelTarget(
  question: Pick<AgentQuestion, "sessionId" | "runtimeContinuation">,
): { sessionId?: string; turnId?: string; clientTurnId?: string } | null {
  const continuation = question.runtimeContinuation;
  if (!continuation?.turnId && !continuation?.clientTurnId) return null;
  return {
    sessionId: continuation.sessionId || question.sessionId,
    turnId: continuation.turnId,
    clientTurnId: continuation.clientTurnId,
  };
}

export function questionContinuationStatus(raw: string, nextStep = ""): string {
  if (["cancelled", "canceled"].includes(raw) || ["cancelled", "stopped"].includes(nextStep)) return "cancelled";
  if (["cancel_requested", "cancelling"].includes(raw) || nextStep === "cancel_requested") return "cancelling";
  if (["failed", "denied", "interrupted"].includes(raw) || nextStep.includes("failed") || nextStep === "error") return "failed";
  if (raw === "blocked" || ["pending_approval", "pending_verification", "needs_user_action", "paused"].includes(nextStep)) return "blocked";
  if (["done", "completed"].includes(nextStep)) return "completed";
  if (["running", "claimed", "waiting_for_model", "waiting_for_tool"].includes(raw)) return "running";
  return raw === "completed" ? "delivered" : raw;
}

const TERMINAL_QUESTION_CONTINUATION_STATUSES = new Set([
  "cancelled",
  "canceled",
  "completed",
  "delivered",
  "failed",
  "denied",
  "interrupted",
  "blocked",
  "settled_without_dispatch",
]);
const ACTIVE_RUN_OVERRIDE_STATUSES = new Set([
  "running",
  "starting",
  "queued",
  "claimed",
  "cancelling",
  "cancel_requested",
  "waiting_for_model",
  "waiting_for_tool",
]);

export function projectAgentQuestionContinuation(
  question: AgentQuestion,
  runs: AgentRuntimeRun[],
): AgentQuestion {
  const topStatus = String(question.runtimeContinuationStatus || "").toLowerCase();
  const localStatus = String(question.runtimeContinuation?.status || "").toLowerCase();
  const raw = topStatus || localStatus;
  if (!raw) return question;
  if (raw === "settled_without_dispatch") {
    return {
      ...question,
      runtimeContinuation: { questionId: question.questionId, sessionId: question.sessionId, status: raw },
    };
  }
  const revision = question.questionFeedbackRevision || 0;
  const feedback = question.kind === "visual_checkpoint" && revision > 0 ? `:feedback:${revision}` : "";
  const marker = `:question:${question.questionId}${feedback}`;
  const targetClientTurnId = question.runtimeContinuation?.clientTurnId || question.runtimeContinuationClientTurnId;
  const targetTurnId = question.runtimeContinuation?.turnId || question.runtimeContinuationTurnId;
  const run = runs.find((candidate) => candidate.sessionId === question.sessionId
    && (targetClientTurnId ? candidate.clientTurnId === targetClientTurnId && (!targetTurnId || candidate.turnId === targetTurnId)
      : targetTurnId ? candidate.turnId === targetTurnId
        : String(candidate.clientTurnId || "").endsWith(marker)));
  const runStatus = String(run?.status || "").toLowerCase();
  const nextStep = String(run?.nextStep || "").toLowerCase();
  let status: string;
  if (run?.dispatchStopped && (!runStatus || ACTIVE_RUN_OVERRIDE_STATUSES.has(runStatus))) {
    status = "cancelled";
  } else if (localStatus === "cancelling" && runStatus === "running") {
    status = "cancelling";
  } else if (
    TERMINAL_QUESTION_CONTINUATION_STATUSES.has(localStatus)
    && question.runtimeContinuation?.turnId
    && (!run?.turnId || run.turnId === question.runtimeContinuation.turnId)
    && ACTIVE_RUN_OVERRIDE_STATUSES.has(runStatus)
  ) {
    status = questionContinuationStatus(localStatus);
  } else {
    status = questionContinuationStatus(runStatus || raw, nextStep);
  }
  return {
    ...question,
    runtimeContinuation: {
      ...question.runtimeContinuation,
      questionId: question.questionId,
      status,
      sessionId: question.sessionId,
      turnId: run?.turnId || targetTurnId,
      clientTurnId: run?.clientTurnId || targetClientTurnId,
    },
  };
}

const ACTIVE_QUESTION_CONTINUATION_STATUSES = new Set(["running", "queued", "cancelling"]);

export function runtimeContinuationKey(sessionId: string, turnId: string): string {
  return JSON.stringify([sessionId, turnId]);
}

/** Project only server-confirmed active question continuations into their owning chat. */
export function projectQuestionContinuationActivity(
  chat: ChatThread,
  questions: AgentQuestion[],
  runs: AgentRuntimeRun[],
  settledContinuationKeys: ReadonlySet<string> = new Set(),
): ChatThread {
  const active = new Map<string, Extract<ConversationItem, { type: "streaming" }>>();
  for (const source of questions) {
    const sessionId = source.runtimeContinuation?.sessionId || source.sessionId || "";
    if (!sessionId || sessionId !== chat.sessionId) continue;
    const question = projectAgentQuestionContinuation(source, runs);
    const continuation = question.runtimeContinuation;
    const status = String(continuation?.status || "").toLowerCase();
    const clientTurnId = String(continuation?.clientTurnId || "").trim();
    if (!clientTurnId || !ACTIVE_QUESTION_CONTINUATION_STATUSES.has(status)) continue;
    const turnSessionId = continuation?.sessionId || question.sessionId;
    if (turnSessionId !== chat.sessionId
      || settledContinuationKeys.has(runtimeContinuationKey(chat.sessionId, clientTurnId))) continue;
    chat = coalesceRuntimeTurnStreams(chat, clientTurnId);
    const prior = chat.items.find((candidate) => candidate.type === "streaming" && candidate.clientTurnId === clientTurnId);
    const id = prior?.id || `${QUESTION_CONTINUATION_STREAM_PREFIX}${clientTurnId}`;
    const run = runs.find((candidate) => candidate.sessionId === chat.sessionId && candidate.clientTurnId === clientTurnId);
    if (run?.dispatchStopped) continue;
    active.set(id, {
      id,
      type: "streaming",
      clientTurnId,
      sessionId,
      turnId: continuation?.turnId,
      ...runtimeTurnLineage(run || {}),
      text: "",
      phase: undefined,
      // Only a ledger-backed runtime_turn_started timestamp represents this
      // continuation's start; createdAt is the latest folded run event.
      createdAt: run?.startedAt || (prior?.type === "streaming" ? prior.createdAt : undefined),
    });
  }

  let changed = false;
  // A terminal snapshot can precede its receipt. Keep accepted progress until
  // delivery transfers the timeline into the durable Agent response.
  const items = [...chat.items];
  for (const [id, item] of active) {
    const existingIndex = items.findIndex((candidate) => candidate.type === "streaming" && candidate.id === id);
    if (existingIndex < 0) {
      // A completed reply is durable; a stale run snapshot must not resurrect its activity row.
      const alreadyDelivered = items.some((candidate) => candidate.type === "agent"
        && (candidate.response.clientTurnId === item.clientTurnId
          || (candidate.response.turnId || candidate.response.turn_id) === item.clientTurnId));
      if (!alreadyDelivered) {
        items.push(item);
        changed = true;
      }
      continue;
    }
    const existing = items[existingIndex];
    if (existing.type === "streaming" && ((item.createdAt && existing.createdAt !== item.createdAt)
      || (item.turnId && !existing.turnId)
      || (item.parentTurnId && !existing.parentTurnId) || (item.parentClientTurnId && !existing.parentClientTurnId))) {
      items[existingIndex] = { ...existing, ...runtimeTurnLineage(item), turnId: existing.turnId || item.turnId,
        createdAt: item.createdAt || existing.createdAt };
      changed = true;
    }
  }
  return changed ? { ...chat, items } : chat;
}

export function applyQuestionContinuationDelta(
  chats: ChatThread[],
  updateChat: (chatId: string, updater: (chat: ChatThread) => ChatThread) => boolean,
  delta: AgentRuntimeDeltaEvent,
  publish?: typeof publishRuntimeTurnDelta,
  currentChat?: (id: string) => ChatThread | undefined,
): boolean {
  const clientTurnId = String(delta.clientTurnId || "").trim();
  const sessionId = String(delta.sessionId || "").trim();
  if (!clientTurnId || !sessionId) return false;
  const owners = chats.filter(chat => chat.sessionId === sessionId).map(chat => currentChat?.(chat.id) ?? chat)
    .filter(chat => activeTurn(chat.items, clientTurnId));
  if (owners.length !== 1) return false;
  const [ownerChat] = owners;
  const owner = activeTurn(ownerChat.items, clientTurnId);
  if (!owner?.id.startsWith(QUESTION_CONTINUATION_STREAM_PREFIX)
    || (owner.turnId && delta.turnId && owner.turnId !== delta.turnId)) return false;
  if (publish && !changesTurnContext(owner, delta)) {
    publish(owner, delta);
    return true;
  }
  const id = owner.id;
  return updateChat(ownerChat.id, (chat) => {
    if (chat.sessionId !== sessionId) return chat;
    const index = chat.items.findIndex((item) => item.type === "streaming" && item.id === id);
    const current = chat.items[index];
    if (index < 0 || current?.type !== "streaming") return chat;
    const next = applyAgentRuntimeDeltaToStreamingItem(current, delta);
    if (next === current) return chat;
    const items = [...chat.items];
    items[index] = next;
    return { ...chat, items };
  });
}

export function applyRuntimeSteerConsumptionDelta(
  chats: ChatThread[],
  updateChat: (chatId: string, updater: (chat: ChatThread) => ChatThread) => boolean,
  delta: AgentRuntimeDeltaEvent,
): boolean {
  const sessionId = String(delta.sessionId || "").trim();
  const clientTurnId = String(delta.clientTurnId || "").trim();
  const consumed = new Set((delta.consumedSteerInputIds || [])
    .filter((id) => typeof id === "string" && /^[A-Za-z0-9_.:-]{1,240}$/.test(id)).slice(0, 256));
  if (!sessionId || !clientTurnId || !consumed.size) return false;
  const receipt = { sessionId, clientTurnId, turnId: delta.turnId };
  let changed = false;
  for (const owner of chats.filter((chat) => chat.sessionId === sessionId)) {
    changed = updateChat(owner.id, (current) => {
      if (current.sessionId !== sessionId) return current;
      const stream = activeTurn(current.items, clientTurnId);
      if ((stream?.sessionId && stream.sessionId !== sessionId)
        || (stream?.turnId && receipt.turnId && stream.turnId !== receipt.turnId)) return current;
      let updated = false;
      const items = current.items.map((item) => {
        if (item.type !== "user" || !consumed.has(item.clientTurnId || "")
          || (!item.queuedFrom && !item.queueStatus)) return item;
        const previous = item[steerConsumptionOwner];
        if (previous && (previous.sessionId !== sessionId || previous.clientTurnId !== clientTurnId
          || (previous.turnId && receipt.turnId && previous.turnId !== receipt.turnId))) return item;
        if (previous && (previous.turnId || !receipt.turnId) && !item.queueStatus && !item.composerQueued) return item;
        updated = true;
        // Keep this input's same-turn provenance while its stream is active.
        // The terminal receipt below clears it when the response settles.
        return { ...item, [steerConsumptionOwner]: { ...receipt, turnId: receipt.turnId || previous?.turnId },
          queuedFrom: true, composerQueued: undefined, queueStatus: undefined, queueEnvelope: undefined };
      });
      return updated ? { ...current, items } : current;
    }) || changed;
  }
  return changed;
}

export function useQuestionContinuationActivity({
  getChatById,
  chats,
  questions,
  runs,
  updateChat,
  settledContinuationKeys,
}: {
  getChatById?: (id: string) => ChatThread | undefined;
  chats: ChatThread[];
  questions: AgentQuestion[];
  runs: AgentRuntimeRun[];
  updateChat: (chatId: string, updater: (chat: ChatThread) => ChatThread) => boolean;
  settledContinuationKeys: ReadonlySet<string>;
}) {
  const chatsRef = useRef(chats);
  const currentChatRef = useRef(getChatById);
  currentChatRef.current = getChatById;
  const updateChatRef = useRef(updateChat);
  chatsRef.current = chats;
  updateChatRef.current = updateChat;

  useEffect(() => {
    const questionsByOwner = new Map<ChatThread, AgentQuestion[]>();
    for (const question of questions) {
      const owner = questionContinuationOwner(chats, question);
      if (!owner) continue;
      const owned = questionsByOwner.get(owner);
      if (owned) owned.push(question);
      else questionsByOwner.set(owner, [question]);
    }
    for (const [chat, owned] of questionsByOwner) {
      const next = projectQuestionContinuationActivity(chat, owned, runs, settledContinuationKeys);
      if (next !== chat) updateChat(chat.id, (current) => (
        projectQuestionContinuationActivity(current, owned, runs, settledContinuationKeys)
      ));
    }
  }, [chats, questions, runs, updateChat, settledContinuationKeys]);

  return useCallback((delta: AgentRuntimeDeltaEvent) => {
    const consumed = applyRuntimeSteerConsumptionDelta(chatsRef.current, updateChatRef.current, delta);
    const activity = applyQuestionContinuationDelta(chatsRef.current, updateChatRef.current, delta, publishRuntimeTurnDelta, currentChatRef.current);
    return consumed || activity;
  }, []);
}

type UseRuntimeTurnContinuationParams = {
  endpoint?: string;
  chatStorageReady?: boolean;
  chats: ChatThread[];
  catalogChats?: ChatThread[];
  loadChat?: (chatId: string) => Promise<ChatThread | undefined>;
  lookupReleasedChatItems?: (chatId: string, ids: string[]) => Promise<ConversationItem[]> | undefined;
  reportChatSaveError?: (cause: unknown) => void;
  appendToChat: (chatId: string, item: ConversationItem) => void;
  updateChat?: (chatId: string, updater: (chat: ChatThread) => ChatThread, released?: ConversationItem[]) => boolean;
  onContinuation?: (event: RuntimeTurnEvent, owner: ChatThread, liveReceipt: boolean) => void;
};

function continuationMatchesResponse(event: RuntimeTurnEvent, response: AgentRuntimeResponse): boolean {
  const responseSessionId = response.sessionId || response.session_id;
  if (responseSessionId && responseSessionId !== event.sessionId) return false;
  const clientTurnId = event.clientTurnId?.trim();
  if (clientTurnId && response.clientTurnId) return response.clientTurnId === clientTurnId;
  return Boolean(event.turnId && (response.turnId || response.turn_id) === event.turnId);
}

function continuationMatchesStream(event: RuntimeTurnEvent, item: ConversationItem): boolean {
  return isExternalRuntimeStream(item) && item.clientTurnId === event.clientTurnId
    && (!item.turnId || !event.turnId || item.turnId === event.turnId);
}

export function runtimeContinuationDeliveryState(
  event: RuntimeTurnEvent,
  items: ConversationItem[],
  liveReceipt = false,
): "append" | "defer" | "stored" | "replace-failed" | "replace-stopped" | "stale" {
  const clientTurnId = event.clientTurnId?.trim();
  const matches = (item: ConversationItem) => item.type === "agent" && continuationMatchesResponse(event, item.response);
  const active = clientTurnId ? activeTurn(items, clientTurnId) : undefined;
  if (active?.turnId && active.turnId !== clientTurnId && active.turnId !== event.turnId) return "stale";
  const stored = items.find(matches);
  const exact = stored?.type === "agent" && (stored.response.turnId || stored.response.turn_id) === event.turnId;
  if (event.dispatchStopped && event.continuationSource === "foreground_interrupted" && isInterruptedRuntimeTurn(event) && stored) {
    if (!exact) return "stale";
    return stored.response.dispatchStopped && stored.response.continuationSource === event.continuationSource
      && isInterruptedRuntimeTurn(stored.response) ? "stored" : "replace-stopped";
  }
  if (items.some((item) => {
    if (item.type !== "agent" || !item.response.dispatchStopped || !isInterruptedRuntimeTurn(item.response)
      || (item.response.sessionId || item.response.session_id) !== event.sessionId) return false;
    const ownerTurnId = item.response.turnId || item.response.turn_id;
    const exactQuestionCancellation = event.continuationSource === "question_answered" && event.dispatchStopped === true
      && ownerTurnId === event.turnId && item.response.clientTurnId === clientTurnId
      && questionContinuationStatus(String(event.status || "").toLowerCase(), String(event.plan?.nextStep || "").toLowerCase()) === "cancelled";
    return !exactQuestionCancellation && Boolean(ownerTurnId && ((ownerTurnId === event.turnId && item.response.clientTurnId === clientTurnId)
      || (ownerTurnId === event.parentTurnId && item.response.clientTurnId === event.parentClientTurnId)));
  })) return "stale";
  if ((event.continuationSource === "foreground_completed" || event.continuationSource === "sub_agent_waiting")
    && items.some((item) => item.type === "streaming" && clientTurnId && item.clientTurnId === clientTurnId
      && !isExternalRuntimeStream(item))) {
    return "defer";
  }
  if (!stored || stored.type !== "agent") return "append";
  const storedTime = Date.parse(stored.completedAt || stored.response.completedAt || "");
  const incomingTime = Date.parse(event.completedAt || "");
  const storedTurn = stored.response.turnId || stored.response.turn_id;
  const currentInvocation = storedTurn !== event.turnId && active?.turnId === event.turnId;
  if (!currentInvocation && incomingTime < storedTime) return "stale";
  if (!liveReceipt && storedTurn && storedTurn !== clientTurnId && storedTurn !== event.turnId
    && !currentInvocation && !(incomingTime > storedTime)) return "stale";
  if ((event.continuationSource === "foreground_completed"
    && ["cancelled", "failed", "error", "interrupted"].includes(String(stored.response.status || "").toLowerCase()))
    || (event.continuationSource !== "foreground_interrupted" && isInterruptedRuntimeTurn(stored.response)
      && (!stored.response.turnId || stored.response.turnId === event.turnId || stored.response.turnId === event.clientTurnId))) {
    return "replace-failed";
  }
  return "stored";
}

function runtimeTurnEvent(value: unknown): RuntimeTurnEvent | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const event = value as RuntimeTurnEvent;
  if (
    event.schema !== RUNTIME_TURN_EVENT_SCHEMA
    || !RUNTIME_CONTINUATION_SOURCES.has(event.continuationSource || "")
    || !event.sessionId?.trim()
    || !event.turnId?.trim()
  ) {
    return null;
  }
  return event;
}

export function responseFromRuntimeTurnEvent(event: RuntimeTurnEvent): AgentRuntimeResponse {
  const sessionId = event.sessionId!.trim();
  const turnId = event.turnId!.trim();
  const plannerFailure = sanitizePlannerFailure(event.plan?.plannerFailure);
  const pauseStatus = normalizeRuntimePauseStatus(event.plan?.pauseStatus);
  const outputTruncation = normalizeRuntimeOutputTruncation(event.plan?.outputTruncation);
  return {
    ...(event.displayTurn === true && {
      displayTurn: true,
      ...(!event.fromDisplayResponse && { schema: event.schema }),
    }),
    ok: event.ok ?? true,
    ...(event.status ? { status: event.status } : {}),
    ...(event.continuationSource === "foreground_interrupted" ? { status: isInterruptedRuntimeTurn(event) ? "interrupted" : "blocked" } : {}),
    ...runtimeTurnLineage(event),
    ...(event.dispatchStopped && { dispatchStopped: true }),
    unityWriteMayHaveExecuted: event.unityWriteMayHaveExecuted,
    session_id: sessionId,
    sessionId,
    turn_id: turnId,
    turnId,
    clientTurnId: event.clientTurnId?.trim() || undefined,
    model: event.model?.trim() || undefined,
    consumedSteerInputIds: event.consumedSteerInputIds?.filter((id) => typeof id === "string" && /^[A-Za-z0-9_.:-]{1,240}$/.test(id)).slice(0, 256),
    contextUsage: event.contextUsage,
    ...(event.contextCompaction ? { contextCompaction: event.contextCompaction } : {}),
    memoryUsage: event.memoryUsage,
    observe: {},
    plan: {
      summary: event.plan?.summary || "",
      reply: event.plan?.reply || "",
      planner: event.plan?.planner || "runtime",
      shellNeeded: false,
      nextStep: event.plan?.nextStep || "done",
      reason: event.plan?.reason,
      ...(pauseStatus ? { pauseStatus } : {}),
      ...(outputTruncation ? { outputTruncation } : {}),
      businessStatus: event.plan?.businessStatus,
      hardError: event.plan?.hardError,
      publicMessages: event.plan?.publicMessages,
      plannerFailure,
      unresolvedArgumentValidation: event.plan?.unresolvedArgumentValidation,
      taskCompletion: event.plan?.taskCompletion,
      completionGate: event.plan?.completionGate,
    },
    timeline: event.timeline,
    ...(event.timelineTruncated === true ? { timelineTruncated: true } : {}),
  };
}

export function useRuntimeTurnContinuationDelivery({
  endpoint,
  chatStorageReady = true,
  chats,
  catalogChats,
  loadChat,
  lookupReleasedChatItems,
  reportChatSaveError,
  appendToChat,
  updateChat,
  onContinuation,
}: UseRuntimeTurnContinuationParams) {
  const chatsRef = useRef(chats);
  const catalogRef = useRef(catalogChats);
  const loadChatRef = useRef(loadChat);
  const lookupRef = useRef(lookupReleasedChatItems);
  const reportRef = useRef(reportChatSaveError);
  const appendToChatRef = useRef(appendToChat);
  const updateChatRef = useRef(updateChat);
  const delivery = useMemo(() => ({
    pending: new Map<string, { event: RuntimeTurnEvent; ownerId?: string; liveReceipt: boolean; reading?: boolean }>(),
    delivered: new Set<string>(),
    order: [] as string[],
  }), [endpoint]);
  const scopeRef = useRef(delivery);
  scopeRef.current = delivery;
  const readyRef = useRef(chatStorageReady);
  readyRef.current = chatStorageReady;
  chatsRef.current = chats;
  catalogRef.current = catalogChats;
  loadChatRef.current = loadChat;
  lookupRef.current = lookupReleasedChatItems;
  reportRef.current = reportChatSaveError;
  appendToChatRef.current = appendToChat;
  updateChatRef.current = updateChat;
  const onContinuationRef = useRef(onContinuation);
  onContinuationRef.current = onContinuation;

  const deliver = useCallback(function deliver(value: unknown, loadLiveOwner = false, released?: ConversationItem[]): boolean {
    const event = runtimeTurnEvent(value);
    if (!event || scopeRef.current !== delivery) {
      return false;
    }
    // Foreground retries and parked receipts are scoped to their backend invocation.
    // A resumed terminal continuation is otherwise deduplicated by its logical delivery.
    const continuationId = event.clientTurnId?.trim() || event.turnId!;
    const invocationScoped = event.continuationSource === "foreground_completed" || event.continuationSource === "foreground_interrupted"
      || event.continuationSource === "sub_agent_waiting";
    const key = invocationScoped
      ? JSON.stringify([event.sessionId, continuationId, event.turnId, event.continuationSource,
        event.continuationSource === "foreground_interrupted" && event.dispatchStopped === true])
      : runtimeContinuationKey(event.sessionId!, continuationId);
    if (delivery.delivered.has(key)) {
      return true;
    }
    const candidates = chatsRef.current.filter((chat) => chat.sessionId === event.sessionId);
    const unloaded = (catalogRef.current || []).filter((chat) => chat.sessionId === event.sessionId
      && !candidates.some((loaded) => loaded.id === chat.id));
    const exactOwners = candidates.filter((chat) => chat.items.some((item) =>
      (item.type === "user" || item.type === "streaming") && item.clientTurnId === event.clientTurnId));
    const questionId = event.continuationSource === "question_answered"
      ? event.clientTurnId?.match(/:question:([^:]+)(?::feedback:[1-9]\d*)?$/)?.[1]
      : undefined;
    const waiting = delivery.pending.get(key);
    if (waiting?.reading) {
      if (loadLiveOwner) Object.assign(waiting, { event, liveReceipt: true });
      return false;
    }
    if (waiting?.liveReceipt && !loadLiveOwner && waiting.event !== event) return false;
    const previousOwner = waiting?.ownerId;
    const liveReceipt = loadLiveOwner || Boolean(waiting?.liveReceipt);
    const ownerChat = previousOwner ? candidates.find(chat => chat.id === previousOwner)
      : unloaded.length ? undefined : questionId
      ? questionContinuationOwner(candidates, {
        questionId, sessionId: event.sessionId,
        runtimeContinuation: { questionId, sessionId: event.sessionId, clientTurnId: event.clientTurnId },
      }) || runtimeParentOwner(candidates, event)
      : candidates.length === 1 ? candidates[0] : exactOwners.length === 1 ? exactOwners[0]
        : runtimeParentOwner(exactOwners.length ? exactOwners : candidates, event);
    if (!ownerChat) {
      const owners = [...candidates, ...unloaded];
      const stillOwned = previousOwner ? owners.some(chat => chat.id === previousOwner) : owners.length > 0;
      if (stillOwned || !readyRef.current) delivery.pending.set(key, { event, ownerId: previousOwner, liveReceipt });
      else delivery.pending.delete(key);
      if (loadLiveOwner) {
        const hydrate = loadChatRef.current;
        if (hydrate) void Promise.allSettled(unloaded.map((chat) => hydrate(chat.id)));
      }
      return false;
    }
    const deliveryState = runtimeContinuationDeliveryState(event,
      released?.length ? [...ownerChat.items, ...released] : ownerChat.items, liveReceipt);
    // An older reply may be outside the loaded page. Resolve only known saved IDs
    // before treating a replay as a new message.
    if (deliveryState === "append" && !released) {
      const read = lookupRef.current?.(ownerChat.id, [event.turnId!, runtimeReplyItemId(continuationId)]);
      if (read) {
        const pending = { event, ownerId: ownerChat.id, liveReceipt, reading: true };
        delivery.pending.set(key, pending);
        void read.then(items => {
          if (delivery.pending.get(key) !== pending) return;
          pending.reading = false;
          deliver(pending.event, pending.liveReceipt, items);
        }, cause => {
          if (delivery.pending.get(key) !== pending) return;
          delivery.pending.delete(key);
          reportRef.current?.(cause);
        });
        return false;
      }
    }
    if (deliveryState === "stale") {
      delivery.pending.delete(key);
      return false;
    }
    if (deliveryState === "defer") {
      delivery.pending.set(key, { event, ownerId: ownerChat.id, liveReceipt });
      return false;
    }
    delivery.delivered.add(key);
    delivery.order.push(key);
    while (delivery.order.length > MAX_DELIVERED_CONTINUATIONS) {
      const oldest = delivery.order.shift();
      if (oldest) {
        delivery.delivered.delete(oldest);
      }
    }
    delivery.pending.delete(key);
    if (event.dispatchStopped || event.continuationSource === "foreground_interrupted") {
      for (const [id, waiting] of delivery.pending) {
        if (waiting.event.sessionId === event.sessionId && waiting.event.turnId === event.turnId) delivery.pending.delete(id);
      }
    }
    if (event.contextCompaction?.pressure) {
      updateChatRef.current?.(ownerChat.id, (chat) => chat.sessionId === event.sessionId
        ? applyContextPressureReceipt(chat, event.contextCompaction, event.turnId!) : chat);
    }
    const finish = () => {
      onContinuationRef.current?.(event, ownerChat, liveReceipt);
      return true;
    };
    const consumed = new Set(responseFromRuntimeTurnEvent(event).consumedSteerInputIds || []);
    if (deliveryState === "stored") {
      updateChatRef.current?.(ownerChat.id, (chat) => {
        if (chat.sessionId !== event.sessionId) return chat;
        const streams = chat.items.filter((item) => continuationMatchesStream(event, item));
        if (!streams.length && !consumed.size) return chat;
        const timeline = streams.flatMap((item) => item.type === "streaming" ? item.timeline || [] : []);
        return { ...chat, items: chat.items.filter((item) => !streams.includes(item)).map((item) => {
          if (item.type !== "agent" || !continuationMatchesResponse(event, item.response)) return item;
          const storedTurnId = item.response.turnId || item.response.turn_id;
          const ids = item.response.consumedSteerInputIds || [];
          const merged = consumed.size && (!storedTurnId || storedTurnId === event.turnId) ? [...new Set([...ids, ...consumed])] : ids;
          if (!streams.length && merged.length === ids.length) return item;
          return { ...item,
            ...(merged.length > ids.length && { response: { ...item.response, consumedSteerInputIds: merged } }),
            ...(streams.length && { timeline: mergeRuntimeTimelines(timeline, materializeRuntimeTimeline(item.response), item.timeline || []) }),
          };
        }) };
      }, released);
    }
    if (consumed.size) {
      updateChatRef.current?.(ownerChat.id, (current) => current.sessionId !== event.sessionId ? current : ({
        ...current,
        items: current.items.map((item) => item.type === "user" && consumed.has(item.clientTurnId || "")
          ? { ...item, queuedFrom: false, composerQueued: undefined, queueStatus: undefined, queueEnvelope: undefined }
          : item),
      }));
    }
    const replaceStored = deliveryState === "replace-failed" || deliveryState === "replace-stopped";
    if (replaceStored) {
      const response = responseFromRuntimeTurnEvent(event);
      const completedAt = event.completedAt;
      const replaced = updateChatRef.current?.(ownerChat.id, (chat) => {
        const streams = chat.items.filter((item) => continuationMatchesStream(event, item));
        const streamTimeline = streams.flatMap((item) => item.type === "streaming" ? item.timeline || [] : []);
        const streamStartedAt = streams.map((item) => item.type === "streaming" ? item.createdAt : undefined).find(Boolean);
        return { ...chat, items: chat.items.filter((item) => !streams.includes(item)).map((item) => {
          if (item.type !== "agent" || !continuationMatchesResponse(event, item.response)) return item;
          const previousTurnId = item.response.turnId || item.response.turn_id;
          if (deliveryState === "replace-stopped" && previousTurnId !== event.turnId) return item;
          const sameRun = !previousTurnId || previousTurnId === event.turnId || previousTurnId === event.clientTurnId;
          const timeline = mergeRuntimeTimelines(sameRun ? item.timeline || [] : [], streamTimeline, materializeRuntimeTimeline(response));
          const startedAt = (sameRun ? item.response.startedAt : undefined) || response.startedAt || streamStartedAt || timeline[0]?.timestamp;
          const mergedElapsed = elapsedSecondsForMergedTurn(timeline, startedAt, completedAt);
          const priorElapsed = sameRun ? item.elapsedSeconds : undefined;
          const elapsedSeconds = mergedElapsed !== undefined || priorElapsed !== undefined
            ? Math.max(mergedElapsed ?? 0, priorElapsed ?? 0) : undefined;
          const baseResponse = deliveryState === "replace-stopped" ? {
            ...item.response,
            status: response.status,
            continuationSource: response.continuationSource,
            dispatchStopped: true,
            unityWriteMayHaveExecuted: response.unityWriteMayHaveExecuted,
            completedAt,
            plan: { ...item.response.plan, ...response.plan,
              publicMessages: response.plan.publicMessages ?? item.response.plan.publicMessages },
          } : response;
          const nextResponse = !baseResponse.startedAt && startedAt ? { ...baseResponse, startedAt } : baseResponse;
          return { ...item, ...chatTurnFields(nextResponse, timeline), completedAt, ...(elapsedSeconds === undefined ? {} : { elapsedSeconds }) };
        }) };
      }, released);
      if (replaced) return finish();
    }
    if (deliveryState === "append" || replaceStored) {
      const response = responseFromRuntimeTurnEvent(event);
      const completedAt = event.completedAt;
      const externalStream = ownerChat.items.find((item) => continuationMatchesStream(event, item));
      const earlierInput = event.clientTurnId && ownerChat.items.some((item, index) =>
        index < ownerChat.items.length - 1 && item.type === "user" && item.clientTurnId === event.clientTurnId);
      if ((externalStream || earlierInput) && updateChatRef.current) {
        updateChatRef.current(ownerChat.id, (chat) => {
          chat = coalesceRuntimeTurnStreams(chat, event.clientTurnId!);
          const stream = chat.items.find((item) => continuationMatchesStream(event, item));
          if (!stream && chat.items.some((item) => item.type === "agent" && continuationMatchesResponse(event, item.response))) return chat;
          const timeline = mergeRuntimeTimelines(stream?.type === "streaming" ? stream.timeline || [] : [], materializeRuntimeTimeline(response));
          const startedAt = response.startedAt || (stream?.type === "streaming" ? stream.createdAt : undefined) || timeline[0]?.timestamp;
          const nextResponse = !response.startedAt && startedAt ? { ...response, startedAt } : response;
          const elapsedSeconds = elapsedSecondsForMergedTurn(timeline, startedAt, completedAt);
          const receipt: ConversationItem = {
            id: runtimeReplyItemId(continuationId), type: "agent", ...chatTurnFields(nextResponse, timeline),
            ...(elapsedSeconds === undefined ? {} : { elapsedSeconds }),
            ...(completedAt ? { completedAt } : {}),
          };
          if (stream) return { ...chat, items: chat.items.map(item => item === stream ? receipt : item) };
          const input = chat.items.findIndex(item => item.type === "user" && item.clientTurnId === event.clientTurnId);
          if (input < 0) return chat;
          const items = chat.items.slice();
          items.splice(input + 1, 0, receipt);
          return { ...chat, items };
        });
        return finish();
      }
      const elapsedSeconds = elapsedSecondsForMergedTurn(response.timeline, response.startedAt, completedAt);
      appendToChatRef.current(ownerChat.id, {
        // Keep the app-owned identifier outside the bridge's secret-prefix
        // filter (the previous task- prefix contains sk-).
        id: runtimeReplyItemId(continuationId),
        type: "agent",
        ...chatTurnFields(response),
        ...(elapsedSeconds === undefined ? {} : { elapsedSeconds }),
        ...(completedAt ? { completedAt } : {}),
      });
    }
    return finish();
  }, [delivery]);

  useEffect(() => {
    for (const [key, waiting] of [...delivery.pending]) {
      const owner = waiting.ownerId && chats.find(chat => chat.id === waiting.ownerId && chat.sessionId === waiting.event.sessionId);
      const stream = owner && waiting.event.clientTurnId && activeTurn(owner.items, waiting.event.clientTurnId);
      if (stream && stream.turnId && stream.turnId !== waiting.event.turnId && stream.turnId !== stream.clientTurnId) {
        delivery.pending.delete(key);
      } else deliver(waiting.event);
    }
  }, [catalogChats, chats, chatStorageReady, deliver, delivery]);
  useEffect(() => () => {
    delivery.pending.clear();
    delivery.delivered.clear();
    delivery.order.length = 0;
  }, [delivery]);

  return deliver;
}
