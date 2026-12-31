import type { TFunction } from "i18next";
import type { ChatThread, ConversationItem } from "../../../lib/chat-types";
import type { AgentRuntimeResponse } from "../../../lib/api/types";
import { collectCompactedAttachmentReferences, mergeCompactedAttachmentReferences } from "../../../lib/attachment-payloads";
import { mergeRuntimeTimelines, stripTransientConversationItems, materializeRuntimeTimeline } from "../../../lib/chat-thread";
import { applyContextPressureReceipt, boundedCompactionAttempts, boundedCompactionSummaryCharacters } from "../../../lib/chat-compaction-state";
import { fingerprintCompactionSource, mergeCompactionRecovery, projectRuntimeCompactionItems } from "../../../lib/context-compaction";
import { buildChatHistory, collectCompactionRecovery, visibleAgentDialogueText } from "../../../lib/conversation-utils";
import { chatTurnFields, compactionProviderDetail } from "../../../lib/chat-timeline-presentation";
import type { QueuedTurn } from "./turn-types";
import type { prepareTurnRequest } from "./prepare-turn-request";

export function classifySteerReceipt(
  response: AgentRuntimeResponse, intents: ReadonlyMap<string, QueuedTurn>, chatId: string, chatSessionId: string,
) {
  const consumedSteerInputIds = new Set(
    (response.consumedSteerInputIds || []).filter((inputId) => typeof inputId === "string" && inputId.length > 0),
  );
  const deferredSteerFollowups = new Map(
    (response.deferredSteerFollowups || [])
      .filter((item) => item.inputId && item.queueId)
      .map((item) => [item.inputId, item] as const),
  );
  const deferredSteerBackpressure = new Map(
    (response.deferredSteerFollowupOutcomes || [])
      .filter((item) => item.inputId && !deferredSteerFollowups.has(item.inputId) && item.status !== "pending")
      .map((item) => [item.inputId, item] as const),
  );
  const terminalUnverifiedSteerInputIds = new Set(
    [...intents.entries()]
      .filter(([inputId, intent]) => (
        intent.chatId === chatId
        && intent.sessionId === chatSessionId
        && !consumedSteerInputIds.has(inputId)
        && !deferredSteerFollowups.has(inputId)
        && !deferredSteerBackpressure.has(inputId)
      ))
      .map(([inputId]) => inputId),
  );
  return { chatId, chatSessionId, consumedSteerInputIds, deferredSteerFollowups, deferredSteerBackpressure, terminalUnverifiedSteerInputIds };
}

