import { activeTurn, changesTurnContext, publishRuntimeTurnDelta } from "../lib/live-chat-turn";
import { normalizeProjectPathKey } from "../lib/project-path";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef } from "react";
import { isStoppedRuntimeResponse } from "../lib/chat-cancellations";
import type { AgentRuntimeResponse, AgentRuntimeRun, AgentTurnResponseRecovery, RuntimeTurnLineage } from "../lib/api/types";
import { runtimeParentOwner, runtimeTurnLineage } from "../lib/runtime-turn-lineage";
import { fetchAgentRunTimeline, fetchAgentTurnResponse, type AgentRunTimelinePage } from "../lib/api/agent-runtime";
import type { ChatThread, ChatTimelineEvent, ConversationItem } from "../lib/chat-types";
import type { SubAgentTask } from "../lib/api/sub-agents";
import { isParentDeliveryPending } from "../lib/subagent-merge";
import { applyAgentRuntimeDeltaToStreamingItem, finalizeInterruptedStreamingTurn, normalizeAgentRuntimeTimelineEvent, type AgentRuntimeDeltaEvent } from "../lib/chat-streaming";
import { mergeRuntimeTimelines, materializeRuntimeTimeline, sortAndDedupeTimelineEvents } from "../lib/chat-timeline-presentation";
import { type RuntimeTurnEvent } from "./use-runtime-turn-continuation";
import { coalesceRuntimeTurnStreams, isExternalRuntimeStream, markRuntimeStreamStopping, RUNTIME_ACTIVITY_STREAM_PREFIX } from "../lib/runtime-stream-owner";
import { isActiveRuntimeRunStatus, isInterruptedRuntimeTurn, isWaitingForSubAgent, matchesParentTurn } from "../lib/runtime-run-status";

type Identity = RuntimeTurnLineage & { sessionId: string; clientTurnId: string; turnId?: string; projectRoot?: string };
type UpdateChat = (chatId: string, updater: (chat: ChatThread) => ChatThread) => boolean;
type Activity = Identity & {
  chatId: string; nextSequence: number; stamp: string; controller: AbortController; reading: boolean;
  caughtUp: boolean; timelineBackfill?: boolean; receiptRecovered?: boolean; timer?: number;
  pendingTimeline?: ChatTimelineEvent[];
};

function identityKey(identity: Identity): string {
  return JSON.stringify([identity.sessionId, identity.clientTurnId]);
}

function runIdentity(run: AgentRuntimeRun): Identity {
  return { ...runtimeTurnLineage(run), projectRoot: run.projectRoot, sessionId: (run.sessionId || "").trim(), clientTurnId: (run.clientTurnId || "").trim(), turnId: run.turnId?.trim() || undefined };
}

export function newestRunsByClientTurn(runs: AgentRuntimeRun[]): Map<string, AgentRuntimeRun> {
  const latest = new Map<string, AgentRuntimeRun>();
  for (const run of runs) {
    const identity = runIdentity(run);
    if (!identity.sessionId || !identity.clientTurnId) continue;
    const key = identityKey(identity);
    const previous = latest.get(key);
    // A late update on an old generation must not outrank a newer start.
    const startedAt = run.startedAt || "";
    if (!previous || (identity.turnId && (!previous.turnId || startedAt > (previous.startedAt || "")))) {
      latest.set(key, run);
    }
  }
  return latest;
}

function generationKey(identity: Identity): string {
  return JSON.stringify([identity.sessionId, identity.clientTurnId, identity.turnId]);
}

function responseMatchesIdentity(response: AgentRuntimeResponse, identity: Identity): boolean {
  const sessionId = response.sessionId || response.session_id;
  if (sessionId && sessionId !== identity.sessionId) return false;
  const turnId = response.turnId || response.turn_id;
  // Older local transport placeholders used the CID as a synthetic backend
  // turn id. Exact CID ownership still permits their authoritative readback.
  const localPlaceholder = needsRuntimeReceipt(response)
    && (response.continuationSource === "foreground_interrupted" || turnId === response.clientTurnId);
  if (response.clientTurnId) return response.clientTurnId === identity.clientTurnId
    && (!identity.turnId || !turnId || turnId === identity.turnId || localPlaceholder);
  // An exact backend turn from this run is authoritative even on older reply
  // records that omitted their client-turn alias. Never guess from text/time.
  return Boolean(identity.turnId && turnId === identity.turnId);
}

/** A duplicated session is ambiguous unless the exact CID identifies one owner. */
export function runtimeActivityOwner(chats: ChatThread[], identity: Identity): ChatThread | undefined {
  if (!identity.sessionId || !identity.clientTurnId) return undefined;
  const candidates = chats.filter((chat) => chat.sessionId === identity.sessionId
    && (!identity.projectRoot || normalizeProjectPathKey(chat.projectPath) === normalizeProjectPathKey(identity.projectRoot)));
  if (candidates.length === 1) return candidates[0];
  const exact = candidates.filter((chat) => chat.items.some((item) =>
    ((item.type === "user" || item.type === "streaming") && (item.clientTurnId === identity.clientTurnId
      || (item.type === "user" && item.id === `user-${identity.clientTurnId}`)))
    || (item.type === "agent" && responseMatchesIdentity(item.response, identity))));
  return exact.length === 1 ? exact[0] : runtimeParentOwner(exact.length ? exact : candidates, identity);
}

/** Return a cancel target only when one exact turn still owns work in this chat. */
export function runtimeActivityCancelTarget(
  chats: ChatThread[],
  chat: ChatThread | undefined,
  runs: AgentRuntimeRun[],
  tasks: readonly SubAgentTask[] = [],
): Identity & { turnId: string } | undefined {
  if (!chat?.sessionId) return undefined;
  const candidates = new Map<string, Identity & { turnId: string }>();
  const waitingParents: Array<Identity & { turnId: string }> = [];
  const latestReceipt = [...chat.items].reverse().find(item => {
    if (item.type === "agent") return item.id !== `request-failed-${item.response.clientTurnId}`;
    return item.type === "user" && !item.queueStatus && !item.composerQueued;
  });
  for (const run of newestRunsByClientTurn(runs).values()) {
    const { sessionId, clientTurnId, turnId } = runIdentity(run);
    if (run.dispatchStopped || !sessionId || sessionId !== chat.sessionId || !clientTurnId || !turnId) continue;
    const identity = { ...runtimeTurnLineage(run), sessionId, clientTurnId, turnId };
    if (run.status !== "parked" && run.status !== "blocked" && !isActiveRuntimeRunStatus(run.status)) continue;
    // A child may still be cancelling or handing off after its parent has
    // acknowledged Stop. A late parked snapshot cannot reopen that turn.
    if (chat.items.some(item => item.type === "agent" && item.response.dispatchStopped
      && responseMatchesIdentity(item.response, identity)
      && (item.response.turnId || item.response.turn_id || turnId) === turnId)) continue;
    if (run.status === "parked" && isWaitingForSubAgent(run)) {
      if (tasks.some(task => task.parentSessionId === sessionId && (!task.parentChatId || task.parentChatId === chat.id)
        && matchesParentTurn(identity, task.parentClientTurnId, task.parentTurnId) && isParentDeliveryPending(task))
        && runtimeActivityOwner(chats, identity)?.id === chat.id) waitingParents.push(identity);
      continue;
    }
    if (run.status === "blocked" || run.status === "parked") {
      if (latestReceipt?.type !== "agent" || latestReceipt.forkInherited || latestReceipt.response.dispatchStopped
        || latestReceipt.response.clientTurnId !== clientTurnId
        || (latestReceipt.response.turnId || latestReceipt.response.turn_id) !== turnId
        || runtimeActivityOwner(chats, identity)?.id !== chat.id) continue;
      const { plan } = latestReceipt.response;
      const reason = run.completionReason || run.reason || plan.completionGate?.reason;
      if (["write_readback_pending", "tool_poll_required", "tool_observation_unavailable", "tool_poll_timeout"].includes(reason || "")
        || ((run.nextStep || plan.nextStep) === "waiting_for_tool" && reason !== "question_pending" && reason !== "approval_pending")) {
        waitingParents.push(identity);
      }
      continue;
    }
    const questionOwnsStop = run.continuationSource ? run.continuationSource === "question_answered"
      : /:question:[^:]+(?::feedback:[1-9]\d*)?$/.test(clientTurnId);
    if (questionOwnsStop) continue;
    if (runtimeActivityOwner(chats, identity)?.id !== chat.id || hasAuthoritativeReply(chat, identity)) continue;
    candidates.set(generationKey(identity), identity);
  }
  const matching = [...candidates.values()];
  if (!matching.length) return waitingParents.length === 1 ? waitingParents[0] : undefined;
  const projected = matching.filter((identity) => chat.items.some((item) => item.type === "streaming"
    && item.id.startsWith(RUNTIME_ACTIVITY_STREAM_PREFIX) && item.clientTurnId === identity.clientTurnId));
  const eligible = projected.length ? projected : matching;
  return eligible.length === 1 ? eligible[0] : undefined;
}