export function applyRuntimeResponseToChat(current: ChatThread, {
  turn, response, responseTurnId, startedAt, elapsedSeconds, request, steer, compactSource, touchChat, t,
}: {
  turn: QueuedTurn;
  response: AgentRuntimeResponse;
  responseTurnId: string;
  startedAt: number;
  elapsedSeconds: number;
  request: Pick<ReturnType<typeof prepareTurnRequest>, "chatSessionId" | "history" | "summarizedSourceDigest" | "summarizedSourceItemIds">;
  steer: ReturnType<typeof classifySteerReceipt>;
  compactSource?: ChatThread;
  touchChat: (chat: ChatThread) => ChatThread;
  t: TFunction;
}) {
  const { chatSessionId, history, summarizedSourceDigest, summarizedSourceItemIds } = request;
  const { consumedSteerInputIds, deferredSteerFollowups, deferredSteerBackpressure, terminalUnverifiedSteerInputIds } = steer;
  const responseRecovery = mergeCompactionRecovery(response.contextCompaction?.recovery);
  const durableTimeline = materializeRuntimeTimeline(response);
  const durableFields = chatTurnFields(response, durableTimeline);
  let midTurnCompactionApplied = false;
  if (current.sessionId !== chatSessionId) return { chat: current, midTurnCompactionApplied: false };
  const responseItemId = turn.goalDelivery?.agentItemId || response.turnId || response.turn_id;
  const streamedItem = current.items.find((item): item is Extract<ConversationItem, { type: "streaming" }> => item.type === "streaming" && item.clientTurnId === turn.id);
  const streamedTimeline = streamedItem?.timeline || [];
  const mergedTimeline = mergeRuntimeTimelines(streamedTimeline, durableTimeline);
  let durableItems = stripTransientConversationItems(current.items).filter(
    (item) => item.id !== responseItemId,
  ).map((item) => {
    if (item.type !== "user") return item;
    const deferred = deferredSteerFollowups.get(item.clientTurnId || "");
    if (deferred) {
      return {
        ...item,
        queuedFrom: true,
        composerQueued: true,
        queueStatus: deferred.status === "paused" ? "paused" as const : "queued" as const,
        queueEnvelope: {
          ...item.queueEnvelope,
          queueId: deferred.queueId,
          sequence: deferred.sequence,
        },
      };
    }
    const unconfirmed = deferredSteerBackpressure.get(item.clientTurnId || "");
    if (unconfirmed) {
      return {
        ...item,
        queuedFrom: true,
        composerQueued: true,
        queueStatus: unconfirmed.status === "delivery_unverified"
          ? "delivery_unverified" as const : "waiting_for_resources" as const,
      };
    }
    if (terminalUnverifiedSteerInputIds.has(item.clientTurnId || "")) {
      return {
        ...item,
        queuedFrom: true,
        queueStatus: "delivery_unverified" as const,
      };
    }
    return item.clientTurnId === turn.id || consumedSteerInputIds.has(item.clientTurnId || "")
      ? { ...item, queuedFrom: false, composerQueued: undefined, queueStatus: undefined, queueEnvelope: undefined }
      : item;
  });
  let compaction = current.compaction;
  const runtimeCompaction = response.contextCompaction;
  const summary = String(runtimeCompaction?.summary || "").trim();
  const sourceItems = compactSource ? stripTransientConversationItems(compactSource.items) : durableItems;
  const currentSourceDigest = runtimeCompaction?.applied && summary ? fingerprintCompactionSource(
    buildChatHistory(sourceItems.filter((item) => summarizedSourceItemIds.has(item.id)), t),
  ) : undefined;
  if (runtimeCompaction?.applied && summary && currentSourceDigest === summarizedSourceDigest) {
    const generation = `runtime-compact-${turn.id}-${runtimeCompaction.summaryDigest?.slice(0, 12) || Date.now()}`;
    const compactItem: Extract<ConversationItem, { type: "compact" }> = {
      id: generation,
      type: "compact",
      text: t("compact.completed"),
      detail: summary,
      status: "completed",
      timelineEventId: durableTimeline.find((event) => event.kind === "context_compaction" && event.payload.status === "completed")?.id,
      entryCount: runtimeCompaction.entryCount ?? history.length,
      beforeTokens: runtimeCompaction.beforeTokens,
      afterTokens: runtimeCompaction.afterTokens,
      contextLimit: runtimeCompaction.contextLimit,
      compactionRecovery: mergeCompactionRecovery(
        collectCompactionRecovery(sourceItems),
        responseRecovery,
      ),
      createdAt: new Date().toISOString(),
    };
    const projection = projectRuntimeCompactionItems(sourceItems, summarizedSourceItemIds, compactItem,
      (agentResponse) => Boolean(visibleAgentDialogueText(agentResponse)));
    const marker = projection.items.find((item) => item.type === "compact" && item.id === generation);
    if (marker?.type === "compact") {
      const attachmentPayloads = { ...(current.attachmentPayloads || {}) };
      const compactedAttachmentRefs = mergeCompactedAttachmentReferences(
        current.compactedAttachmentRefs,
        collectCompactedAttachmentReferences(
          sourceItems.filter((item) => marker.summarizedItemIds?.includes(item.id)),
          attachmentPayloads,
        ),
      );
      const markerIndex = projection.items.indexOf(marker);
      const following = new Set(projection.items.slice(markerIndex + 1).map(item => item.id));
      const next = durableItems.findIndex(item => following.has(item.id));
      durableItems.splice(next < 0 ? durableItems.length : next, 0, marker);
      midTurnCompactionApplied = true;
      current = {
        ...current,
        attachmentPayloads: Object.keys(attachmentPayloads).length ? attachmentPayloads : undefined,
        compactedAttachmentRefs,
      };
      compaction = {
        generation,
        status: "applied",
        trigger: "auto",
        phase: "mid_turn",
        sourceDigest: runtimeCompaction.sourceDigest,
        summaryDigest: runtimeCompaction.summaryDigest,
        beforeTokens: runtimeCompaction.beforeTokens,
        afterTokens: runtimeCompaction.afterTokens,
        pressure: runtimeCompaction.pressure,
        contextLimit: runtimeCompaction.contextLimit,
        provider: turn.provider,
        model: turn.model,
        entryCount: runtimeCompaction.entryCount,
        retainedEntryCount: runtimeCompaction.retainedEntryCount,
        fidelity: runtimeCompaction.fidelity,
        attempts: boundedCompactionAttempts(runtimeCompaction.attempts),
        latencyMs: boundedRuntimeLatency(runtimeCompaction.latencyMs),
        retainedSummaryCharacters: boundedCompactionSummaryCharacters(
          runtimeCompaction.retainedSummaryCharacters ?? summary.length,
        ),
        failureClass: runtimeCompaction.failureClass,
        suppressionReason: boundedRuntimeReason(runtimeCompaction.suppressionReason),
        startedAt: new Date(startedAt).toISOString(),
        completedAt: new Date().toISOString(),
      };
    }
  } else if (runtimeCompaction) {
    const nativeApplied = runtimeCompaction.applied === true && runtimeCompaction.target === "native_history";
    const failureClass = boundedRuntimeReason(runtimeCompaction.failureClass)
      || (nativeApplied ? "" : "unknown");
    const status = nativeApplied
      ? "applied"
      : failureClass === "cancelled"
      ? "cancelled"
      : failureClass.startsWith("suppressed") || runtimeCompaction.suppressionReason
        ? "suppressed"
        : "failed";
    compaction = {
      generation: `runtime-compact-${turn.id}-${failureClass}`,
      status,
      trigger: "auto",
      phase: "mid_turn",
      beforeTokens: runtimeCompaction.beforeTokens,
      afterTokens: runtimeCompaction.afterTokens,
      pressure: runtimeCompaction.pressure,
      contextLimit: runtimeCompaction.contextLimit,
      provider: turn.provider,
      model: turn.model,
      entryCount: runtimeCompaction.entryCount,
      retainedEntryCount: runtimeCompaction.retainedEntryCount,
      fidelity: runtimeCompaction.fidelity,
      attempts: boundedCompactionAttempts(runtimeCompaction.attempts),
      latencyMs: boundedRuntimeLatency(runtimeCompaction.latencyMs),
      retainedSummaryCharacters: boundedCompactionSummaryCharacters(
        runtimeCompaction.retainedSummaryCharacters,
      ),
      failureClass,
      providerError: status === "failed" ? compactionProviderDetail(runtimeCompaction.providerError) : undefined,
      suppressionReason: status === "suppressed"
        ? boundedRuntimeReason(runtimeCompaction.suppressionReason) || failureClass
        : undefined,
      startedAt: new Date(startedAt).toISOString(),
      completedAt: new Date().toISOString(),
    };
  }
  const withPressure = compaction !== current.compaction && compaction?.status === "applied"
    ? { ...current, compaction }
    : applyContextPressureReceipt({ ...current, compaction }, runtimeCompaction, responseTurnId!);
  const chat: ChatThread = {
    ...touchChat(withPressure),
    items: [
      ...durableItems,
      { id: responseItemId, type: "agent", response: durableFields.response, timeline: mergedTimeline, compactionRecovery: responseRecovery, elapsedSeconds, providerLabel: turn.providerLabel, model: turn.model, ...(response.completedAt ? { completedAt: response.completedAt } : {}) },
      ...current.items.filter((item) => item.type === "streaming" && item.clientTurnId !== turn.id),
    ],
  };
  return { chat, midTurnCompactionApplied };
}

function boundedRuntimeLatency(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? Math.min(24 * 60 * 60 * 1_000, Math.round(value))
    : undefined;
}

function boundedRuntimeReason(value: unknown): string | undefined {
  return typeof value === "string" ? value.trim().slice(0, 80) || undefined : undefined;
}