function hasReply(chat: ChatThread, identity: Identity): boolean {
  return chat.items.some((item) => item.type === "agent" && responseMatchesIdentity(item.response, identity));
}

function needsRuntimeReceipt(response: AgentRuntimeResponse): boolean {
  if (response.continuationSource === "foreground_interrupted") return isInterruptedRuntimeTurn(response)
    && response.plan?.taskCompletion?.status !== "interrupted";
  if (!["cancelled", "canceled", "failed", "error", "interrupted"].includes(String(response.status || "").toLowerCase())) return false;
  const turnId = response.turnId || response.turn_id;
  return !turnId || turnId === response.clientTurnId;
}

const lastReceiptLookup = new WeakMap<ChatThread, { client: string; turn?: string; found: boolean }>();
function hasAuthoritativeReply(chat: ChatThread, identity: Identity): boolean {
  const cached = lastReceiptLookup.get(chat);
  if (cached && cached.client === identity.clientTurnId && cached.turn === identity.turnId) return cached.found;
  const found = chat.items.some((item) => item.type === "agent"
    && responseMatchesIdentity(item.response, identity) && !needsRuntimeReceipt(item.response));
  lastReceiptLookup.set(chat, { client: identity.clientTurnId, turn: identity.turnId, found });
  return found;
}

function needsQuestionTimelineReadback(chat: ChatThread, identity: Identity): boolean {
  return chat.items.some((item) => item.type === "agent"
    && responseMatchesIdentity(item.response, identity)
    && item.response.continuationSource === "question_answered"
    && item.response.plan.nextStep === "needs_user_action"
    && !(item.timeline || item.response.timeline || []).some((event) =>
      event.kind === "assistant" && event.payload?.phase === "final_answer"));
}

function truncatedTimelineReceipt(chat: ChatThread, identity: Identity) {
  return chat.items.find((item): item is Extract<ConversationItem, { type: "agent" }> => item.type === "agent"
    && !item.forkInherited && item.response.timelineTruncated === true && Boolean(identity.turnId)
    && (item.response.turnId || item.response.turn_id) === identity.turnId && responseMatchesIdentity(item.response, identity));
}

export function mergeTruncatedRuntimeTimeline(
  receipt: Extract<ConversationItem, { type: "agent" }>, events: ChatTimelineEvent[], completed: boolean,
): Extract<ConversationItem, { type: "agent" }> {
  const owner = receipt.timeline || [];
  const visible = sortAndDedupeTimelineEvents([
    ...materializeRuntimeTimeline(receipt.response),
    ...owner,
  ]);
  const visiblePayloads = new Map(visible.map(event => [event.id, event.payload]));
  // Keep the ledger's occurrence order even when a snapshot already placed
  // a later dialogue row at the end of its shorter, resequenced timeline.
  const backfill = events.flatMap(raw => {
    const event = normalizeAgentRuntimeTimelineEvent(raw);
    return event ? [{ ...event, payload: { ...event.payload, ...visiblePayloads.get(event.id) } }] : [];
  });
  const timeline = sortAndDedupeTimelineEvents([...visible, ...backfill]);
  const { timeline: _legacyTimeline, ...responseWithoutTimeline } = receipt.response;
  const response = { ...responseWithoutTimeline, ...(completed ? { timelineTruncated: false } : {}) };
  return { ...receipt, response, timeline };
}

function applyRuntimeActivityPage(chat: ChatThread, identity: Identity, events: ChatTimelineEvent[], completed: boolean): ChatThread {
  // An empty ledger tail says nothing about rows omitted from a saved chat preview.
  if (chat.sessionId !== identity.sessionId || !events.length) return chat;
  const receipt = truncatedTimelineReceipt(chat, identity);
  if (receipt) {
    const merged = mergeTruncatedRuntimeTimeline(receipt, events, completed);
    return { ...chat, items: chat.items.map(item => item === receipt ? merged : item) };
  }
  return events.reduce((current, event) => applyRuntimeActivityDelta(current, {
    type: "agentRuntimeDelta", sessionId: identity.sessionId, clientTurnId: identity.clientTurnId,
    turnId: identity.turnId, timelineEvent: event,
  }), chat);
}

/** Exact durable receipts own completion, even after a storage merge restores a live row. */
export function settleRuntimeTurnActivity(chat: ChatThread, identity: Identity): ChatThread {
  if (chat.sessionId !== identity.sessionId || !hasAuthoritativeReply(chat, identity)) return chat;
  const streams = chat.items.filter((item) => isExternalRuntimeStream(item)
    && item.clientTurnId === identity.clientTurnId && (!identity.turnId || !item.turnId || item.turnId === identity.turnId));
  if (!streams.length) return chat;
  const timeline = streams.flatMap((item) => item.type === "streaming" ? item.timeline || [] : []);
  return { ...chat, items: chat.items.filter((item) => !streams.includes(item)).map((item) =>
    item.type === "agent" && responseMatchesIdentity(item.response, identity)
      ? { ...item, timeline: mergeRuntimeTimelines(timeline, materializeRuntimeTimeline(item.response), item.timeline || []) }
      : item) };
}

/** Only this observer's rows are managed here; local sends keep their own lifecycle. */
export function projectRuntimeTurnActivity(chat: ChatThread, run: AgentRuntimeRun): ChatThread {
  const sessionId = String(run.sessionId || "").trim();
  const clientTurnId = String(run.clientTurnId || "").trim();
  if (!sessionId || !clientTurnId || chat.sessionId !== sessionId || hasReply(chat, { sessionId, clientTurnId, turnId: run.turnId })) return chat;
  if (run.dispatchStopped) {
    const stream = chat.items.find((item) => isExternalRuntimeStream(item) && item.clientTurnId === clientTurnId
      && (!item.turnId || item.turnId === run.turnId));
    if (!stream || stream.type !== "streaming") return chat;
    const elapsedSeconds = run.startedAt ? Math.max(0, Math.round((Date.now() - Date.parse(run.startedAt)) / 1000) || 0) : 0;
    const stopped = finalizeInterruptedStreamingTurn({ ...stream, turnId: run.turnId }, {
      sessionId, elapsedSeconds, cancelledText: "",
      stopAcknowledgement: { unityWriteMayHaveExecuted: run.unityWriteMayHaveExecuted === true },
    });
    return { ...chat, items: chat.items.map((item) => item === stream ? stopped : item) };
  }
  const stopping = run.status === "cancelling" || run.status === "cancel_requested";
  const existing = chat.items.find(item => item.type === "streaming" && item.clientTurnId === clientTurnId);
  if (existing?.type === "streaming") {
    let streamChat = coalesceRuntimeTurnStreams(chat, clientTurnId);
    if (isExternalRuntimeStream(existing) && (!run.turnId || !existing.turnId || existing.turnId === run.turnId)
      && ((run.parentTurnId && !existing.parentTurnId) || (run.parentClientTurnId && !existing.parentClientTurnId)
        || (run.continuationSource && !existing.continuationSource))) {
      streamChat = { ...streamChat, items: streamChat.items.map(item => isExternalRuntimeStream(item) && item.clientTurnId === clientTurnId
        ? { ...item, ...runtimeTurnLineage(run) } : item) };
    }
    return stopping ? markRuntimeStreamStopping(streamChat, clientTurnId, true) : streamChat;
  }
  if (!isActiveRuntimeRunStatus(run.status)) return chat;
  return { ...chat, items: [...chat.items, {
    id: `${RUNTIME_ACTIVITY_STREAM_PREFIX}${clientTurnId}`, type: "streaming", clientTurnId, sessionId, turnId: run.turnId,
    ...runtimeTurnLineage(run), text: "", stopRequested: stopping, createdAt: run.startedAt, model: run.model, providerLabel: run.providerLabel,
  }] };
}

export function applyRuntimeActivityDelta(chat: ChatThread, delta: AgentRuntimeDeltaEvent): ChatThread {
  if (!delta.sessionId || chat.sessionId !== delta.sessionId || !delta.clientTurnId) return chat;
  chat = coalesceRuntimeTurnStreams(chat, delta.clientTurnId);
  let changed = false;
  const items = chat.items.map((item) => {
    // A terminal notification may race the first history page. Continue filling
    // that exact receipt so earlier accepted dialogue is never lost.
    if (item.type === "agent" && responseMatchesIdentity(item.response, { sessionId: delta.sessionId!, clientTurnId: delta.clientTurnId!, turnId: delta.turnId })) {
      const event = normalizeAgentRuntimeTimelineEvent(delta.timelineEvent);
      if (!event) return item;
      changed = true;
      return { ...item, timeline: mergeRuntimeTimelines(materializeRuntimeTimeline(item.response), item.timeline || [], [event]) };
    }
    if (item.type !== "streaming" || item.clientTurnId !== delta.clientTurnId
      || !isExternalRuntimeStream(item) || item.stopRequested
      || (item.turnId && delta.turnId && item.turnId !== delta.turnId)) return item;
    const next = applyAgentRuntimeDeltaToStreamingItem(item, delta);
    changed ||= next !== item;
    return next;
  });
  return changed ? { ...chat, items } : chat;
}

export function runtimeEventFromExactResponse(state: AgentTurnResponseRecovery, identity: Identity): RuntimeTurnEvent | undefined {
  if (!state.ok || state.sessionId !== identity.sessionId || state.clientTurnId !== identity.clientTurnId
    || !["completed", "failed"].includes(state.status) || !state.response) return undefined;
  const response = state.response;
  if (!responseMatchesIdentity(response, identity)) return undefined;
  const turnId = response.turnId || response.turn_id;
  if (!turnId || (identity.turnId && turnId !== identity.turnId)) return undefined;
  return {
    schema: "vrcforge.runtime_turn_event.v1", continuationSource: "foreground_completed",
    ...(response.displayTurn === true && {
      displayTurn: true,
      ...(response.schema !== "vrcforge.runtime_turn_event.v1" && { fromDisplayResponse: true as const }),
    }),
    ...runtimeTurnLineage(identity), ...runtimeTurnLineage(response),
    ok: response.ok, status: response.turnStatus?.status || response.status, dispatchStopped: response.dispatchStopped,
    unityWriteMayHaveExecuted: response.unityWriteMayHaveExecuted,
    sessionId: identity.sessionId, clientTurnId: identity.clientTurnId, turnId,
    plan: response.plan, timeline: response.timeline, timelineTruncated: response.timelineTruncated, contextUsage: response.contextUsage,
    ...(response.contextCompaction ? { contextCompaction: response.contextCompaction } : {}),
    memoryUsage: response.memoryUsage,
    consumedSteerInputIds: response.consumedSteerInputIds, model: response.model,
    completedAt: response.completedAt, startedAt: response.startedAt,
  };
}

type Params = {
  getChatById?: (id: string) => ChatThread | undefined;
  endpoint: string;
  runtimeConnected: boolean;
  chats: ChatThread[];
  runs: AgentRuntimeRun[];
  updateChat: UpdateChat;
  deliver: (event: unknown) => boolean;
  recoverySignal?: unknown;
  historyOwnsBackfill?: boolean;
  recovery?: {
    includes: (run: AgentRuntimeRun) => boolean;
    report: (run: AgentRuntimeRun, result: "live" | "restored" | "partial") => void;
  };
};

/** Attach to app-owned runs started elsewhere, then fetch only missing public events. */
export function useRuntimeTurnActivity(params: Params) {
  const latest = useRef(params);
  latest.current = params;
  const newestRuns = useMemo(() => newestRunsByClientTurn(params.runs), [params.runs]);
  const latestRuns = useRef(newestRuns);
  latestRuns.current = newestRuns;
  const activities = useRef(new Map<string, Activity>());
  const generations = useRef(new Map<string, "stopped" | "restored">());
  // A reconnect can replay the same invocation. Only switching endpoints changes its scope.
  useLayoutEffect(() => {
    const current = generations.current;
    return () => current.clear();
  }, [params.endpoint]);

  // Withdrawal removes the transcript row, not the ownership of its backend invocation.
  // A dispatch acknowledgement closes live output while the exact receipt can still arrive.
  useLayoutEffect(() => {
    for (const chat of params.chats) {
      for (const item of chat.items) {
        if (item.type !== "agent" || item.forkInherited || !isStoppedRuntimeResponse(item.response)) continue;
        const response = item.response;
        const sessionId = response.sessionId || response.session_id;
        const turnId = response.turnId || response.turn_id;
        if (!sessionId || sessionId !== chat.sessionId || !turnId || !response.clientTurnId) continue;
        const key = generationKey({ sessionId, clientTurnId: response.clientTurnId, turnId });
        if (generations.current.get(key) !== "restored") {
          generations.current.set(key, needsRuntimeReceipt(response) ? "stopped" : "restored");
        }
      }
    }
  }, [params.chats]);
  const scope = useRef({ endpoint: params.endpoint, connected: params.runtimeConnected });
  scope.current = { endpoint: params.endpoint, connected: params.runtimeConnected };

  const read = useCallback(async (activity: Activity) => {
    if (activity.reading || activity.controller.signal.aborted) return;
    activity.reading = true;
    const endpoint = latest.current.endpoint;
    const valid = () => !activity.controller.signal.aborted && scope.current.connected
      && scope.current.endpoint === endpoint && activities.current.get(identityKey(activity)) === activity
      && runtimeActivityOwner(latest.current.chats, activity)?.id === activity.chatId;
    try {
      // Yield after a bounded page batch; a long run never blocks the UI thread.
      for (let pageIndex = 0; pageIndex < 8 && valid(); pageIndex += 1) {
        const page: AgentRunTimelinePage = await fetchAgentRunTimeline(endpoint, activity.sessionId, activity.clientTurnId,
          activity.nextSequence, activity.controller.signal, undefined, activity.turnId);
        if (!valid()) return;
        if (!page.ok || !page.run || page.run.sessionId !== activity.sessionId
          || page.run.clientTurnId !== activity.clientTurnId || (activity.turnId && page.run.turnId !== activity.turnId)
          || (page.run.projectRoot && runtimeActivityOwner(latest.current.chats, runIdentity(page.run))?.id !== activity.chatId)) {
          latest.current.recovery?.report(activity, "partial");
          return;
        }
        if (!Number.isInteger(page.nextSequence) || page.nextSequence < activity.nextSequence
          || (page.hasMore && page.nextSequence === activity.nextSequence)) {
          latest.current.recovery?.report(activity, "partial");
          return;
        }
        activity.turnId = page.run.turnId;
        activity.nextSequence = page.nextSequence;
        const terminal = !isActiveRuntimeRunStatus(page.run.status);
        // A renderer reload can leave only the user row. Hold these pages until
        // the exact receipt arrives, without displaying a finished run as live.
        const current = latest.current.getChatById?.(activity.chatId) || runtimeActivityOwner(latest.current.chats, activity);
        if (terminal && current && !activeTurn(current.items, activity.clientTurnId) && !hasReply(current, activity)) {
          (activity.pendingTimeline ??= []).push(...page.events);
        } else {
          const events = activity.pendingTimeline ? [...activity.pendingTimeline, ...page.events] : page.events;
          latest.current.updateChat(activity.chatId, chat => applyRuntimeActivityPage(chat, activity, events, terminal && !page.hasMore));
          activity.pendingTimeline = undefined;
        }
        if (!page.hasMore) {
          activity.caughtUp = true;
          const owner = runtimeActivityOwner(latest.current.chats, activity);
          if (terminal && !activity.timelineBackfill && owner && !hasAuthoritativeReply(owner, activity)) {
            const state = await fetchAgentTurnResponse(endpoint, activity.sessionId, activity.clientTurnId, activity.controller.signal);
            if (!valid()) return;
            const event = runtimeEventFromExactResponse(state, activity);
            if (event && latest.current.deliver(event)) activity.receiptRecovered = true;
          }
          const settled = activity.receiptRecovered || (owner && hasAuthoritativeReply(owner, activity));
          if (settled && terminal) {
            // A continuation can win delivery while the HTTP receipt is in
            // flight. Merge into the actual stored winner, even for duplicate delivery.
            const status = page.run.status;
            const pending = activity.pendingTimeline || [];
            latest.current.updateChat(activity.chatId, chat => {
              if (chat.sessionId !== activity.sessionId) return chat;
              const receipt = chat.items.find(item => item.type === "agent" && responseMatchesIdentity(item.response, activity));
              if (receipt?.type !== "agent") return chat;
              // The last page may already be in the live row when a short receipt replaces it.
              const completedTimeline = pending.length || (receipt.response.timelineTruncated && page.events.length);
              if (!completedTimeline && (receipt.response.status || !status)) return chat;
              const merged = completedTimeline ? mergeTruncatedRuntimeTimeline(receipt, pending, true)
                : { ...receipt, response: { ...receipt.response } };
              if (!merged.response.status && status) merged.response.status = status;
              return { ...chat, items: chat.items.map(item => item === receipt ? merged : item) };
            });
            activity.pendingTimeline = undefined;
          }
          latest.current.recovery?.report(activity, settled ? "restored" : terminal ? "partial" : "live");
          return;
        }
      }
      if (valid()) activity.timer = window.setTimeout(() => { activity.timer = undefined; void read(activity); }, 0);
    } catch {
      if (valid()) latest.current.recovery?.report(activity, "partial");
      // The next runtime snapshot or explicit reconnect retries from this cursor.
    } finally {
      activity.reading = false;
    }
  }, []);

  const observe = useCallback((run: AgentRuntimeRun) => {
    const identity = runIdentity(run);
    const owner = runtimeActivityOwner(latest.current.chats, identity);
    if (!owner) return;
    // Restored generations skip network work but still need reconciliation. A saved
    // receipt and a restored transient row may arrive in separate storage updates.
    latest.current.updateChat(owner.id, (chat) => settleRuntimeTurnActivity(chat, identity));
    const stream = owner.items.find((item) => item.type === "streaming" && item.clientTurnId === identity.clientTurnId);
    // UI sends and question continuations retain their existing projection owner.
    if (stream && !isExternalRuntimeStream(stream)) return;
    const key = identityKey(identity);
    const generation = generationKey(identity);
    const truncatedTimeline = Boolean(truncatedTimelineReceipt(owner, identity));
    const incompleteTimeline = truncatedTimeline && (!latest.current.historyOwnsBackfill || latest.current.recovery?.includes(identity));
    const state = generations.current.get(generation);
    if (state === "stopped" && isActiveRuntimeRunStatus(run.status) && !run.dispatchStopped) return;
    if (state === "restored" && !incompleteTimeline) {
      latest.current.recovery?.report(identity, "restored");
      return;
    }
    const questionTimeline = !truncatedTimeline && needsQuestionTimelineReadback(owner, identity);
    let activity = activities.current.get(key);
    if (!activity) {
      // A persisted real terminal receipt is already authoritative after a
      // reload. Existing in-flight history readers still finish their catch-up.
      if (hasAuthoritativeReply(owner, identity) && !incompleteTimeline && !questionTimeline) {
        generations.current.set(generation, "restored");
        latest.current.recovery?.report(identity, "restored");
        return;
      }
      const knownTurn = state === "stopped" || owner.items.some((item) => item.type === "user"
        && (item.clientTurnId === identity.clientTurnId || item.id === `user-${identity.clientTurnId}`))
        || owner.items.some((item) => item.type === "agent" && responseMatchesIdentity(item.response, identity));
      if (!isActiveRuntimeRunStatus(run.status) && !knownTurn && !runtimeParentOwner([owner], identity)) return;
      activity = { ...identity, chatId: owner.id, nextSequence: 0, stamp: "", controller: new AbortController(), reading: false, caughtUp: false };
      activities.current.set(key, activity);
      latest.current.updateChat(owner.id, (chat) => projectRuntimeTurnActivity(chat, run));
    } else if (run.status === "cancelling" || run.status === "cancel_requested"
      || (identity.parentTurnId && !activity.parentTurnId) || (identity.parentClientTurnId && !activity.parentClientTurnId)) {
      Object.assign(activity, runtimeTurnLineage(identity));
      latest.current.updateChat(owner.id, (chat) => projectRuntimeTurnActivity(chat, run));
    }
    const stamp = JSON.stringify([run.turnId, run.status, run.updatedAt, run.eventCount]);
    // The ledger can settle before the response is durable. Existing runtime
    // snapshots retry that read even when no later ledger event changes stamp.
    const awaitingReceipt = !isActiveRuntimeRunStatus(run.status)
      && !activity.receiptRecovered && !hasAuthoritativeReply(owner, identity);
    const beganBackfill = incompleteTimeline && !activity.timelineBackfill;
    if (beganBackfill) {
      activity.timelineBackfill = true;
      activity.caughtUp = false;
    }
    if (activity.stamp !== stamp || awaitingReceipt || beganBackfill) {
      activity.stamp = stamp;
      void read(activity);
    }
  }, [read]);

  useEffect(() => {
    if (!params.runtimeConnected) return;
    for (const [key, activity] of activities.current) {
      const owner = runtimeActivityOwner(params.chats, activity);
      const newestTurnId = newestRuns.get(key)?.turnId?.trim();
      const superseded = Boolean(newestTurnId && activity.turnId && newestTurnId !== activity.turnId);
      const settled = owner && (activity.receiptRecovered || hasAuthoritativeReply(owner, activity));
      if (superseded || !owner || owner.id !== activity.chatId
        || (settled && activity.caughtUp && !activity.reading
          && ((params.historyOwnsBackfill && !params.recovery?.includes(activity)) || !truncatedTimelineReceipt(owner, activity)))) {
        activity.controller.abort();
        if (activity.timer !== undefined) window.clearTimeout(activity.timer);
        activities.current.delete(key);
        if (settled && !superseded && owner.id === activity.chatId) {
          const pending = activity.pendingTimeline;
          if (pending?.length) params.updateChat(owner.id, chat => applyRuntimeActivityPage(chat, activity, pending, true));
          generations.current.set(generationKey(activity), "restored");
          latest.current.recovery?.report(activity, "restored");
        }
        if (superseded) params.updateChat(activity.chatId, (chat) => {
          if (chat.sessionId !== activity.sessionId) return chat;
          const items = chat.items.filter((item) => item.type !== "streaming"
            || item.id !== `${RUNTIME_ACTIVITY_STREAM_PREFIX}${activity.clientTurnId}`
            || (item.turnId && item.turnId !== activity.turnId));
          return items.length === chat.items.length ? chat : { ...chat, items };
        });
      }
    }
    for (const run of newestRuns.values()) observe(run);
    // A restored receipt can outlive the recent run list. The App's paged
    // history projects its missing events independently of persisted chats.
    if (params.historyOwnsBackfill) return;
    for (const chat of params.chats) {
      for (const item of chat.items) {
        if (item.type !== "agent" || item.forkInherited || item.response.timelineTruncated !== true) continue;
        const { response } = item;
        const identity = runIdentity({ ...response, sessionId: response.sessionId || response.session_id,
          turnId: response.turnId || response.turn_id });
        if (identity.sessionId !== chat.sessionId || !identity.clientTurnId || !identity.turnId
          || newestRuns.has(identityKey(identity))) continue;
        if (runtimeActivityOwner(params.chats, identity)?.id === chat.id) observe({ ...identity, status: response.status });
      }
    }
  }, [params.chats, newestRuns, params.runtimeConnected, params.endpoint, params.updateChat, params.historyOwnsBackfill, observe]);

  const recovering = Boolean(params.recovery);
  useEffect(() => {
    if (!params.runtimeConnected || !recovering) return;
    // Workspace snapshots follow the selected chat. An unopened recovered
    // turn must still catch up when its terminal notification never arrives.
    const timer = window.setInterval(() => {
      for (const activity of activities.current.values()) {
        if (latest.current.recovery?.includes(activity)) void read(activity);
      }
    }, 15000);
    return () => window.clearInterval(timer);
  }, [params.runtimeConnected, recovering, read]);

  useEffect(() => {
    if (params.runtimeConnected) for (const activity of activities.current.values()) void read(activity);
  }, [params.recoverySignal, params.runtimeConnected, read]);

  useEffect(() => {
    const recover = () => {
      if (!scope.current.connected || document.visibilityState === "hidden") return;
      for (const activity of activities.current.values()) void read(activity);
    };
    window.addEventListener("focus", recover);
    window.addEventListener("online", recover);
    document.addEventListener("visibilitychange", recover);
    return () => {
      window.removeEventListener("focus", recover);
      window.removeEventListener("online", recover);
      document.removeEventListener("visibilitychange", recover);
      for (const activity of activities.current.values()) {
        activity.controller.abort();
        if (activity.timer !== undefined) window.clearTimeout(activity.timer);
      }
      activities.current.clear();
    };
  }, [params.endpoint, params.runtimeConnected, read]);

  return useCallback((delta: AgentRuntimeDeltaEvent) => {
    if (!latest.current.runtimeConnected || !delta.sessionId || !delta.clientTurnId) return;
    const identity = { ...runtimeTurnLineage(delta), sessionId: delta.sessionId, clientTurnId: delta.clientTurnId, turnId: delta.turnId };
    const owner = runtimeActivityOwner(latest.current.chats, identity);
    if (!owner || hasAuthoritativeReply(owner, identity)) return;
    const key = identityKey(identity);
    const snapshot = latestRuns.current.get(key);
    if (generations.current.has(generationKey(identity)) || snapshot?.dispatchStopped
      || (snapshot?.turnId && delta.turnId && snapshot.turnId !== delta.turnId)) return;
    const activity = activities.current.get(key);
    if (activity?.turnId && delta.turnId && activity.turnId !== delta.turnId) return;
    if (!activity) observe({ ...identity, status: "running", startedAt: delta.startedAt });
    // The question observer applies its own live delta once; this observer
    // still owns history catch-up and the terminal receipt for that same row.
    const current = latest.current.getChatById?.(owner.id) || owner;
    const target = activeTurn(current.items, identity.clientTurnId);
    if (target && !target.id.startsWith(RUNTIME_ACTIVITY_STREAM_PREFIX)) return;
    if (target && !target.stopRequested
      && (!target.turnId || !delta.turnId || target.turnId === delta.turnId)
      && !changesTurnContext(target, delta)) {
      publishRuntimeTurnDelta(target, delta);
    } else {
      latest.current.updateChat(owner.id, chat => applyRuntimeActivityDelta(chat, delta));
    }
  }, [observe]);
}
